"""Shared paths, configuration and Neon helpers for the autotest daemon.

Secrets are never copied out of ``code/dev/fastapi/.env``: the Neon credentials
are read from that file's ``DATABASE_URL`` at the moment they are needed, and
everything this package writes to disk or to a log goes through :func:`redact`.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from urllib.parse import urlsplit, unquote

FASTAPI = Path(__file__).resolve().parents[2]
DEV = FASTAPI.parent
REPO = DEV.parents[1]
STATE = Path(os.environ.get("CSERVICE_AUTOTEST_HOME", str(Path.home() / ".cservice-autotest")))

STOP_FLAG = STATE / "STOP"
PAUSE_FLAG = STATE / "PAUSE"
CONFIG_FILE = STATE / "config.json"
STATE_FILE = STATE / "state.json"
QUEUE_FILE = STATE / "fix_queue.json"
USER_ACTIONS = STATE / "USER_ACTIONS.md"
STATUS_FILE = STATE / "status.json"
LOG_DIR = STATE / "logs"
RUNS_DIR = STATE / "runs"
REPORTS_DIR = STATE / "reports"
FIX_WORKTREE = STATE / "fixes-wt"

#: The URL the hermetic suite was written against. Unit jobs get it explicitly so
#: the Neon URL in .env never leaks into tests that assume "no real database".
HERMETIC_DATABASE_URL = "postgresql+asyncpg://postgres:postgres@localhost:5432/cservice"

#: Databases the daemon owns on the Neon branch. `neondb` (the app's own) is
#: never touched by a destructive job.
NEON_DB_CHAIN = "cservice_chaintest"   # migration chain; DROP SCHEMA on every run
NEON_DB_SEED = "cservice_seed"         # seed --reset + realistic data + smoke
NEON_DB_META = "cservice_autotest"     # run records, fetched datasets

DEFAULTS: dict = {
    # --- when to run -------------------------------------------------------
    "idle_mode": "strict",            # strict: wait for spare CPU; leftover: memory checks only
    "idle_window_s": 300,             # continuous idle needed before a job starts
    "idle_cpu_free_pct": 30,          # idle when other processes use < 70% CPU
    "min_mem_available_mb": 1024,     # idle when available RAM + free swap > 1GB
    "pause_mem_available_mb": 300,
    "pause_mem_psi_avg10": 20,        # /proc/pressure/memory "some avg10"
    "pause_cpu_free_pct": 5,          # strict: others leave < this -> pause
    "pause_swapin_mb_s": 8,
    "resume_window_s": 120,
    "max_pause_s": 1800,              # paused this long -> kill and requeue
    "sample_s": 15,
    "min_disk_free_gb": 5,
    # --- what to run -------------------------------------------------------
    "job_timeout_s": 2700,
    "suite_timeout_s": 21600,
    "per_test_timeout_s": 600,
    "min_rerun_gap_h": 2,             # a passing job is not repeated sooner
    "neon_runs_per_day": 4,
    "frontend_runs_per_day": 1,
    "full_order_every_h": 72,
    "coverage_every_h": 168,
    "dataset_refresh_every_h": 72,
    "dataset_rows": 400,
    "synthetic_users": 200,
    # --- fixing and pushing ------------------------------------------------
    "autofix_enabled": True,
    "autofix_sessions_per_day": 3,
    "autofix_model": "",              # "" = opencode's configured default
    "autofix_timeout_s": 2700,
    "autofix_batch_size": 5,
    "autofix_max_attempts": 3,
    "fix_branch": "autotest/fixes",
    "autopush_enabled": True,
    "push_every_h": 24,
    # --- housekeeping ------------------------------------------------------
    "cleanup_every_h": 6,
    "keep_runs_days": 7,
    "keep_reports_days": 30,
    "neon_db_size_warn_mb": 400,
    "neon_run_records_keep_days": 60,
    # Only these import names may be pip-installed automatically.
    "pip_allowlist": {
        "faker": "faker", "coverage": "coverage", "pytest_timeout": "pytest-timeout",
        "httpx": "httpx", "aiosqlite": "aiosqlite", "psutil": "psutil",
        "dotenv": "python-dotenv", "psycopg2": "psycopg2-binary", "asyncpg": "asyncpg",
        "jose": "python-jose", "passlib": "passlib", "multipart": "python-multipart",
    },
}

_SECRET_URL = re.compile(r"(\w[\w+.-]*://[^:/\s@]+:)[^@\s]+@")
_NPG = re.compile(r"npg_[A-Za-z0-9]+")


def redact(text: str) -> str:
    return _NPG.sub("npg_***", _SECRET_URL.sub(r"\1***@", text))


def ensure_dirs() -> None:
    for d in (STATE, LOG_DIR, RUNS_DIR, REPORTS_DIR):
        d.mkdir(parents=True, exist_ok=True)
    os.chmod(STATE, 0o700)


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def save_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True, default=str))
    tmp.replace(path)


def load_config() -> dict:
    ensure_dirs()
    user = load_json(CONFIG_FILE, None)
    if user is None:
        save_json(CONFIG_FILE, DEFAULTS)
        user = {}
    cfg = dict(DEFAULTS)
    cfg.update(user)
    return cfg


def user_action(key: str, message: str, *, blocking: bool = False) -> bool:
    """Append a deduplicated item to USER_ACTIONS.md. Returns True if new."""
    ensure_dirs()
    existing = USER_ACTIONS.read_text() if USER_ACTIONS.exists() else (
        "# Actions needed from you\n\nThe daemon keeps running; tick or delete items when done.\n"
        "Items marked BLOCKING stop one kind of job (never the whole daemon).\n\n"
    )
    tag = f"<!-- {key} -->"
    if tag in existing:
        return False
    stamp = time.strftime("%Y-%m-%d %H:%M")
    flag = "**BLOCKING** " if blocking else ""
    existing += f"- [ ] {stamp} {flag}{redact(message)} {tag}\n"
    USER_ACTIONS.write_text(existing)
    return True


# --- Neon -----------------------------------------------------------------


def _env_database_url() -> str | None:
    from dotenv import dotenv_values

    return dotenv_values(FASTAPI / ".env").get("DATABASE_URL")


def neon_parts() -> dict | None:
    """User, password and host of the Neon branch in .env, or None if not Neon."""
    url = _env_database_url()
    if not url or "neon.tech" not in url:
        return None
    parts = urlsplit(url.replace("+asyncpg", "").replace("+psycopg2", ""))
    host = (parts.hostname or "").replace("-pooler.", ".")
    return {
        "user": unquote(parts.username or ""),
        "password": unquote(parts.password or ""),
        "host": host,
        "port": parts.port or 5432,
    }


def neon_url(db: str, *, driver: str = "asyncpg") -> str | None:
    p = neon_parts()
    if p is None:
        return None
    from urllib.parse import quote

    cred = f"{quote(p['user'])}:{quote(p['password'])}@{p['host']}:{p['port']}/{db}"
    if driver == "asyncpg":
        return f"postgresql+asyncpg://{cred}?ssl=require"
    if driver == "psycopg2":
        return f"postgresql+psycopg2://{cred}?sslmode=require"
    return f"postgresql://{cred}?sslmode=require"


def neon_connect(db: str = "neondb"):
    """A psycopg2 autocommit connection to a database on the Neon branch."""
    import psycopg2

    p = neon_parts()
    if p is None:
        raise RuntimeError("DATABASE_URL in .env is not a Neon URL")
    conn = psycopg2.connect(
        host=p["host"], port=p["port"], user=p["user"], password=p["password"],
        dbname=db, sslmode="require", connect_timeout=20,
    )
    conn.autocommit = True
    return conn


def neon_ensure_databases() -> None:
    conn = neon_connect("neondb")
    try:
        with conn.cursor() as cur:
            for db in (NEON_DB_CHAIN, NEON_DB_SEED, NEON_DB_META):
                cur.execute("select 1 from pg_database where datname=%s", (db,))
                if cur.fetchone() is None:
                    cur.execute(f'create database "{db}"')
    finally:
        conn.close()
    meta = neon_connect(NEON_DB_META)
    try:
        with meta.cursor() as cur:
            cur.execute(
                """
                create table if not exists runs (
                    id bigserial primary key, job text not null, started_at timestamptz not null,
                    duration_s real, paused_s real, ok boolean, exit_code int, summary text);
                create table if not exists support_dialogs (
                    id bigserial primary key, source text not null, intent text, category text,
                    instruction text not null, response text not null,
                    fetched_at timestamptz not null default now());
                create table if not exists coverage_snapshots (
                    id bigserial primary key, taken_at timestamptz not null default now(),
                    total_pct real, report jsonb);
                """
            )
    finally:
        meta.close()


def neon_database_sizes_mb() -> dict[str, float]:
    conn = neon_connect("neondb")
    try:
        with conn.cursor() as cur:
            cur.execute(
                "select datname, pg_database_size(datname)/1048576.0 from pg_database "
                "where not datistemplate"
            )
            return {name: float(size) for name, size in cur.fetchall()}
    finally:
        conn.close()
