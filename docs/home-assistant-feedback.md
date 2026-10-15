# Home Assistant feedback — 15 October 2026

Version 0.2.43 (44) fixes missing command feedback in the native app and backend.

## Findings

- The previous control tool returned after at most 3 seconds, with only 0.75
  seconds of grace after service acceptance. Production TV receipts sometimes
  arrived more than 3 seconds after queueing, so the original answer missed them.
- HA state events arriving after dispatch but before the cloud acceptance receipt
  were excluded from confirmation. The separate event and command paths race.
- `media_player.select_source` had no effect predicate. The phone also discarded
  `source` when sanitizing observations, although the backend allowed it.
- Remote button and toggle services have no generic checkable target state.
  An HA acknowledgment must be reported as such instead of waiting indefinitely
  for state confirmation this contract cannot provide.

## Changes

- Keep fresh, owned state evidence after dispatch while a command is started;
  promote it only after the service acknowledgment arrives, and only if every
  supported effect matches. Pre-dispatch, stale, superseded, unavailable, and
  rejected outcomes cannot confirm a command.
- Wait up to 8 seconds overall and 5 seconds after acceptance for supported
  state confirmation, returning immediately when confirmation arrives. Services
  without a supported state predicate return promptly on acknowledgment.
- On iPhone, perform bounded follow-up reads of the exact target for 5 seconds
  after an accepted response without confirmation. These checks run separately
  from the command queue and never replay a service. Sign-out/disconnect and a
  newer command for the same entity cancel pending checks.
- Preserve safe source/mode attributes, verify requested TV sources, and show
  acknowledgment/confirmation in a separate last-command section in HA settings.
  This section is independent of periodic inventory sync messages.
- Keep acceptance distinct from observed HA state. Neither establishes physical
  completion beyond what the integration itself reports. The agent prefers
  explicit power state services instead of toggle for on/off requests.

No schema migration or HA credential transfer is required. Both the backend
release and rebuilt phone app are needed for the complete fix. The Python
always-on bridge benefits from the backend event-race and wait fixes without
changing its service execution logic.

## Verification

Backend regression tests cover the event-before-acknowledgment race, delayed
feedback, stale/superseded/rejected evidence, exact source matching, prompt remote
acknowledgment, and at-most-once dispatch. The suite also includes a real local
HTTP/WebSocket HA simulator.

The Codemagic workflow runs the native HomeAssistantTests on an available iPhone
simulator before packaging the unsigned IPA. Native tests cover delayed reads,
sign-out during feedback, safe attributes, independent inventory/command/event
paths, and existing pairing behavior. Linux validation cannot replace that run.

After installing the rebuilt app, test TV power, source changes, and remote keys
against the real home. Verify both the spoken/chat response and HA's reported
state. Device behavior has not been inferred from automated test results.

## Verified release

- Backend code revision `36caadeff77afb16f4556a69310c58a14d84a3f3` is deployed.
  Public `/api/v1/agent/health/` returned this revision with status `ok`; all five
  agent containers were healthy after activation.
- Image `charm-agent:oracle-36caade` was built on the existing Oracle server.
  A private database backup was created and its archive structure checked before
  activation. The previous source/image release remains available for rollback.
  Django checks passed, and `migrate --check` required no schema changes.
- Full local backend suite: **923 tests, 903 passed, 20 skipped**, no failures.
  Seven focused tests also passed against an isolated PostgreSQL container,
  including concurrent command claims and duplicate state feedback. That fixture
  container and its data were removed after the run.
- Python syntax, Codemagic YAML, and embedded shell syntax checks passed.
- Native simulator tests and the new phone archive must run in Codemagic; they
  have not been run on Linux. The next artifact is version **0.2.43 (44)**.
  Real-home behavior still requires testing after installation.
