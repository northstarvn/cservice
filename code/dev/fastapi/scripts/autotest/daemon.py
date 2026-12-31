#!/usr/bin/env python3
"""cservice idle-slot autotest daemon.

    daemon.py run              # the forever loop (systemd runs this)
    daemon.py status           # what it is doing, queue, recent results
    daemon.py stop             # touch the STOP flag; the loop exits cleanly
    daemon.py pause|resume     # hold / release without exiting
    daemon.py once <job-id>    # run one job now, ignoring idleness (debugging)
    daemon.py jobs             # the plan: every job and its current score

Control is by flag files in ~/.cservice-autotest/ (STOP, PAUSE), so it works from
any shell, cron, or a phone over ssh without knowing a PID.

Cycle
-----
1. Sample CPU (excluding this daemon's own process tree), memory, memory
   pressure, swap-in rate and disk every ``sample_s``.
2. After ``idle_window_s`` of continuous idleness, pick the highest-scoring job
   (stale, failing, or touched-by-a-change first; short before long) and run it at
   nice 19 / ionice idle / SCHED_IDLE.
3. While it runs, if the machine becomes busy, SIGSTOP the job's process group;
   SIGCONT after ``resume_window_s`` of calm; kill and requeue after
   ``max_pause_s``.
4. Failures are re-run once (flaky vs persistent) and queued in fix_queue.json.
5. When testing is light, a batch of persistent failures goes to an ``opencode
   run`` session in a dedicated worktree on ``fix_branch``. Its commits are kept
   only if the daemon re-runs the affected tests and they pass and no test
   assertion was deleted.
6. Once a day the fix branch is pushed (never force, never master). Every
   ``cleanup_every_h`` old runs, caches and Neon rows are trimmed.

Anything that needs a human is appended to USER_ACTIONS.md. Only the affected
job kind waits on it; the loop itself never stops for anything but STOP.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from logging.handlers import RotatingFileHandler
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common as C  # noqa: E402

import psutil  # noqa: E402

PY = sys.executable
TESTS = C.FASTAPI / "tests"
log = logging.getLogger("autotest")


# ===========================================================================
# Resource monitor
# ===========================================================================


class Monitor:
    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self.ncpu = psutil.cpu_count() or 1
        self._own_cpu: dict[int, float] = {}
        self._last_t = time.monotonic()
        self._last_sin = psutil.swap_memory().sin
        psutil.cpu_percent(interval=None)
        self.last: dict = {}

    def _own_tree(self) -> list[psutil.Process]:
        me = psutil.Process()
        try:
            return [me] + me.children(recursive=True)
        except psutil.Error:
            return [me]

    @staticmethod
    def _psi(kind: str) -> float:
        try:
            line = Path(f"/proc/pressure/{kind}").read_text().splitlines()[0]
            return float(line.split("avg10=")[1].split()[0])
        except (OSError, IndexError, ValueError):
            return 0.0

    def sample(self) -> dict:
        now = time.monotonic()
        elapsed = max(now - self._last_t, 1e-3)
        system_busy = psutil.cpu_percent(interval=None)
        own_now: dict[int, float] = {}
        own_delta = 0.0
        for proc in self._own_tree():
            try:
                t = proc.cpu_times()
                total = t.user + t.system
            except psutil.Error:
                continue
            own_now[proc.pid] = total
            own_delta += max(total - self._own_cpu.get(proc.pid, total), 0.0)
        self._own_cpu = own_now
        own_busy = min(100.0, own_delta / (elapsed * self.ncpu) * 100)
        swap = psutil.swap_memory()
        sin = swap.sin
        swapin = max(sin - self._last_sin, 0) / elapsed / 1048576
        self._last_sin, self._last_t = sin, now
        others_busy = max(0.0, system_busy - own_busy)
        self.last = {
            "others_free_pct": round(100 - others_busy, 1),
            "own_busy_pct": round(own_busy, 1),
            "mem_available_mb": psutil.virtual_memory().available // 1048576,
            "swap_free_mb": swap.free // 1048576,
            "mem_psi": self._psi("memory"),
            "cpu_psi": self._psi("cpu"),
            "swapin_mb_s": round(swapin, 2),
            "disk_free_gb": round(shutil.disk_usage("/").free / 1e9, 1),
            "load1": round(os.getloadavg()[0], 2),
        }
        return self.last

    def idle(self, s: dict) -> bool:
        c = self.cfg
        # Idle = CPU used by other processes below the threshold and free
        # memory above the floor, where free memory = available RAM + free swap.
        # Pressure/swap-in rate are pause triggers only.
        mem_ok = (
            s["mem_available_mb"] + s["swap_free_mb"] > c["min_mem_available_mb"]
            and s["disk_free_gb"] >= c["min_disk_free_gb"] / 2
        )
        if c["idle_mode"] == "leftover":
            return mem_ok
        return mem_ok and s["others_free_pct"] > c["idle_cpu_free_pct"]

    def intensive(self, s: dict) -> str | None:
        c = self.cfg
        if s["mem_available_mb"] < c["pause_mem_available_mb"]:
            return f"memory available {s['mem_available_mb']}MB"
        if s["mem_psi"] >= c["pause_mem_psi_avg10"]:
            return f"memory pressure {s['mem_psi']}"
        if s["swapin_mb_s"] >= c["pause_swapin_mb_s"]:
            return f"swap-in {s['swapin_mb_s']}MB/s"
        if c["idle_mode"] == "strict" and s["others_free_pct"] < c["pause_cpu_free_pct"]:
            return f"other processes using {100 - s['others_free_pct']:.0f}% CPU"
        return None


# ===========================================================================
# Jobs
# ===========================================================================


@dataclass
class Job:
    id: str
    kind: str                      # pytest | script | neon | frontend | suite | data
    argv: list[str]
    cwd: Path = C.FASTAPI
    env: dict = field(default_factory=dict)
    timeout_key: str = "job_timeout_s"
    budget: str | None = None      # counted against a per-day budget
    every_h: float | None = None   # not eligible sooner than this
    watch: list[Path] = field(default_factory=list)  # changes here raise priority
    pre: list[list[str]] = field(default_factory=list)  # setup commands (same env)


def hermetic_env() -> dict:
    return {
        "DATABASE_URL": C.HERMETIC_DATABASE_URL,
        "CSERVICE_ENV": "development",
        "DB_ECHO": "false",
        "ENRICHMENT_ENABLED": "0",
        "PYTHONUNBUFFERED": "1",
    }


def pytest_argv(cfg: dict, targets: list[str], junit: str = "{junit}") -> list[str]:
    return [PY, "-m", "pytest", *targets, "-q", "-p", "no:cacheprovider",
            f"--timeout={cfg['per_test_timeout_s']}", f"--junitxml={junit}",
            "-o", "junit_family=xunit2", "-rfE"]


def build_jobs(cfg: dict) -> list[Job]:
    jobs: list[Job] = []
    app_dir = C.FASTAPI / "app"
    files = sorted(TESTS.glob("test_*.py")) + [TESTS / "ai_harness" / "test_role_mimic.py"]
    for f in files:
        if f.exists():
            rel = str(f.relative_to(C.FASTAPI))
            jobs.append(Job(f"pytest:{rel}", "pytest", pytest_argv(cfg, [rel]),
                            env=hermetic_env(), watch=[f, app_dir]))

    scripts = C.FASTAPI / "scripts"
    jobs += [
        Job("script:flow_simulation", "script", [PY, "scripts/run_flow_simulation.py", "--json"],
            env=hermetic_env(), watch=[app_dir]),
        Job("script:kaizen", "script",
            [PY, "scripts/run_kaizen.py", "--json", "--no-shadow"],
            env=hermetic_env(), watch=[app_dir]),
        Job("script:role_mimic", "script",
            [PY, "tests/ai_harness/run_role_mimic.py", "--output-dir", str(C.REPORTS_DIR)],
            env=hermetic_env(), watch=[app_dir, TESTS / "ai_harness"]),
    ]

    if C.neon_parts():
        chain = C.neon_url(C.NEON_DB_CHAIN, driver="psycopg2")
        seed = C.neon_url(C.NEON_DB_SEED)
        jobs.append(Job(
            "neon:migration_chain", "neon",
            pytest_argv(cfg, ["tests/test_migration_chain.py"]),
            env={**hermetic_env(), "CSERVICE_MIGRATION_TEST_URL": chain},
            budget="neon", watch=[C.FASTAPI / "alembic", app_dir / "models.py"],
        ))
        jobs.append(Job(
            "neon:seed_realistic_smoke", "neon",
            [PY, "scripts/smoke_live_api.py"],
            env={**hermetic_env(), "DATABASE_URL": seed},
            pre=[[PY, "scripts/seed_sample_data.py", "--reset"],
                 [PY, "scripts/autotest/realistic_data.py", "load",
                  "--users", str(cfg["synthetic_users"])]],
            budget="neon", watch=[app_dir],
        ))
        jobs.append(Job(
            "data:fetch_dialogs", "data",
            [PY, "scripts/autotest/realistic_data.py", "fetch", "--rows", str(cfg["dataset_rows"])],
            env=hermetic_env(), every_h=cfg["dataset_refresh_every_h"], budget="neon",
        ))

    if (C.DEV / "node_modules").exists():
        dist = C.STATE / "tmp" / "dist"
        jobs += [
            Job("frontend:lint", "frontend", ["npm", "run", "lint", "--silent"], cwd=C.DEV,
                budget="frontend", watch=[C.DEV / "src"]),
            Job("frontend:build", "frontend",
                ["npx", "vite", "build", "--outDir", str(dist), "--emptyOutDir", "--logLevel", "warn"],
                cwd=C.DEV, budget="frontend", watch=[C.DEV / "src"]),
        ]

    rels = [str(f.relative_to(C.FASTAPI)) for f in files if f.exists()]
    jobs.append(Job("suite:shuffled_order", "suite", pytest_argv(cfg, ["{shuffled}"]),
                    env=hermetic_env(), timeout_key="suite_timeout_s",
                    every_h=cfg["full_order_every_h"]))
    jobs[-1].env["_SHUFFLE"] = json.dumps(rels)
    jobs.append(Job("suite:coverage", "suite",
                    [PY, "-m", "coverage", "run", "--source=app", "--data-file={covdata}",
                     "-m", "pytest", "tests", "-q", "-p", "no:cacheprovider",
                     f"--timeout={cfg['per_test_timeout_s']}", "--junitxml={junit}",
                     "-o", "junit_family=xunit2"],
                    env=hermetic_env(), timeout_key="suite_timeout_s",
                    every_h=cfg["coverage_every_h"]))
    return jobs


# ===========================================================================
# The daemon
# ===========================================================================


class Daemon:
    def __init__(self) -> None:
        C.ensure_dirs()
        self.cfg = C.load_config()
        self.state = C.load_json(C.STATE_FILE, {})
        self.state.setdefault("jobs", {})
        self.state.setdefault("budget", {})
        self.queue: dict = C.load_json(C.QUEUE_FILE, {})
        self.monitor = Monitor(self.cfg)
        self.idle_since: float | None = None
        self.current: str | None = None
        self.paused_reason: str | None = None
        self.stopping = False
        signal.signal(signal.SIGTERM, self._on_signal)
        signal.signal(signal.SIGINT, self._on_signal)

    # --- plumbing ----------------------------------------------------------

    def _on_signal(self, *_):
        self.stopping = True

    def should_stop(self) -> bool:
        return self.stopping or C.STOP_FLAG.exists()

    def save(self) -> None:
        C.save_json(C.STATE_FILE, self.state)
        C.save_json(C.QUEUE_FILE, self.queue)

    def write_status(self, extra: dict | None = None) -> None:
        status = {
            "pid": os.getpid(), "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "current": self.current, "paused": self.paused_reason,
            "idle_for_s": int(time.time() - self.idle_since) if self.idle_since else 0,
            "idle_mode": self.cfg["idle_mode"], "sample": self.monitor.last,
        }
        status.update(extra or {})
        C.save_json(C.STATUS_FILE, status)

    def today(self) -> str:
        return time.strftime("%Y-%m-%d")

    def budget_used(self, name: str) -> int:
        return self.state["budget"].get(self.today(), {}).get(name, 0)

    def budget_take(self, name: str) -> None:
        day = self.state["budget"].setdefault(self.today(), {})
        day[name] = day.get(name, 0) + 1
        for old in sorted(self.state["budget"])[:-7]:
            del self.state["budget"][old]

    def budget_limit(self, name: str) -> int:
        return {"neon": self.cfg["neon_runs_per_day"],
                "frontend": self.cfg["frontend_runs_per_day"] * 2,  # lint + build
                "autofix": self.cfg["autofix_sessions_per_day"]}.get(name, 10**6)

    # --- planning ----------------------------------------------------------

    @staticmethod
    def _mtime(path: Path, cache: dict) -> float:
        if path in cache:
            return cache[path]
        newest = 0.0
        if path.is_file():
            newest = path.stat().st_mtime
        elif path.is_dir():
            for p in path.rglob("*"):
                if p.suffix in {".py", ".js", ".jsx", ".ts", ".json"} and "__pycache__" not in p.parts:
                    try:
                        newest = max(newest, p.stat().st_mtime)
                    except OSError:
                        pass
        cache[path] = newest
        return newest

    def score(self, job: Job, mcache: dict) -> float | None:
        st = self.state["jobs"].get(job.id, {})
        now = time.time()
        last = st.get("last_run", 0)
        if job.budget and self.budget_used(job.budget) >= self.budget_limit(job.budget):
            return None
        if job.kind == "neon" and now < self.state.get("neon_blocked_until", 0):
            return None
        if st.get("blocked_until", 0) > now:
            return None
        if job.every_h and last and now - last < job.every_h * 3600:
            return None
        age_h = (now - last) / 3600 if last else 500
        failing = st.get("last_ok") is False
        changed = any(self._mtime(w, mcache) > last for w in job.watch) if last else True
        if last and not failing and not changed and age_h < self.cfg["min_rerun_gap_h"]:
            return None
        durations = st.get("durations") or [120]
        est = sorted(durations)[len(durations) // 2]
        score = min(age_h, 168) + (48 if failing else 0) + (24 if changed else 0) - est / 600
        if job.kind in {"suite"}:
            score -= 12  # long; only once the cheap ones are fresh
        return score

    def plan(self) -> list[tuple[float, Job]]:
        self.cfg = C.load_config()  # config edits apply without a restart
        self.monitor.cfg = self.cfg
        mcache: dict = {}
        scored = []
        for job in build_jobs(self.cfg):
            s = self.score(job, mcache)
            if s is not None:
                scored.append((s, job))
        scored.sort(key=lambda pair: -pair[0])
        return scored

    # --- running one process under supervision -----------------------------

    def supervise(self, argv: list[str], *, cwd: Path, env: dict, logfile: Path,
                  timeout_s: int, label: str, respect_idle: bool = True) -> tuple[int, float]:
        """Run argv in its own process group; pause/resume on load; returns (rc, paused_s)."""
        full_env = {**os.environ, **{k: v for k, v in env.items() if not k.startswith("_")}}

        def lower_priority():
            os.setsid()
            os.nice(19)
            try:
                os.sched_setscheduler(0, os.SCHED_IDLE, os.sched_param(0))
            except (AttributeError, OSError):
                pass

        cmd = ["ionice", "-c3", *argv] if shutil.which("ionice") else argv
        with open(logfile, "ab") as out:
            out.write(f"$ {C.redact(' '.join(argv))}\n".encode())
            out.flush()
            proc = subprocess.Popen(cmd, cwd=cwd, env=full_env, stdout=out, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, preexec_fn=lower_priority)
        pgid = proc.pid
        run_s = paused_s = 0.0
        paused_at: float | None = None
        calm_since: float | None = None
        tick = self.cfg["sample_s"]
        while True:
            try:
                rc = proc.wait(timeout=tick)
                if paused_at is not None:
                    paused_s += time.monotonic() - paused_at
                return rc, paused_s
            except subprocess.TimeoutExpired:
                pass
            s = self.monitor.sample()
            reason = self.monitor.intensive(s) if respect_idle else None
            if C.PAUSE_FLAG.exists():
                reason = "PAUSE flag"
            if self.should_stop():
                self._kill(pgid)
                proc.wait()
                return -signal.SIGTERM, paused_s
            if paused_at is None:
                run_s += tick
                if reason:
                    self._signal(pgid, signal.SIGSTOP)
                    paused_at, calm_since = time.monotonic(), None
                    self.paused_reason = reason
                    log.info("paused %s: %s", label, reason)
                elif run_s > timeout_s:
                    log.warning("timeout %s after %ss", label, int(run_s))
                    self._kill(pgid)
                    proc.wait()
                    return 124, paused_s
            else:
                if reason:
                    calm_since = None
                else:
                    calm_since = calm_since or time.monotonic()
                if calm_since and time.monotonic() - calm_since >= self.cfg["resume_window_s"]:
                    paused_s += time.monotonic() - paused_at
                    paused_at = None
                    self.paused_reason = None
                    self._signal(pgid, signal.SIGCONT)
                    log.info("resumed %s", label)
                elif time.monotonic() - paused_at > self.cfg["max_pause_s"]:
                    log.info("paused too long, requeueing %s", label)
                    self._kill(pgid)
                    proc.wait()
                    self.paused_reason = None
                    return -signal.SIGSTOP, paused_s + time.monotonic() - paused_at
            self.write_status()

    @staticmethod
    def _signal(pgid: int, sig: int) -> None:
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            pass

    def budget_refund(self, name: str) -> None:
        day = self.state["budget"].get(self.today(), {})
        if day.get(name, 0) > 0:
            day[name] -= 1

    @staticmethod
    def _kill(pgid: int) -> None:
        for sig in (signal.SIGCONT, signal.SIGTERM):
            try:
                os.killpg(pgid, sig)
            except ProcessLookupError:
                return
        time.sleep(5)
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    # --- a job end to end ----------------------------------------------------

    def run_job(self, job: Job, *, respect_idle: bool = True) -> bool:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        day_dir = C.RUNS_DIR / time.strftime("%Y-%m-%d")
        day_dir.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", job.id)
        logfile = day_dir / f"{stamp}_{safe}.log"
        junit = day_dir / f"{stamp}_{safe}.xml"
        covdata = C.STATE / "tmp" / ".coverage"
        covdata.parent.mkdir(parents=True, exist_ok=True)

        argv: list[str] = []
        for a in job.argv:
            if a == "{shuffled}":
                files = json.loads(job.env["_SHUFFLE"])
                seed = random.randrange(1 << 20)
                random.Random(seed).shuffle(files)
                argv += files
                with open(logfile, "a") as fh:
                    fh.write(f"# shuffle seed {seed}\n")
            else:
                argv.append(a.replace("{junit}", str(junit)).replace("{covdata}", str(covdata)))

        if job.kind == "neon":
            try:
                C.neon_ensure_databases()
            except Exception as exc:  # noqa: BLE001
                self._neon_unreachable(exc)
                return False

        self.current = job.id
        log.info("start %s", job.id)
        started, t0 = time.time(), time.monotonic()
        if job.budget:
            self.budget_take(job.budget)
        timeout = self.cfg[job.timeout_key]
        rc = 0
        paused = 0.0
        for pre in job.pre:
            rc, p = self.supervise(pre, cwd=job.cwd, env=job.env, logfile=logfile,
                                   timeout_s=timeout, label=job.id, respect_idle=respect_idle)
            paused += p
            if rc != 0:
                break
        if rc == 0:
            rc, p = self.supervise(argv, cwd=job.cwd, env=job.env, logfile=logfile,
                                   timeout_s=timeout, label=job.id, respect_idle=respect_idle)
            paused += p
        duration = time.monotonic() - t0 - paused
        self.current = None
        self._redact_file(logfile)

        if rc in (-signal.SIGTERM, -signal.SIGSTOP):
            log.info("requeued %s (rc %s)", job.id, rc)
            if job.budget:  # give the budget back; nothing ran to completion
                self.budget_refund(job.budget)
            return False

        ok = rc == 0 or (job.kind in {"pytest", "neon", "suite"} and rc == 5)
        failures = self._failures(job, rc, logfile, junit)
        if not ok and job.kind in {"pytest"} and failures:
            failures = self._recheck(job, failures, logfile)
            ok = not failures or all(f.get("flaky") for f in failures)
        elif not ok and job.kind == "suite" and failures:
            # A test that fails in the whole suite but passes alone is leaking
            # state across files. That is a real defect, not flakiness: keep it
            # failing and record the file order that reproduces it.
            failures = self._recheck(job, failures, logfile)
            order = self._suite_order(job, logfile)
            for f in failures:
                if f.pop("flaky", False):
                    f["order_dependent"] = True
                    f["repro"] = self._repro(order, f["nodeid"])
        if job.id == "suite:coverage" and rc in (0, 1):
            self._coverage_report(covdata)

        st = self.state["jobs"].setdefault(job.id, {})
        st.update(last_run=started, last_ok=ok, last_rc=rc, last_log=str(logfile))
        st["durations"] = (st.get("durations", []) + [round(duration, 1)])[-10:]
        self._update_queue(job, ok, failures, logfile)
        self._record_online(job, started, duration, paused, ok, rc, failures)
        self._environment_hints(job, logfile)
        self.save()
        log.info("done %s ok=%s rc=%s %.0fs (+%.0fs paused) failures=%d",
                 job.id, ok, rc, duration, paused, len(failures))
        if logfile.stat().st_size > 256_000:
            with open(logfile, "rb") as src, gzip.open(f"{logfile}.gz", "wb") as dst:
                shutil.copyfileobj(src, dst)
            logfile.unlink()
            st["last_log"] = f"{logfile}.gz"
        return ok

    @staticmethod
    def _redact_file(path: Path) -> None:
        try:
            if path.stat().st_size < 50_000_000:
                text = path.read_text(errors="replace")
                clean = C.redact(text)
                if clean != text:
                    path.write_text(clean)
        except OSError:
            pass

    def _failures(self, job: Job, rc: int, logfile: Path, junit: Path) -> list[dict]:
        found: list[dict] = []
        if junit.exists():
            try:
                for case in ET.parse(junit).getroot().iter("testcase"):
                    bad = case.find("failure")
                    if bad is None:
                        bad = case.find("error")
                    if bad is None:
                        continue
                    found.append({"nodeid": self._nodeid(case), "message": C.redact(
                        ((bad.get("message") or "") + "\n" + (bad.text or ""))[-3000:])})
            except ET.ParseError:
                pass
            junit.unlink(missing_ok=True)
        if rc not in (0, 5) and not found:
            tail = logfile.read_text(errors="replace").splitlines()[-40:]
            found.append({"nodeid": job.id, "message": C.redact("\n".join(tail))[-3000:]})
        return found

    @staticmethod
    def _nodeid(case) -> str:
        classname = case.get("classname", "")
        name = case.get("name", "")
        if not classname:  # collection error: name is the module path
            return name.replace(".", "/") + ".py" if name.startswith("tests") else name
        file = case.get("file")
        parts = classname.split(".")
        cls = [p for p in parts if p[:1].isupper()]
        mod = [p for p in parts if not p[:1].isupper()]
        path = file or ("/".join(mod) + ".py")
        return "::".join([path, *cls, name])

    def _recheck(self, job: Job, failures: list[dict], logfile: Path) -> list[dict]:
        ids = [f["nodeid"] for f in failures if "::" in f["nodeid"]][:25]
        if not ids:
            return failures
        junit = logfile.with_suffix(".recheck.xml")
        rc, _ = self.supervise(pytest_argv(self.cfg, ids, str(junit)), cwd=job.cwd, env=job.env,
                               logfile=logfile, timeout_s=self.cfg["job_timeout_s"],
                               label=job.id + " recheck")
        still = {f["nodeid"] for f in self._failures(job, rc, logfile, junit)}
        for f in failures:
            f["flaky"] = f["nodeid"] in ids and f["nodeid"] not in still
        return failures

    @staticmethod
    def _suite_order(job: Job, logfile: Path) -> list[str]:
        """The test files in the order the suite run collected them."""
        if job.id == "suite:shuffled_order":
            for line in logfile.read_text(errors="replace").splitlines():
                if line.startswith("$ ") and " -m pytest " in line:
                    return [a for a in line.split() if a.startswith("tests/") and a.endswith(".py")]
        files = sorted(str(f.relative_to(C.FASTAPI)) for f in TESTS.rglob("test_*.py"))
        return files

    @staticmethod
    def _repro(order: list[str], nodeid: str) -> str:
        target = nodeid.split("::")[0]
        upto = order[: order.index(target) + 1] if target in order else [target]
        upto = [f for f in upto if f != target] + [nodeid]
        return "python3 -m pytest -q -p no:cacheprovider " + " ".join(upto)

    @staticmethod
    def _sig(job_id: str, nodeid: str) -> str:
        # One queue item per test, whichever job saw it fail. Non-test failures
        # (a script, a build) stay keyed by job.
        key = nodeid if "::" in nodeid else f"{job_id}|{nodeid}"
        return hashlib.sha1(key.encode()).hexdigest()[:12]

    def _update_queue(self, job: Job, ok: bool, failures: list[dict], logfile: Path) -> None:
        now = time.strftime("%Y-%m-%d %H:%M")
        current = set()
        for f in failures:
            sig = self._sig(job.id, f["nodeid"])
            current.add(sig)
            item = self.queue.setdefault(sig, {
                "job": job.id, "nodeid": f["nodeid"], "first_seen": now, "count": 0,
                "attempts": 0, "status": "open"})
            item.update(last_seen=now, message=f["message"], log=str(logfile))
            item["count"] += 1
            failing_in = set(item.get("failing_in") or [item["job"]])
            failing_in.add(job.id)
            item["failing_in"] = sorted(failing_in)
            if f.get("order_dependent"):
                item.update(order_dependent=True, repro=f["repro"])
            if f.get("flaky"):
                item["flaky_hits"] = item.get("flaky_hits", 0) + 1
                if item["status"] == "open" and item["flaky_hits"] < 3:
                    item["status"] = "flaky"
            elif item["status"] in {"flaky", "resolved", "not_repro"} \
                    and not (item["status"] == "flaky" and f.get("flaky")):
                item["status"] = "open"
        for sig, item in self.queue.items():
            if sig in current:
                # Still failing: any pushed/pending verdict is wrong, reopen it.
                if item["status"] in {"fixed_pushed", "fixed_pending", "gap_done", "gap_skipped"}:
                    item["status"] = "open"
                    item["attempts"] = 0
                    log.info("reopened %s after re-failure in %s", sig, job.id)
                continue
            if item["status"] == "resolved":
                continue
            failing_in = set(item.get("failing_in") or [item["job"]])
            if job.id not in failing_in:
                continue
            failing_in.discard(job.id)
            item["failing_in"] = sorted(failing_in)
            if not failing_in and item["status"] not in {"gap", "gap_done", "gap_skipped"}:
                item.update(status="resolved", resolved_at=now)
        # Keep the file small: drop resolved entries after two weeks.
        cutoff = time.time() - 14 * 86400
        for sig in [s for s, i in self.queue.items() if i["status"] == "resolved"
                    and time.mktime(time.strptime(i.get("resolved_at", now), "%Y-%m-%d %H:%M")) < cutoff]:
            del self.queue[sig]

    def _record_online(self, job, started, duration, paused, ok, rc, failures) -> None:
        if not C.neon_parts() or time.time() < self.state.get("neon_blocked_until", 0):
            return
        try:
            conn = C.neon_connect(C.NEON_DB_META)
            with conn.cursor() as cur:
                cur.execute(
                    "insert into runs(job,started_at,duration_s,paused_s,ok,exit_code,summary) "
                    "values (%s, to_timestamp(%s), %s, %s, %s, %s, %s)",
                    (job.id, started, duration, paused, ok, rc,
                     json.dumps([f["nodeid"] for f in failures][:50])),
                )
            conn.close()
        except Exception as exc:  # noqa: BLE001 -- recording is best-effort
            log.info("run record not stored online: %s", type(exc).__name__)

    def _neon_unreachable(self, exc: Exception) -> None:
        self.state["neon_blocked_until"] = time.time() + 6 * 3600
        log.warning("neon unreachable: %s", C.redact(str(exc))[:300])
        C.user_action(
            "neon-unreachable-" + self.today(),
            "Neon branch unreachable (" + type(exc).__name__ + "). Neon jobs are skipped for 6h; "
            "other jobs continue. Check the branch still exists: branches created with an expiry (the console's "
            "auto-delete option, or `neon checkout`, 7 days) are deleted with their endpoint, and Neon "
            "then answers 'password authentication failed' and that DATABASE_URL in code/dev/fastapi/.env is current.",
            blocking=True,
        )

    def _environment_hints(self, job: Job, logfile: Path) -> None:
        """Self-heal what is safe to self-heal; log the rest for the user."""
        try:
            text = logfile.read_text(errors="replace")[-200_000:]
        except OSError:
            return
        allow = self.cfg["pip_allowlist"]
        for mod in set(re.findall(r"No module named '([\w.]+)'", text)):
            top = mod.split(".")[0]
            if top in allow:
                log.info("installing missing %s", allow[top])
                subprocess.run([PY, "-m", "pip", "install", "--user", "--quiet", allow[top]],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=900)
                self.state["jobs"].get(job.id, {}).pop("last_run", None)  # retry soon
            else:
                C.user_action(f"module-{top}",
                              f"`{job.id}` needs Python module `{top}`, which is not on the "
                              "auto-install allowlist (config.json `pip_allowlist`). Install it "
                              "or add it to the allowlist.")
        if "could not translate host name" in text or "password authentication failed" in text:
            if job.kind == "neon":
                self._neon_unreachable(RuntimeError("connection failed during job"))

    def _coverage_report(self, covdata: Path) -> None:
        out = C.REPORTS_DIR / f"coverage-{time.strftime('%Y%m%d')}.json"
        subprocess.run([PY, "-m", "coverage", "json", f"--data-file={covdata}", "-o", str(out), "-q"],
                       cwd=C.FASTAPI, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        covdata.unlink(missing_ok=True)
        if not out.exists():
            return
        data = json.loads(out.read_text())
        files = {k: v["summary"]["percent_covered"] for k, v in data["files"].items()}
        worst = sorted(files.items(), key=lambda kv: kv[1])[:15]
        gaps = {k: data["files"][k]["missing_lines"][:200] for k, _ in worst}
        summary = {"total": data["totals"]["percent_covered"], "worst": worst, "gaps": gaps}
        C.save_json(C.REPORTS_DIR / "coverage_gaps.json", summary)
        out.unlink()  # the full report lives online; only the gap summary stays here
        now = time.strftime("%Y-%m-%d %H:%M")
        for path, pct in worst[:3]:
            sig = self._sig("coverage", path)
            item = self.queue.setdefault(sig, {"job": "suite:coverage", "nodeid": path, "first_seen": now,
                                               "count": 0, "attempts": 0, "status": "gap"})
            item.update(last_seen=now, message=f"{path} is {pct:.0f}% covered; untested lines: "
                        f"{gaps[path][:80]}", count=item["count"] + 1)
        try:
            conn = C.neon_connect(C.NEON_DB_META)
            with conn.cursor() as cur:
                cur.execute("insert into coverage_snapshots(total_pct, report) values (%s, %s)",
                            (summary["total"], json.dumps({"files": files})))
            conn.close()
        except Exception:  # noqa: BLE001
            pass

    # --- fixing --------------------------------------------------------------

    def _git(self, *args: str, cwd: Path | None = None, check: bool = True) -> str:
        res = subprocess.run(["git", *args], cwd=cwd or C.REPO, capture_output=True, text=True, timeout=600)
        if check and res.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)}: {res.stderr.strip()[:400]}")
        return res.stdout.strip()

    def ensure_worktree(self) -> Path:
        branch = self.cfg["fix_branch"]
        wt = C.FIX_WORKTREE
        self._git("fetch", "origin", "--quiet")
        if not (wt / ".git").exists():
            self._git("worktree", "prune")
            exists = self._git("rev-parse", "--verify", "--quiet", branch, check=False)
            if exists:
                self._git("worktree", "add", str(wt), branch)
            else:
                self._git("worktree", "add", "-b", branch, str(wt), "origin/master")
        if self._git("status", "--porcelain", cwd=wt):
            self._git("reset", "--hard", "--quiet", cwd=wt)
            self._git("clean", "-fdq", "-e", "node_modules", cwd=wt)
        merged = subprocess.run(["git", "merge", "--no-edit", "--quiet", "origin/master"], cwd=wt,
                                capture_output=True, text=True)
        if merged.returncode != 0:
            self._git("merge", "--abort", cwd=wt, check=False)
            C.user_action("fix-branch-conflict-" + self.today(),
                          f"`{branch}` no longer merges cleanly with origin/master. Merge or "
                          f"delete it (`git branch -D {branch}` after removing the worktree "
                          f"{wt}); autofix continues on the old base meanwhile.")
        return wt

    def fixable(self) -> list[tuple[str, dict]]:
        max_attempts = self.cfg["autofix_max_attempts"]
        items = [(s, i) for s, i in self.queue.items()
                 if i["status"] == "open" and i["attempts"] < max_attempts]
        if not items:
            items = [(s, i) for s, i in self.queue.items()
                     if i["status"] == "gap" and i["attempts"] < 1]
        items.sort(key=lambda si: (-si[1]["count"], si[1]["first_seen"]))
        return items[: self.cfg["autofix_batch_size"]]

    def autofix(self, batch: list[tuple[str, dict]]) -> None:
        if not shutil.which("opencode"):
            C.user_action("no-opencode", "`opencode` is not on the daemon's PATH, so failures "
                          "are queued but never auto-fixed.")
            return
        try:
            wt = self.ensure_worktree()
        except Exception as exc:  # noqa: BLE001
            C.user_action("worktree-" + self.today(), f"Could not prepare the fix worktree: {exc}")
            return
        self.budget_take("autofix")
        stamp = time.strftime("%Y%m%d-%H%M%S")
        work = C.STATE / "autofix" / stamp
        work.mkdir(parents=True, exist_ok=True)
        summary_file = work / "summary.md"
        lines = []
        for n, (_, item) in enumerate(batch, 1):
            kind = "COVERAGE GAP" if item["status"] == "gap" else "FAILURE"
            if item.get("order_dependent"):
                kind = "ORDER-DEPENDENT FAILURE"
            text = (f"## {n}. {kind}: {item['nodeid']}\nfailed in: {', '.join(item.get('failing_in') or [item['job']])}"
                    f"  seen {item['count']}x since {item['first_seen']}\n")
            if item.get("order_dependent"):
                text += ("Passes alone, fails after other test files ran first: state leaks between "
                         "files. Reproduce from code/dev/fastapi with:\n```\n" + item["repro"] + "\n```\n")
            lines.append(text + f"```\n{item['message'][-2500:]}\n```\n")
        (work / "batch.md").write_text("\n".join(lines))
        prompt = AUTOFIX_PROMPT.format(batch=work / "batch.md", summary=summary_file,
                                       branch=self.cfg["fix_branch"])
        argv = ["opencode", "run", "--auto", "--archived", "--title", f"autotest fix {stamp}"]
        if self.cfg["autofix_model"]:
            argv += ["-m", self.cfg["autofix_model"]]
        argv.append(prompt)
        base = self._git("rev-parse", "HEAD", cwd=wt)
        self.current = f"autofix {stamp}"
        log.info("autofix start: %d items", len(batch))
        rc, _ = self.supervise(argv, cwd=wt, env={**hermetic_env()}, logfile=work / "session.log",
                               timeout_s=self.cfg["autofix_timeout_s"], label="autofix")
        self.current = None
        self._redact_file(work / "session.log")
        if rc in (-signal.SIGTERM, -signal.SIGSTOP):
            self.budget_refund("autofix")
            self._git("reset", "--hard", "--quiet", base, cwd=wt)
            return

        summary = summary_file.read_text() if summary_file.exists() else ""
        for line in re.findall(r"NOT_REPRODUCIBLE:\s*(\S+)", summary):
            for sig, item in batch:
                if item["nodeid"] == line:
                    # Usually already fixed by an earlier commit on the fix
                    # branch. If it fails again it is reopened automatically.
                    item["status"] = "not_repro"
                    log.info("fixer could not reproduce %s", line)
        if self._git("status", "--porcelain", cwd=wt):  # uncommitted leftovers are discarded
            self._git("reset", "--hard", "--quiet", cwd=wt)
            self._git("clean", "-fdq", "-e", "node_modules", cwd=wt)
        commits = self._git("rev-list", f"{base}..HEAD", cwd=wt).split()
        verdict = self._verify_fix(wt, base, batch) if commits else "no commits"
        for sig, item in batch:
            item["attempts"] += 1  # a not-reproducible verdict counts, so nothing loops
            if item["status"] == "not_repro":
                continue
            if verdict == "ok":
                item["status"] = "fixed_pending" if item["status"] != "gap" else "gap_done"
                item["fix_commits"] = commits
            elif item["attempts"] >= self.cfg["autofix_max_attempts"]:
                item["status"] = "needs_human"
                C.user_action(f"human-{sig}", f"Autofix gave up on `{item['nodeid']}` after "
                              f"{item['attempts']} attempts (last: {verdict}). Details: {work}")
            elif item["status"] == "gap":
                item["status"] = "gap_skipped"
        if verdict != "ok" and commits:
            self._git("reset", "--hard", "--quiet", base, cwd=wt)
        log.info("autofix done: %d commits, verdict %s", len(commits), verdict)
        self.save()

    def _verify_fix(self, wt: Path, base: str, batch) -> str:
        diff = self._git("diff", f"{base}..HEAD", "--", "code/dev/fastapi/tests", cwd=wt)
        removed = len(re.findall(r"^-\s*assert\b", diff, re.M))
        added = len(re.findall(r"^\+\s*assert\b", diff, re.M))
        if removed > added:
            return f"rejected: removed {removed - added} net assertions from tests"
        if re.search(r"^\+.*(pytest\.mark\.skip|pytest\.skip\(|xfail)", diff, re.M):
            return "rejected: added a skip/xfail"
        files = sorted({i["nodeid"].split("::")[0] for _, i in batch
                        if i["nodeid"].startswith("tests/")})
        if not files:
            return "ok"
        junit = C.STATE / "autofix" / "verify.xml"
        rc, _ = self.supervise(pytest_argv(self.cfg, files, str(junit)), cwd=wt / "code/dev/fastapi",
                               env=hermetic_env(), logfile=C.STATE / "autofix" / "verify.log",
                               timeout_s=self.cfg["job_timeout_s"], label="verify fix")
        junit.unlink(missing_ok=True)
        return "ok" if rc == 0 else f"verification failed (pytest rc {rc})"

    # --- push and cleanup ----------------------------------------------------

    def maybe_push(self) -> None:
        if not self.cfg["autopush_enabled"]:
            return
        if time.time() - self.state.get("last_push", 0) < self.cfg["push_every_h"] * 3600:
            return
        self.state["last_push"] = time.time()
        wt, branch = C.FIX_WORKTREE, self.cfg["fix_branch"]
        if not (wt / ".git").exists():
            return
        try:
            self._git("fetch", "origin", "--quiet")
            remote = self._git("rev-parse", "--verify", "--quiet", f"origin/{branch}", check=False)
            ahead = self._git("rev-list", "--count", f"{remote or 'origin/master'}..HEAD", cwd=wt)
            if int(ahead or 0) == 0:
                return
            self._git("push", "origin", f"HEAD:refs/heads/{branch}", cwd=wt)
            log.info("pushed %s commits to %s", ahead, branch)
            for item in self.queue.values():
                if item["status"] == "fixed_pending":
                    item["status"] = "fixed_pushed"
            C.user_action(f"review-{self.today()}",
                          f"{ahead} new autofix commit(s) pushed to `{branch}`. Review and merge into "
                          "master when happy (the daemon never pushes to master).")
        except Exception as exc:  # noqa: BLE001
            C.user_action("push-" + self.today(), f"Daily push of `{branch}` failed: {exc}")
        self.save()

    def maybe_cleanup(self, force: bool = False) -> None:
        if not force and time.time() - self.state.get("last_cleanup", 0) < self.cfg["cleanup_every_h"] * 3600:
            return
        self.state["last_cleanup"] = time.time()
        cutoff = time.time() - self.cfg["keep_runs_days"] * 86400
        for d in C.RUNS_DIR.iterdir():
            if d.is_dir() and d.stat().st_mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True)
        for d in (C.STATE / "autofix").glob("*") if (C.STATE / "autofix").exists() else []:
            if d.is_dir() and d.stat().st_mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True)
        for f in C.REPORTS_DIR.glob("*"):
            if f.stat().st_mtime < time.time() - self.cfg["keep_reports_days"] * 86400:
                f.unlink(missing_ok=True)
        shutil.rmtree(C.STATE / "tmp" / "dist", ignore_errors=True)
        for pattern in ("cservice-race-*", "pytest-of-*"):
            for p in Path("/tmp").glob(pattern):
                try:
                    if p.owner() == os.environ.get("USER", "ubuntu") and p.stat().st_mtime < time.time() - 86400:
                        shutil.rmtree(p, ignore_errors=True)
                except OSError:
                    pass
        for cache in (C.FASTAPI / ".pytest_cache", C.FASTAPI / "tests" / ".pytest_cache"):
            shutil.rmtree(cache, ignore_errors=True)
        self._git("worktree", "prune", check=False)
        if C.neon_parts() and time.time() >= self.state.get("neon_blocked_until", 0):
            try:
                C.neon_ensure_databases()
                conn = C.neon_connect(C.NEON_DB_CHAIN)
                with conn.cursor() as cur:
                    cur.execute("drop schema public cascade; create schema public;")
                conn.close()
                subprocess.run([PY, str(Path(__file__).with_name("realistic_data.py")), "trim"],
                               cwd=C.FASTAPI, capture_output=True, timeout=300)
                sizes = C.neon_database_sizes_mb()
                total = sum(sizes.values())
                self.state["neon_sizes_mb"] = {k: round(v, 1) for k, v in sizes.items()}
                if total > self.cfg["neon_db_size_warn_mb"]:
                    C.user_action(f"neon-size-{self.today()}",
                                  f"Neon branch uses {total:.0f}MB of the 512MB free tier. Lower "
                                  "`synthetic_users`/`dataset_rows`, or give the daemon more online "
                                  "storage (a paid Neon plan, or an S3-compatible bucket for artifacts).")
            except Exception as exc:  # noqa: BLE001
                log.info("neon cleanup skipped: %s", type(exc).__name__)
                if "password authentication failed" in str(exc) or "could not translate" in str(exc):
                    self._neon_unreachable(exc)
        free = shutil.disk_usage("/").free / 1e9
        if free < self.cfg["min_disk_free_gb"]:
            for d in sorted(C.RUNS_DIR.iterdir())[:-1]:
                shutil.rmtree(d, ignore_errors=True)
            C.user_action(f"disk-{self.today()}",
                          f"Only {free:.1f}GB free on /. The daemon cleared its own old runs; the "
                          "rest of the disk is outside its remit.")
        log.info("cleanup done")
        self.save()

    # --- the loop --------------------------------------------------------------

    def run_forever(self) -> int:
        log.info("daemon start pid=%s mode=%s", os.getpid(), self.cfg["idle_mode"])
        self.state.setdefault("last_idle_seen", time.time())
        self.maybe_cleanup(force=True)
        while not self.should_stop():
            self.cfg = C.load_config()  # threshold edits apply on the next sample
            self.monitor.cfg = self.cfg
            s = self.monitor.sample()
            idle = self.monitor.idle(s) and not C.PAUSE_FLAG.exists()
            now = time.time()
            if idle:
                self.idle_since = self.idle_since or now
                self.state["last_idle_seen"] = now
            else:
                self.idle_since = None
                if now - self.state["last_idle_seen"] > 86400:
                    C.user_action(f"never-idle-{self.today()}",
                                  "No idle slot in 24h under idle_mode=strict (other processes keep "
                                  "the CPU busy). Set `\"idle_mode\": \"leftover\"` in config.json to run "
                                  "on leftover CPU at SCHED_IDLE priority, which other processes "
                                  "always pre-empt; memory-based pausing still applies.")
            self.write_status()
            if self.idle_since and now - self.idle_since >= self.cfg["idle_window_s"]:
                self.maybe_cleanup()
                self.maybe_push()
                plan = self.plan()
                light = not plan or plan[0][0] < 24  # nothing stale, failing or changed
                batch = self.fixable() if self.cfg["autofix_enabled"] else []
                if batch and (light or len(batch) >= self.cfg["autofix_batch_size"]) \
                        and self.budget_used("autofix") < self.budget_limit("autofix"):
                    self.autofix(batch)
                elif plan:
                    self.run_job(plan[0][1])
                self.idle_since = None  # re-earn the window after every unit of work
                continue
            time.sleep(self.cfg["sample_s"])
        log.info("daemon stop (flag=%s)", C.STOP_FLAG.exists())
        self.save()
        self.write_status({"current": None, "stopped": True})
        return 0


AUTOFIX_PROMPT = """You are the unattended fixer for the cservice repository's autotest daemon.
You are in a dedicated git worktree on branch `{branch}`. Nobody is watching; do not ask questions.

The batch to work on is in {batch}. Each item is a test FAILURE (found by running the suite)
or a COVERAGE GAP (code no test executes).

Rules:
1. For each FAILURE: first run that test here (`cd code/dev/fastapi && python3 -m pytest <nodeid> -q
   -p no:cacheprovider`). For an ORDER-DEPENDENT FAILURE use the reproduce command given with it
   instead: it fails only after other files ran. Fix the leak itself (a fixture or conftest that
   restores the global/module state, or the code that keeps process-global state); never fix it by
   changing test order or isolating files. If it still passes on this branch, write
   `NOT_REPRODUCIBLE: <nodeid>` in the summary and move on.
2. Fix root causes in application code. Change a test only when the test itself is demonstrably
   wrong, and say why in the commit message. Never delete or weaken assertions, never add
   skip/xfail, never special-case test inputs. The daemon rejects commits that do.
3. If a failure comes from a missing module, service or external dependency, implement the missing
   part, or a clearly labelled simulation behind the existing interface, so the path runs further.
   Do not fake a pass.
4. For a COVERAGE GAP: add focused tests that exercise the untested lines through public
   interfaces, following the style of the neighbouring tests. Do not change application code for
   a gap unless the new test exposes a real bug.
5. Before each commit, run the affected test files and make sure they pass. Commit each fix
   separately with a message starting `autotest:`. Do not push. Do not touch .env files or any
   secrets. Stay inside this worktree.
6. Finish by writing {summary}: one section per item covering what you found, what you changed,
   and the commit hash, or why you left it.
"""


# ===========================================================================
# CLI
# ===========================================================================


def setup_logging(stream: bool) -> None:
    C.ensure_dirs()
    handler = RotatingFileHandler(C.LOG_DIR / "daemon.log", maxBytes=2_000_000, backupCount=5)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    if stream:
        log.addHandler(logging.StreamHandler())
    log.setLevel(logging.INFO)


def cmd_status() -> int:
    status = C.load_json(C.STATUS_FILE, {})
    state = C.load_json(C.STATE_FILE, {})
    queue = C.load_json(C.QUEUE_FILE, {})
    alive = bool(status.get("pid")) and psutil.pid_exists(status["pid"]) and not status.get("stopped")
    print(f"daemon: {'running' if alive else 'not running'}  "
          f"STOP={'yes' if C.STOP_FLAG.exists() else 'no'}  PAUSE={'yes' if C.PAUSE_FLAG.exists() else 'no'}")
    print(f"at {status.get('at')}  current={status.get('current')}  paused={status.get('paused')}  "
          f"idle_for={status.get('idle_for_s')}s mode={status.get('idle_mode')}")
    print("sample:", status.get("sample"))
    counts: dict[str, int] = {}
    for item in queue.values():
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    print("fix queue:", counts or "empty")
    jobs = state.get("jobs", {})
    recent = sorted(jobs.items(), key=lambda kv: -kv[1].get("last_run", 0))[:12]
    for jid, st in recent:
        print(f"  {time.strftime('%m-%d %H:%M', time.localtime(st['last_run']))} "
              f"{'ok  ' if st.get('last_ok') else 'FAIL'} {jid}")
    print(f"never run: {sum(1 for _ in build_jobs(C.load_config())) - len(jobs)} jobs")
    if C.USER_ACTIONS.exists():
        open_items = [l for l in C.USER_ACTIONS.read_text().splitlines() if l.startswith("- [ ]")]
        print(f"user actions open: {len(open_items)}  ({C.USER_ACTIONS})")
    return 0


def main() -> int:
    args = sys.argv[1:] or ["status"]
    cmd = args[0]
    if cmd == "run":
        setup_logging(stream=False)
        if C.STOP_FLAG.exists():
            log.info("STOP flag present at start; exiting")
            return 0
        return Daemon().run_forever()
    if cmd == "stop":
        C.ensure_dirs()
        C.STOP_FLAG.touch()
        print(f"created {C.STOP_FLAG}; the daemon exits within ~{C.load_config()['sample_s']}s "
              "(a running job is terminated and requeued)")
        return 0
    if cmd == "pause":
        C.ensure_dirs()
        C.PAUSE_FLAG.touch()
        print(f"created {C.PAUSE_FLAG}")
        return 0
    if cmd == "resume":
        C.PAUSE_FLAG.unlink(missing_ok=True)
        print("pause flag removed")
        return 0
    if cmd == "jobs":
        d = Daemon()
        eligible = {j.id: s for s, j in d.plan()}
        for job in build_jobs(d.cfg):
            s = eligible.get(job.id)
            print(f"{'%7.1f' % s if s is not None else '   wait'}  {job.id}")
        return 0
    if cmd == "once" and len(args) > 1:
        setup_logging(stream=True)
        d = Daemon()
        job = next((j for j in build_jobs(d.cfg) if j.id == args[1]), None)
        if job is None:
            print("unknown job; see `daemon.py jobs`")
            return 2
        return 0 if d.run_job(job, respect_idle=False) else 1
    if cmd == "status":
        return cmd_status()
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
