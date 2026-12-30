# autotest daemon

A background loop that tests cservice in the machine's idle slots, pauses itself
when the machine gets busy, batches fixes, and pushes them daily.

## Control

| Do this | How |
|---|---|
| Stop for good (survives reboot) | `touch ~/.cservice-autotest/STOP` or `daemon.py stop` |
| Start again | `rm ~/.cservice-autotest/STOP && systemctl --user start cservice-autotest` |
| Hold without exiting | `daemon.py pause` / `daemon.py resume` (flag file `PAUSE`) |
| What it is doing | `daemon.py status`, `journalctl --user -u cservice-autotest`, `~/.cservice-autotest/logs/daemon.log` |
| The plan | `daemon.py jobs` (score per job; `wait` = budget, interval, or recently passed) |
| One job now | `daemon.py once <job-id>` |
| Tune | edit `~/.cservice-autotest/config.json`. Changes apply at the next pick; no restart needed |
| Things for you | `~/.cservice-autotest/USER_ACTIONS.md` |

## What runs

* `pytest:<file>`: every test file on its own, hermetic (SQLite harness, the
  suite's designed `DATABASE_URL`). Failures are re-run once to separate flaky
  from persistent.
* `script:*`: flow simulation, kaizen sweep, role-mimic harness.
* `neon:migration_chain`: the Alembic chain against real Postgres (database
  `cservice_chaintest` on the Neon branch).
* `neon:seed_realistic_smoke`: `seed_sample_data.py --reset` → `realistic_data.py load`
  (about 200 customers in 9 locales with RTL names and edge-case fields, plus
  bookings and chats drawn from real support dialogs) → `smoke_live_api.py`, all on
  `cservice_seed`. `neondb`, the app's own database, is never touched.
* `data:fetch_dialogs`: refreshes real customer-support dialogs (public Bitext
  dataset) into Neon `cservice_autotest`. Data lives online, not on this disk.
* `frontend:lint`, `frontend:build`: once a day each.
* `suite:shuffled_order` (every 3 days) runs the whole suite in a random file
  order to catch cross-file state leaks. `suite:coverage` (weekly) finds
  untested lines; the three worst modules become "gap" items for the fixer.

Priority = staleness + failing (+48) + changed since last run (+24) - expected
duration. Neon jobs are capped (default 4/day) to stay inside the free compute
allowance.

## When it runs and pauses

`idle_mode: strict` (default): starts after 5 continuous minutes with other processes
using < 70% CPU and > 1 GB free memory (available RAM plus free swap). It pauses (SIGSTOP) when other processes need the CPU
(<5% left), available RAM drops under 300 MB, memory PSI ≥ 20, or swap-in ≥ 8 MB/s.
It resumes after 2 calm minutes, and kills and requeues after 30 paused minutes.

`idle_mode: leftover`: only the memory checks apply. Jobs already run at
SCHED_IDLE + ionice idle, so the kernel gives them only CPU nobody else wants.

## Fixes and pushes

Persistent failures (and coverage gaps, when no failures remain) are handed in
batches of up to 5 to `opencode run --auto` in the worktree
`~/.cservice-autotest/fixes-wt` on branch `autotest/fixes`. A batch only runs
when testing is light, and at most 3 times a day. A fix is kept only if:

* the daemon re-runs the affected test files and they pass,
* no test assertions were deleted, and
* no skip or xfail was added.

Otherwise its commits are reset. Once a day the branch is pushed to
`origin/autotest/fixes` (no force, never `master`). Review and merge it yourself.

## Housekeeping (every 6 h)

The daemon cleans up after itself:

* Run logs older than 7 days, plus temporary build output and caches.
* The `cservice_chaintest` schema is emptied.
* Neon tables are trimmed, and database sizes are checked against the 512 MB
  free tier.
* Low disk triggers an emergency cleanup of its own files plus a note in
  USER_ACTIONS.
