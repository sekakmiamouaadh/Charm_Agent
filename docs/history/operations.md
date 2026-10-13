# Agent operations

Commands below run from the repository root. For production deployment, use the
[Oracle runbook](../../docker/deploy/ORACLE-RUNBOOK.md).

Successful DeepSeek turns log acting-model, tool and total time, tool names,
input/output tokens, and provider-reported cache reads without logging prompts
or device details. `interpretation_checks` counts candidate-write checks,
including deterministic validation and receipt reuse. `review_model_calls`
counts completed provider interpretations, and `review_cache_hits` counts
same-turn successful receipt replays. `review_ms` / `review_steps_ms` include
local interpretation preparation and cache checks. `tool_ms` includes this
interpretation time; subtracting `review_ms` estimates executor time. Older
logs have no separate review measurement. To summarize a server log offline:

```bash
python3 charm-agent-ai/scripts/agent-metrics.py /path/to/server.log
```

Compare p50/p95 latency and cache-read ratio before and after a deployment,
using comparable traffic. Cache writes, failed turns and billed cost are not
measured by this log; confirm those in provider usage data. The local LiveKit
trial below now uses the same server agent loop and is included in these
server-turn metrics.

The acting model reasons from the human conversation and chooses the tools.
Account data is supplied when it chooses a discovery, history or memory tool.
Independent read-only tools can run together; an action depending on their
results needs another acting-model step. Every new proposed write also has a
separate interpretation of the original human conversation, without tool/PDF
instructions. This catches intent and timing mismatches that ownership and
valid arguments alone cannot catch.

An identical successful normalized proposal in that same turn reuses its
recorded receipt after fresh ownership, capability, authority and stale-turn
checks, provided no intervening successful mutation invalidated that effect.
Power and brightness writes invalidate earlier receipts for the same endpoint;
successful cancellation invalidates the related plan-creation receipt.
Reusing a valid receipt makes no extra interpretation-provider call, token reservation,
executor call or write-latch call. Failed or denied proposals and changed
arguments still follow the full path. Receipt reuse never crosses turns.
Authority is queried afresh on every existing guard, in one SQL query for
owners and verified customers; no permission cache delays revocation.

[Timed device actions](timed-actions.md) documents complete temporary-state
plans, persisted creation identities, observation-based deadlines, cancellation,
voice confirmation and migration `0014`. These durable creation identities are
separate from the same-turn receipt cache.

Matter control already waits up to 3.5 seconds for a receipt. An observed,
failed or expired result supports an immediate answer. The model can request
more confirmation for queued, sent or accepted results, whose state remains
unverified. Command observation is the receipt evidence; reading device state
again does not make a command's receipt more authoritative.

Local scripted-provider tests prove the call counts, checks and accounting,
not real-model tool choices or wall-clock speed. Live before/after comparisons
need equivalent traffic. Single new writes retain their interpretation call;
saved calls apply to repeated successful proposals or avoidable status checks.

Each DeepSeek provider call has a `TokenReservation` ledger row. A validated
usage report settles its hold once; a confirmed provider rejection releases it.
Unknown outcomes remain `uncertain` and continue to reduce the allowance.
Staff can inspect `TokenReservation.objects.filter(status="uncertain")` in the
Django shell and use `quota.reconcile_uncertain(reservation_id, actor=..., note=...,
prompt_tokens=..., completion_tokens=...)` after checking provider usage. Use
`confirmed_nonbilling=True` instead of token counts only when the provider
confirms no bill. An abandoned `active` row can be reconciled after one hour.
The migration records older unattributed holds as uncertain; their original
request times and billing outcomes cannot be reconstructed locally.
Before applying migration `0013`, drain in-flight DeepSeek requests and stop
the old workers, then migrate and start the new code. The redeploy script does
this with a 120-second graceful stop, causing a short web interruption.
A concurrent old-code settlement during the backfill could otherwise leave an
inaccurate legacy row.
