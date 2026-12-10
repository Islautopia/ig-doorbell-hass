# Webhook retry fix - progress note (2026-12-10, interrupted at the usage limit)

Branch `webhook-retry-fix`, based on `origin/main` = v1.8.0 (f6e598b). The local `main` ref of the
dev checkout is stale (1.6.0, f12cbdc); `scripts-y-automatizaciones` (1.5.3) is already in main.
v1.8.0 is the latest GitHub release, so it is what HACS offers; which version the affected
installation runs was NOT verified (no access to it; its notes last recorded 1.6.0 in October).

Scope (from the coordinator): 1 retry that really works (on every successful refresh / timer with
backoff until confirmed), 2 periodic verification of the webhook URL configured on the doorbell,
3 repair issue + diagnostic entity "door-open link with Home Assistant" (es,en,fr,it,de,pt),
5 landmine comment + handoff entry. Firmware/app proposal DROPPED. Version bump 1.8.1.

## Done so far
- Worktree created. Code read: `__init__.py` `_async_configure_doorbell`, `_schedule_retry`,
  `_retry`, `_watch_name`, `_watch_doorbell`; `coordinator.py`.

## Root-cause candidates (NOT yet proven by a test)
- `_schedule_retry` is a one-shot listener; a failed retry calls `_async_configure_doorbell`
  with `first_time=False`, which returns False WITHOUT logging, and re-registers the listener.
  `DataUpdateCoordinator` only calls listeners when data changes or `last_update_success`
  flips, so a silent second failure can leave the retry parked forever with no trace.
- At setup with the first refresh failed, `_sync_name` renames the entry to the generic name
  (data is None); the first good poll renames it back, which fires the update listener and
  reloads the entry. Interaction with the parked retry task to be checked.
- Next step: reproduce with a test (network down at setup, then up) before fixing.

## Test environment
- UPDATE 2026-12-10 (second agent): Docker Desktop IS running and the `igd-test` image exists;
  use it as CLAUDE.md describes. The second agent stopped immediately at the 97 % usage guard,
  before any code change. Next agent: start at "reproduce with a test" above (scope unchanged:
  points 1, 2, 3, 5; firmware/app point 4 dropped; bump to 1.8.1; no merge/tag/release/deploy).
