"""Real-life-shaped test data, kept online in Neon rather than on this disk.

    python3 scripts/autotest/realistic_data.py fetch   # public dialogs -> Neon (cservice_autotest)
    python3 scripts/autotest/realistic_data.py load    # customers/bookings/chats -> DATABASE_URL
    python3 scripts/autotest/realistic_data.py trim    # keep Neon inside the free tier

``fetch`` pulls real customer-support exchanges from the public Bitext dataset
(Hugging Face datasets-server, no account needed), fills its ``{{Order Number}}``
style placeholders with plausible values, and stores them in Neon.

``load`` builds a population the seed script's five personas cannot: customers
in nine locales and the regions the app models (including RTL names), booking
histories with a realistic status mix and spread of dates, chat transcripts made
of the fetched dialogs, and a band of edge cases -- maximum-length fields,
emoji, combining characters, near-duplicate emails -- because those are what
real sign-up forms deliver. It only ever adds rows prefixed ``rl_`` and removes
its own previous rows first, so it composes with ``seed_sample_data.py``.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1]))

import common  # noqa: E402

DATASET = "bitext/Bitext-customer-support-llm-chatbot-training-dataset"
DATASET_ROWS_TOTAL = 26_000
LOCAL_FALLBACK = common.STATE / "dialogs_fallback.json"

#: Faker locale -> the region id the app's regional policy uses (or a plausible new one).
LOCALES = {
    "en_US": "us_east", "en_GB": "europe_london", "en_NZ": "oceania_auckland",
    "de_DE": "europe_frankfurt", "fr_FR": "europe_paris", "es_ES": "europe_madrid",
    "ja_JP": "asia_tokyo", "vi_VN": "asia_saigon", "ar_AA": "middle_east_dubai",
}
LOCALE_WEIGHTS = [30, 12, 6, 8, 7, 7, 8, 14, 8]
STATUS_MIX = {"completed": 55, "confirmed": 15, "pending": 15, "cancelled": 15}
SERVICE_MIX = {"consultation": 45, "delivery": 30, "meeting": 15, "project": 10}

_PLACEHOLDER = re.compile(r"\{\{\s*([^}]+?)\s*\}\}")


def _fill(text: str, fake) -> str:
    def sub(m):
        key = m.group(1).lower()
        if "order" in key or "invoice" in key or "number" in key:
            return f"#{fake.random_number(digits=8, fix_len=True)}"
        if "name" in key:
            return fake.first_name()
        if "email" in key:
            return fake.email()
        if "phone" in key:
            return fake.phone_number()
        if "url" in key or "website" in key:
            return "https://example.com/account"
        if "amount" in key or "money" in key or "refund" in key:
            return f"${fake.pydecimal(left_digits=3, right_digits=2, positive=True)}"
        if "date" in key:
            return fake.date_this_year().isoformat()
        if "hour" in key or "time" in key:
            return "9am-6pm"
        return fake.word()
    return _PLACEHOLDER.sub(sub, text)


def fetch(rows: int) -> int:
    from faker import Faker

    fake = Faker()
    got: list[dict] = []
    rng = random.Random()
    while len(got) < rows:
        offset = rng.randrange(0, DATASET_ROWS_TOTAL - 100)
        url = (
            "https://datasets-server.huggingface.co/rows?dataset="
            f"{urllib.request.quote(DATASET, safe='')}&config=default&split=train"
            f"&offset={offset}&length=100"
        )
        req = urllib.request.Request(url, headers={"User-Agent": "cservice-autotest/1.0"})
        with urllib.request.urlopen(req, timeout=30) as response:
            payload = json.load(response)
        for item in payload.get("rows", []):
            row = item["row"]
            got.append({
                "source": DATASET, "intent": row.get("intent"), "category": row.get("category"),
                "instruction": _fill(row["instruction"], fake)[:2000],
                "response": _fill(row["response"], fake)[:4000],
            })
    got = got[:rows]
    try:
        common.neon_ensure_databases()
        conn = common.neon_connect(common.NEON_DB_META)
        with conn.cursor() as cur:
            cur.executemany(
                "insert into support_dialogs(source,intent,category,instruction,response) "
                "values (%(source)s,%(intent)s,%(category)s,%(instruction)s,%(response)s)",
                got,
            )
        conn.close()
        trim()
    except Exception as exc:  # noqa: BLE001 -- offline: keep a small local copy instead
        print(f"neon unavailable ({type(exc).__name__}); caching {len(got)} rows locally")
        common.ensure_dirs()
        LOCAL_FALLBACK.write_text(json.dumps(got[:200]))
    print(f"fetched {len(got)} dialogs")
    return len(got)


def _dialogs(limit: int = 2000) -> list[dict]:
    try:
        conn = common.neon_connect(common.NEON_DB_META)
        with conn.cursor() as cur:
            cur.execute(
                "select intent, instruction, response from support_dialogs "
                "order by random() limit %s", (limit,),
            )
            rows = [{"intent": a, "instruction": b, "response": c} for a, b, c in cur.fetchall()]
        conn.close()
        if rows:
            return rows
    except Exception:  # noqa: BLE001
        pass
    if LOCAL_FALLBACK.exists():
        return json.loads(LOCAL_FALLBACK.read_text())
    return [{"intent": "generic", "instruction": "Where is my booking?",
             "response": "Let me check that booking for you."}]


def _weighted(rng: random.Random, mix: dict[str, int]) -> str:
    return rng.choices(list(mix), weights=list(mix.values()))[0]


def _edge_cases(fake) -> list[dict]:
    """Inputs real forms deliver and personas never do."""
    long_local = "a" * (100 - len("@example.com") - 3)
    return [
        {"username": "rl_" + "x" * 47, "email": f"{long_local}rl1@example.com",
         "full_name": "Ż" * 100, "locale": "en_US"},
        {"username": "rl_emoji", "email": "rl.emoji+tag@example.com",
         "full_name": "Nguyễn 🌸 Thị Ánh", "locale": "vi_VN"},
        {"username": "rl_rtl", "email": "rl.rtl@example.com",
         "full_name": "محمد عبد الله", "locale": "ar_AA"},
        {"username": "rl_combining", "email": "rl.combining@example.com",
         "full_name": "Zoe\u0308 O\u0301'Brien-Smith", "locale": "en_GB"},
        {"username": "rl_case", "email": "RL.Case@Example.COM",
         "full_name": "  spaced   name  ", "locale": "en_US"},
        {"username": "rl_case2", "email": "rl.case@example.com",
         "full_name": "near-duplicate email", "locale": "en_US"},
    ]


async def load(users: int, seed: int | None) -> None:
    from faker import Faker
    from sqlalchemy import delete, insert, select
    from sqlalchemy.ext.asyncio import create_async_engine

    from app import models

    rng = random.Random(seed)
    Faker.seed(seed if seed is not None else rng.randrange(1 << 30))
    fakers = {loc: Faker(loc) for loc in LOCALES}
    dialogs = _dialogs()
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    people = _edge_cases(fakers["en_US"])
    taken = {p["username"] for p in people} | {p["email"].lower() for p in people}
    while len(people) < users:
        loc = rng.choices(list(LOCALES), weights=LOCALE_WEIGHTS)[0]
        f = fakers[loc]
        name = f.name()
        base = re.sub(r"[^a-z0-9]", "", f.user_name().lower())[:30] or "user"
        username = f"rl_{base}{rng.randrange(1000)}"
        email = f"rl.{base}{rng.randrange(10000)}@{rng.choice(['gmail.com','yahoo.com','outlook.com','example.com'])}"
        if username in taken or email in taken:
            continue
        taken |= {username, email}
        people.append({"username": username, "email": email, "full_name": name[:100], "locale": loc})

    engine = create_async_engine(os.environ["DATABASE_URL"], echo=False)
    async with engine.begin() as conn:
        old = select(models.User.id).where(models.User.username.like("rl\\_%", escape="\\"))
        for table in (models.ChatHistory, models.Booking):
            await conn.execute(delete(table).where(table.user_id.in_(old)))
        await conn.execute(delete(models.User).where(models.User.username.like("rl\\_%", escape="\\")))

        bookings, chats = [], []
        for p in people:
            joined = now - timedelta(days=rng.expovariate(1 / 240))
            result = await conn.execute(
                insert(models.User).values(
                    username=p["username"], email=p["email"], full_name=p["full_name"],
                    hashed_password="not-a-real-hash", is_admin=False,
                    created_at=joined, updated_at=joined,
                ).returning(models.User.id)
            )
            uid = result.scalar_one()
            f = fakers[p["locale"]]
            churned = rng.random() < 0.2  # a fifth went quiet; their history stops
            for _ in range(min(int(rng.expovariate(1 / 2.2)), 12)):
                when = now + timedelta(days=rng.uniform(-180, 60), hours=rng.randrange(8, 19))
                if churned and when > now - timedelta(days=40):
                    continue
                status = _weighted(rng, STATUS_MIX)
                if when > now and status == "completed":
                    status = "confirmed"
                service = _weighted(rng, SERVICE_MIX)
                bookings.append({
                    "user_id": uid, "service_type": models.ServiceType(service),
                    "title": f"{service.title()} - {f.catch_phrase()}"[:255],
                    "details": f.paragraph(nb_sentences=rng.randrange(1, 5)),
                    "scheduled_date": when, "status": models.BookingStatus(status),
                    "created_at": min(when, now) - timedelta(days=rng.uniform(0, 20)),
                    "updated_at": now,
                })
            for _ in range(min(int(rng.expovariate(1 / 3)), 15)):
                d = rng.choice(dialogs)
                at = now - timedelta(days=rng.uniform(0, 120), minutes=rng.randrange(1440))
                chats.append({"user_id": uid, "message": d["instruction"], "response": d["response"],
                              "timestamp": at, "created_at": at, "updated_at": at})
        # Anonymous widget chats exist in production too (user_id is nullable).
        for d in rng.sample(dialogs, min(20, len(dialogs))):
            chats.append({"user_id": None, "message": d["instruction"], "response": d["response"],
                          "timestamp": now, "created_at": now, "updated_at": now})
        if bookings:
            await conn.execute(insert(models.Booking), bookings)
        if chats:
            await conn.execute(insert(models.ChatHistory), chats)
    await engine.dispose()
    print(f"loaded {len(people)} customers, {len(bookings)} bookings, {len(chats)} chats")


def trim(keep_dialogs: int = 5000, keep_run_days: int = 60) -> None:
    conn = common.neon_connect(common.NEON_DB_META)
    with conn.cursor() as cur:
        cur.execute(
            "delete from support_dialogs where id not in "
            "(select id from support_dialogs order by id desc limit %s)", (keep_dialogs,),
        )
        cur.execute("delete from runs where started_at < now() - %s * interval '1 day'", (keep_run_days,))
        cur.execute("delete from coverage_snapshots where id not in "
                    "(select id from coverage_snapshots order by id desc limit 20)")
    conn.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["fetch", "load", "trim"])
    parser.add_argument("--rows", type=int, default=400)
    parser.add_argument("--users", type=int, default=200)
    parser.add_argument("--seed", type=int, default=None)
    args = parser.parse_args()
    if args.command == "fetch":
        fetch(args.rows)
    elif args.command == "load":
        asyncio.run(load(args.users, args.seed))
    else:
        trim()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
