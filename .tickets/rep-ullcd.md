---
id: rep-ullcd
status: closed
deps: []
links: []
created: 2026-12-30T21:31:23Z
type: task
priority: 2
assignee: Stavros Korokithakis
---
# Notify only after 3 failed cycles in a row

ready for implementation

Objective: single transient IMAP failures (LOGIN EOF, 60 s read timeouts) send a 'Cycle failed' ntfy that needs no action. Send it only when 3 cycles in a row fail; reset the count after a good cycle. Body unchanged (errors of the cycle that reaches the threshold).

Scope: main.py, README.md.

Non-goals: config key for the threshold; 'recovered' message; timeout changes; aborting the cycle early after a timeout; changes to 'Gave up' or 'Support bot stalled'.

