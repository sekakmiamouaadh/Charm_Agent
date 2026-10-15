# Learned home skills — 15 October 2026

Charm can save a discovered device procedure, retrieve it in later conversations,
apply it to a requested state, and learn from the resulting Home Assistant reports.
This is persistent account data, not model weight training or executable code.

## Tools and behavior

- `list_home_skills`: paginated retrieval of owned procedures, desired values,
  recipe versions, and verified success/unconfirmed-or-failed use counts.
- `learn_home_skill`: save/update a named state guard and desired-value-to-action
  map, using only account-owned entities and advertised targeted HA services.
- `use_home_skill`: inspect a fresh state, skip an already-satisfied goal, otherwise
  queue one command. Recheck the state and recipe version before dispatch.
- `get_home_skill_result`: read/wait for feedback without replaying the command.
- `forget_home_skill`: disable the recipe. Already-started actions can still finish.

Each actual use records its recipe version. Matching post-dispatch HA state plus
service acknowledgment records success exactly once; acknowledgment alone does
not. Stale, superseded, failed, late, or unavailable evidence cannot confirm it.
Timeouts/failures are retained. Changing a recipe starts a new version and resets
its current evidence counters; historical uses remain. Already-satisfied goals
send no command and do not inflate success counts. Concurrent pending requests
cannot queue a second toggle for the same state guard.

Skills can be registered automation actions with `tool=use_home_skill`, `skill_id`,
and `desired_value`. A valid watch remains active when a pending action prevents
safe dispatch. Canceling a watch cancels its undispatched skill commands, while
started commands retain their real outcomes.

Production enables autonomous registered-tool selection. The same reasoning
model discovers capabilities, uses saved skills, checks feedback, saves corrections,
and writes its own grounded answer. Account permissions, advertised schemas,
request cancellation, quota accounting, and durable execution identities remain
server-enforced. Retrieved knowledge does not authorize unrelated actions.

## TV correction

Live testing established that the TV wakes with its remote `KEY_POWER` toggle;
the tested wake automation, discrete power-on key, and discrete power-off key did
not produce the requested change. The learned recipe maps desired on/off to that
single power key, guarded by the matching TV's fresh reported state. No Samsung
transport fallback is hardcoded into the bridge. The live account recipe and
entity identifiers are stored privately, outside source control.

The existing light-on → TV-off rule now uses the guarded recipe. If HA already
reports off, no toggle is sent. HA can still misreport physical device state;
receipts explicitly distinguish reported state from physical confirmation.

Version **0.2.44 (45)** also adds fresh media-player preflight checks in the iPhone
and Python bridge: already-satisfied power/mute requests send no service call;
unsafe off/mute requests fail when the required state cannot be read. The skills
and rule repair run in the backend and work with the installed bridge protocol.
Native preflight changes require a new Codemagic build and installation.

## Validation and deployment

Migration `0022_homeskill_homeskilluse_and_more` adds two tables and a nullable
AutomationEvent link. Back up production before applying it. The old release is
compatible with the additive schema, but it does not execute skill actions;
restore the privately backed-up rule if rolling back to that release.

Backend regressions cover no-op protection, real-state learning, event-before-ACK,
account isolation, stale-state refusal, execution deduplication, recipe changes,
expiry, guarded automation settlement/cancellation, and concurrent admission on
PostgreSQL. Native tests run in Codemagic; Linux checks are not native validation.

## Verified rollout

- Deployed code: `50b0731b890f83bf5a74be886356475dbab812bd`, image
  `charm-agent:oracle-50b0731`. Public health reported this revision and all five
  agent containers were healthy after activation.
- A private server-side database backup was created and its archive checked.
  The additive migration applied successfully. The prior release is retained.
- The account's TV recipe was saved and the existing light rule updated in one
  transaction. Its prior action plan was backed up privately on the server.
- Full local backend suite: **950 tests, 929 passed, 21 skipped**, no failures.
  **28 focused PostgreSQL tests passed**, including concurrent power-key
  admission and event/acknowledgment races; the disposable database was removed.
- Python syntax, YAML and Codemagic embedded shell validation passed; migration
  generation reports no outstanding model changes. Native tests/archive still
  require Codemagic and have not run on this Linux machine.
- The home bridge was offline after rollout, with the last TV report too old
  for control. No post-rollout physical TV-off result is claimed.
