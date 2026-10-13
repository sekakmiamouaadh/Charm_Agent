# Agent behavior and integrations

The Matter bridge stores per-account endpoint reports and short-lived command
results in Django's database. Command acceptance is not an observed state:
the agent reports `queued`, `sent`, `accepted`, `observed`, `failed`, or `expired`
from the command receipt. Power and brightness have separate report times.
The paired iPhone is the controller: while the
app is active it syncs state and executes only its own power/brightness
commands. An offline phone leaves the agent with stale state, which it must
report as such. Each sync includes the age of the last actual Matter report;
polling alone cannot make an unresponsive light appear online. The DeepSeek text agent and GPT-Live client delegation can
list endpoints, request supported commands, retrieve saved recent conversations,
and use the existing bounded web search tools.
They share the same server-side DeepSeek tool loop. Private uploaded PDFs can
be read as bounded embedded text through account-scoped tools; image-only
drawings still require visual review. The approved price catalogue remains
disconnected. Recent device command
results come from the database, while Hindsight is used for relevant
conversation context and historical Home Assistant inventory identities; its semantic results do not establish whether an action
succeeded. State and automation listings are paginated to avoid silently
truncated tool results. Search snippets can be expanded with Tavily Extract
only when the agent needs a specific public source; this is an optional extra
network request, not part of every answer.
Hindsight stores per-user conversation memory only when `HINDSIGHT_URL` points
to a service reachable from the Django web and voice-worker containers. The
local loopback Hindsight instance does not configure the production site.
Customer turns are retained in Hindsight when it is connected. Model replies
are not treated as memory evidence of facts or completed actions. Recent
GPT-Live calls also save account-private `VoiceTurn` records for conversation
recall and asynchronous preference learning. The separate `learningworker`
extracts preferences from owned human messages and voice turns, validates exact
evidence quotes, and applies newer corrections or retractions in source order.
It never learns facts or standing permission from assistant suggestions. These
preferences and recent conversation context reach both the acting model and
the interpretation reviewer; relevant Hindsight history supplements them.
This is durable account learning, not model-weight training. Earlier calls
without recorded turns have no recoverable transcript. Raw audio is not stored.

Automation events distinguish being offered to the app, scheduled as a local
notification, and explicitly acknowledged by the user. None of those states
proves that a person saw or heard the alert. With the current phone-hosted
Matter controller and personal iPhone signing, this implementation does not
provide always-on house control or background push delivery.

Future notification-only time reminders are also registered in advance with iOS
calendar notifications while Charm is active. Once iOS accepts a registration,
that reminder can notify while the app is closed, subject to notification permission
and iOS settings. The native client collects every pending-schedule page before
removing cancelled registrations; a failed page preserves existing reminders.
It refreshes after chat completion, voice phase changes and foreground polling.
Registration IDs refer to automation rules and are distinct from fired event IDs.
Successfully registered reminders suppress duplicate fired notifications; opening a
calendar reminder acknowledges its actual linked events when they become available.
Registration alone never acknowledges that a person saw or heard it. Sign-out clears
registrations and account-specific registration history. Changes made elsewhere while
this phone remains closed are reconciled when Charm next becomes active; they are
not pushed to the phone. Device and mixed-action plans do not use advance local
notifications to report device success, and Matter control still requires the paired
phone controller to be active at execution time.

Home actions use model interpretation of the latest customer turn, recent conversation
and account-owned endpoint data. Customers can use room descriptions and contextual
references; device names and sentence patterns are not language-authorization rules.
The acting model discovers supported controls and proposes a tool call. Before any
immediate command, schedule, watch or cancellation, a separate reasoning call checks
the whole proposal against the original conversation and a bounded account snapshot.
That check excludes tool results, PDF text, attachment names and private model thoughts.
Endpoint labels and rule titles remain untrusted data. Ownership, supported actions,
value ranges, current account access and turn freshness are checked in code; executors
recheck permissions when they run. Reasonable relative brightness changes require a
fresh report. Unclear targets, states or goals need a specific question.

Interpretation requests use the provider's
[JSON output mode](https://api-docs.deepseek.com/api/create-chat-completion/), with
an explicit JSON-only prompt and strict local decision validation.
Interpretation is an additional provider request, admitted and settled through the same
per-step token ledger. It fails closed on malformed/truncated output or unknown provider
outcomes. Device and rule snapshots declare when they are incomplete, so a truncated
list cannot establish uniqueness. Larger Home Assistant homes expose bounded
inventory by the relevant action domains, with actual counts and completeness
flags. A recorded mutation is reused rather than executed again when the model
repeats an identical call in the same turn. Direct Matter and Home Assistant
commands also use a durable, account-owned execution ledger so a reconnect
replaying the same logical request does not enqueue another command. Conflicting
payloads and deleted-command tombstones fail closed. These checks do not
make language interpretation deterministic; live-provider trials complement scripted
regression tests. Command receipts remain the evidence for what actually happened.

[GPT-Live transcript fragments](https://developers.openai.com/api/reference/resources/live/fork-websocket)
do not identify complete turns. Client delegation waits
for a bounded quiet period and can recover a strictly continuous late fragment while
reasoning is unfinished. Each mutation crosses a transcript freshness latch before
execution; recovery cannot replay a started or completed action. Corrections, call
closure and lost supervision invalidate further writes. Final reply event IDs correlate
the Live commentary acknowledgment with the iPhone's pending reasoning indicator.
Every completed voice turn is routed through the server-side DeepSeek reasoning
loop, including ordinary conversation and short confirmations. GPT Live handles
listening and speaking. A transcript fallback covers missing provider delegation,
and stable turn identity coalesces both paths. Longer results are delivered as
acknowledged segments before a final speech instruction, so the voice cannot
announce a partial result as the whole outcome.
The iPhone keeps its microphone disabled until the voice session has started and the
backend confirms its transcript observer is attached to the current monitor lease.

Home Assistant now has a separate account-scoped inventory and outbound command bridge.
The iPhone discovers and imports every entity domain; an optional always-on home
process enables app-closed control without exposing a LAN server to the cloud.
Inventory identity snapshots may be indexed in Hindsight, while live state and
command receipts stay authoritative in the database. An ordered state stream and
periodic baselines keep quiet devices fresh; registry refreshes cannot consume a
state transition before automation evaluation. Rules and schedules can combine
Matter and Home Assistant triggers and actions. Observation-anchored timed
hold/finish actions currently remain Matter-only. The initial house overview
describes actual connected systems, rooms and tool routes, while live state tools
supply evidence for a particular proposal. Contextual goals can produce a useful
suggestion; suggestions require acceptance before device writes. There are no
phrase-triggered bedtime or device-selection scripts.
See [Home Assistant](home-assistant.md)
for setup, supported tool boundaries, and validation limits.
