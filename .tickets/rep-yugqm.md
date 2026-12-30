---
id: rep-yugqm
status: open
deps: []
links: []
created: 2026-12-30T16:57:58Z
type: task
priority: 2
assignee: Stavros Korokithakis
---
# Add network timeouts, stall watchdog and per-cycle log

ready for implementation

Objective: the support bot hung silently from about 22 Dec 2026 (container Up, logs stopped, restart fixed it). IMAP (imap_tools MailBox, timeout=None by default) and SMTP have no timeouts, so a dead connection blocks forever with no error and no ntfy. Make hangs impossible or, failing that, noticed and recovered.

Scope: main.py, README.md.

1. Timeouts: 60 s (one module constant) on every MailBox(...) (monitor loop and send_reply) and smtplib.SMTP(...). A timeout then raises and goes through the existing error/notification paths.
2. Watchdog: daemon thread. Main loop records progress (monotonic timestamp) after each email processed/attempted, after each folder, and after each cycle (including after failed ones). If no progress for check_interval + 30 minutes, the thread sends ntfy (title 'Support bot stalled', body with no customer data) and calls os._exit(1) so Docker (restart: unless-stopped) restarts the bot. Not started with --confirm (bot waits on input() for a human). Started in other modes, including --once.
3. Per-cycle log: one line per folder per cycle with UTC ISO timestamp, folder name, number of messages in folder, number new (attempted this cycle), number failed this cycle. No sender/subject. Printed even when nothing is new (this replaces nothing else; existing prints stay).
4. README: document the watchdog, the stall notification, and that it exits so Docker restarts it.

Non-goals: config keys for timeouts or watchdog limit; UIDVALIDITY tracking; external heartbeat service; 'recovered' message; retry policy changes; tests; unrelated refactoring.

Caveats: sys.exit in a thread does not exit the process; use os._exit. Progress must be per email, not per cycle, because one cycle can legitimately exceed 30 minutes (each LLM call can take up to the SDK default of 10 minutes). Keep the progress state minimal (one shared float is fine under the GIL).

## Design

Accepted risk: a watchdog kill between send and save_state can cause a duplicate reply after restart; same as any mid-cycle crash today, and rare once timeouts exist. Rejected: limit based only on check_interval (kills a busy bot); external heartbeat (owner prefers ntfy only; host-down is not covered, accepted).

