# Timed device actions

Charm represents an immediate temporary device change as one durable plan. The
acting model discovers this account's endpoints, reasons about the conversation,
inspects existing automations, and chooses `execute_timed_action`. A separate
interpretation reviews the initial change, duration and final change together.
Code rechecks ownership, capabilities, value ranges, current account access and
turn freshness before admitting the write. Device names are untrusted labels;
there is no command-phrase or saved-name routing rule.

The tool accepts exactly these six fields; execution identities are supplied by
the backend and are not model arguments:

| Field | Contract |
| --- | --- |
| `title` | A nonempty title of at most 160 characters, without control characters |
| `device_id` | An owned endpoint ID or a unique owned endpoint name, resolved through discovery |
| `action` | `power` or `brightness`, supported by the endpoint |
| `initial_value` | Power: `0` or `1`; brightness: an integer from `1` to `100` |
| `final_value` | A supported value for the same endpoint and action, different from the initial value |
| `duration_seconds` | A whole number from `1` to `366 * 24 * 3600` |

For “on for five seconds, then off,” the model supplies `power`, initial value
`1`, final value `0`, and duration `5` for its resolved endpoint. It does not
split the request into immediate control followed by `schedule_action`.
`execute_timed_action` always starts now: a request to start in the future does
not authorize this tool's immediate initial change. Ordinary reminders and
scheduled future actions retain `schedule_action`; its relative delay starts
when the schedule is first saved. An absolute `due_at` must include a UTC offset.
The interpreter considers the configured time zone and any explicit customer
zone. Stored deadlines are timezone-aware.

The plan and initial command commit in the same database transaction. A failed
plan write leaves no executable initial command. Creation requires a controller
heartbeat within 30 seconds. A saved plan initially has no deadline: it is
waiting for evidence that its initial state happened.

| `phase` | Persisted meaning |
| --- | --- |
| `waiting` | Initial command exists; countdown has not been reconciled. A matching observation may already be present while the worker has not yet processed it. |
| `armed` | The initial command has a matching observation. `anchor_observed_at` and `due_at = anchor_observed_at + duration_seconds` are recorded. |
| `finishing` | The deadline was reached and one final command was queued. Its resulting state remains unconfirmed. |
| `completed` | A matching observation after the final command verifies the final state. The plan is disabled. |
| `failed` | The plan could not complete or its evidence could not be verified. The failure code remains available; a physical change may already have happened. |
| `cancelled` | Future steps were disabled. Undispatched commands were withdrawn; dispatched commands may still finish. |

A command marked `succeeded` is not sufficient evidence by itself. The shared
receipt predicate requires a matching observed value and an observation at or
after all available creation, dispatch and recorded start timestamps. Power
must match exactly; brightness allows a difference of one
percentage point. The timed worker also rejects an observation in its future.
Command receipts, timer anchors and automation success alerts use this same
evidence predicate. `queued`, `sent` and `accepted` do not arm the countdown.

Observation timestamps are estimates derived from an authenticated controller
report: the server's receipt time minus `report_age_seconds`. They are not an
absolute hardware timestamp or an independently measured physical transition.
The controller reports the age of the actual Matter read/report, rather than
making old state fresh through polling. `command_age_seconds` similarly permits
the backend to reconstruct a start time. Transport delay and the controller's
reported ages can affect the estimate. A source-marked Matter sync can reconcile
an accepted command when a matching post-start report arrives.

An initial command expires after 60 seconds without confirmation. Missing,
failed, expired, mismatched or unavailable initial evidence fails the plan and
creates no final command. The initial physical change may nevertheless have
happened; the failure does not undo it. A confirmed receipt received before
expiry retains its observation-based deadline. If that deadline is already
past when the worker sees it, the worker queues the final action on that tick,
rather than starting the duration again. A final command expires 90 seconds
after it is queued. A final failure, missing receipt or invalid observation
keeps the outcome failed or unverified, rather than reporting that the device
reached its final state.

Phases, observations, execution identities, deadlines and command links are
database records. Worker restart or voice-session closure does not erase an
admitted plan. The automation worker reconciles them without asking a model to
choose another action. Account, plan and command locks serialize admission,
cancellation and dispatch; one committed transition creates one final command.
A database error rolls back that transition and is retried on a later worker
tick. Production concurrency guarantees depend on PostgreSQL row locks, rather
than the local SQLite preview's behavior.

Creation retries with the same server-owned identity and normalized payload
return the existing plan without resetting its deadline. A cancelled or fired
plan is not recreated by that identity; reusing it with a different payload is
rejected. Equivalent active timed plans for the same endpoint and action also reuse
the existing plan, even if their display titles differ. An incompatible active
plan, or an unexpired dispatched command from a previous plan, blocks another
timed plan for that endpoint, including across power and brightness: native
brightness commands can also turn the endpoint on. A new human turn can represent a new
request after the earlier plan is terminal. These are bounded creation and
transition guarantees, not universal semantic deduplication or exactly-once
physical execution: the phone may receive an unacknowledged absolute command
again until expiry.

Effect identities include a local generation after a relevant successful
intervening mutation invalidates an earlier receipt. This permits an explicit
cancel-and-replace sequence in one turn. Identical submitted effect identities
deduplicate creation; a new model-generated replay of an entire conversation
does not guarantee the same effect sequence or identities.

Cancellation cannot recall a command the phone has already claimed or the
device has accepted. Its receipt includes `in_flight_count` when those commands
remain eligible to finish, and must retain that uncertainty in spoken/text
reporting. It does not restore a prior state or prove that an ON/OFF change was
prevented. Cancelling a timed plan after ON was observed also removes its future
OFF; the device can remain ON. Inspect current state and recent actions before
retrying an uncertain operation.

The worker normally polls once per second. The current native controller checks
commands while the app is foregrounded, approximately every 750 milliseconds
during voice/chat work and every two seconds while idle, plus execution and
network time. The phone must remain signed in, active, paired and reachable for
Matter execution. A persisted deadline can survive worker downtime, but cannot
make an unavailable phone act. Resumed processing can therefore execute a
follow-up later than its deadline. A five-second plan is an observation-based
server deadline, not a guarantee of an exact five-second physical light pulse,
always-on control, or background iPhone execution.

The iPhone wire format remains compatible: commands still contain `id`,
`node_id`, `endpoint`, `action` and `value`, and confirmation uses the existing
Matter observation and age fields. This backend change includes no native app
change. An older installed build that sends only optimistic state can maintain
a controller heartbeat but cannot supply verified observation evidence. The
installed build's reporting support still needs to be checked; unchanged wire
format does not establish which code is installed on a particular phone.

Mutation replies are rendered from all decisive backend receipts. An observed
ON does not conceal a rejected OFF schedule, and saving a timer does not prove
that either action executed. Read-only answers can remain model prose. GPT-Live
is instructed to preserve these distinctions when it speaks a backend result;
its paraphrase remains model-generated, rather than a new execution receipt.
The bridge retains full backend receipts. Voice commentary relays a whole
message only within a conservative 480-byte UTF-8 budget; larger results direct
the user to recent actions and automation history before retrying. It does not
cut off later failures or arm a clarification whose question was not relayed.

A trusted backend clarification arms a transient confirmation window of 120
seconds. A subsequent human transcript reaches backend reasoning even if Live
does not emit another delegation. The bridge does not parse confirmation words
as permission: the model interprets approval, refusal or correction with the
original request and backend question, then proposed writes follow the same
independent review. Automatic continuation waits the full 2.5-second settling
window and the transcript quiet guard. Speech that pushes quiet beyond the
deadline fails closed and asks for the full request again. Late frontend
handoffs are bound to transcript serial/version, timing and the existing
request before reuse; a distinct request keeps its own identity. Interruption,
closure, lost supervision and revoked access retain their mutation guards.

Live transcript fragments have no authoritative utterance-end signal. The
settling window reduces prefix-execution risk but cannot prove that speech is
complete. A correction received after write admission cannot undo a physical
change, and that admitted write is never replayed as fragment recovery.
Pending clarification state expires or is cleared on invalidation/closure; it
is not persisted through a monitor process restart. An admitted timed plan is
persisted independently of that voice state.

Migration `0014_durable_timed_actions` is required before the new runtime starts.
It adds `AutomationExecution`, execution identities, timed-plan phase/command
links and constraints, plus cancelled/unverified outcomes. Existing reminders
and watches retain their original triggers and deadlines. Follow the
[Oracle runbook](../../docker/deploy/ORACLE-RUNBOOK.md) for backups and coordinated
schema/image changes; stop old app and automation workers before migrating and
start the matching new code afterward. Review rollback against persisted timed
plans before reversing their schema. The previous runtime cannot reconcile
`after_command` plans. Finish or cancel and reconcile those plans, checking any
dispatched commands, before returning to that runtime. Do not reverse the new
schema while admitted timed plans or their commands still need reconciliation.

Local verification uses scripted model responses, fictional endpoints and test
databases. It covers intent review, truthful partial outcomes, duration anchors,
late/missing observations, transactional rollback, duplicate requests,
cancellation, expiry, worker restart and voice interruption. Real concurrent
worker/cancellation/admission races require the PostgreSQL test cases; preview
SQLite skips those cases. Run focused tests from the repository root:

```bash
website/.venv-linux/bin/python website/backend/manage.py test \
  apps.charm.tests.test_timed_actions \
  apps.charm.tests.test_scheduler_hardening \
  apps.charm.tests.test_scheduler_dispatch_concurrency \
  apps.charm.tests.test_timed_intent \
  apps.charm.tests.test_mutation_reporting \
  apps.charm.tests.test_voice_confirmation \
  --settings=config.settings.preview
```

At review time on 2026-10-03, this work has not been deployed and production
remains at `9b8f0ea`. No real model
provider, physical device or installed iPhone trial was performed for these
changes; local test passes do not establish model comprehension, microphone
behavior, physical timing or production deployment health.
