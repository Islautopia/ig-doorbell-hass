# Handoff - live state of the integration (newest first)

Short entries: what changed, what is believed vs measured, what waits for Iñaki. Long reasoning
lives next to the code (module docstrings) and in docs/.

## 2026-12-10 - 1.8.1: webhook retried until confirmed (ER19 incident) - branch `webhook-retry-fix`

- **Incident**: ER19's Home Assistant started with the network down; the webhook was never configured
  again once the polls recovered. No rings, door not opening from the apps, every entity healthy.
- **Root cause reproduced in a test (NOT verified on ER19's logs, no access)**: with no usable LAN
  address of its own, `_local_base` returned None and `_async_configure_doorbell` returned "done"
  with no retry. `tests/test_webhook_link.py::test_er19_ha_without_an_address_at_setup_is_retried_too`
  was red on 1.8.0. The other candidate (a second failed retry parking the one-shot listener) did
  NOT reproduce: `DataUpdateCoordinator` calls listeners on every successful refresh. On ER19 the
  confirming log line would be "Home Assistant does not know its own address on the local network".
- **Fix**: `webhook_link.py` (read its docstring before touching it - landmine). Retry on every good
  poll + own backoff timer, read-back of the stored URL every ~10 min and when the doorbell comes
  back, never overwrites another Home Assistant's URL, diagnostic sensor `webhook_link`
  (ok/pending/failed), repair issue after 5 min.
- **Waits for Iñaki**: merge to main, release, deploy to the Home Assistants (ER19 first). After
  deploying, check the sensor "Door-open link with Home Assistant" reads OK on each one.
