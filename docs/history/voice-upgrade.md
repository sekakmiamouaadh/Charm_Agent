# Natural voice and durable account memory

Charm keeps `gpt-live-1` with the existing DeepSeek tool backend. The speaking prompt follows [OpenAI’s GPT-Live prompting guide](https://developers.openai.com/api/docs/guides/live-prompting): ordinary conversation stays in the live model, while requests requiring tools or careful reasoning delegate to the server. It keeps the documented backchannel, interruption and delegation headings.

Ordinary web and iOS calls start by listening without injecting a greeting. Routine delegation waits quietly, and longer work can give one useful progress update. Explicit verified automation announcements remain supported. The iOS client change is version **0.2.36 (37)**.

## Memory

Text turns, finalized redacted voice transcripts, command receipt revisions, automation plans/events/execution identities and Home Assistant inventory identities have account-owned durable records. A separate `run_account_memory` worker scans bounded source pages, records immutable outbox revisions, retries ingestion with stable Hindsight document IDs and owned leases, and requires confirmed success before marking a revision indexed. Existing saved sources are backfilled; previously unrecorded audio cannot be reconstructed.

New calls, text turns and delegated voice requests automatically receive bounded recent history and the last successful Hindsight snapshot. A small portion of the prompt budget is reserved for each source. Semantic recall refreshes in a bounded background thread; a new topic on a cold cache may need the explicit memory tool or a later turn. Memory writes never block a spoken or streamed reply. Account access is still checked before and during tool execution.

History is data, not authority. A remembered request never initiates a new action; an assistant transcript never proves device completion. Matter completion uses the existing post-command matching-observation predicate. Home Assistant service acceptance is distinct from physical completion. Known credential patterns are redacted; raw audio, request headers, provider credentials and model reasoning are not indexed.

Voice delegation also receives a small identity/capability snapshot of owned devices, avoiding a discovery hop when the target is unambiguous. This snapshot contains no state, and a partial list cannot establish uniqueness. Current-state tools and the independent mutation check remain required.

## Scheduling

Due reminders and timed actions retain account-first locking but skip a contended owner so another household can progress. One bounded refill avoids a busy owner filling the first candidate batch. The worker keeps a one-second start-to-start cadence, and settled receipts reuse joined ownership/device rows while still reading fresh command results. Existing observed-state anchors, cancellation, duplicate protection and restart recovery remain unchanged.

Scheduled device executors currently cover Matter; Home Assistant control tools do not yet implement future service schedules.

## Verification and deployment

Production requires migration `0016` and the `memoryworker` service in `docker/compose.oracle.yaml`. See [the Oracle runbook](../../docker/deploy/ORACLE-RUNBOOK.md). A database backup precedes migration; the schema change only adds tables and is compatible with rolling back application code. Remove the new memory worker when rolling back to a release without it.

Release verification on 2026-10-12: all 568 Charm backend tests passed on isolated PostgreSQL 18.6, with no skips; native simulator verification passed 32 unit tests and the voice-screen UI test. The web startup/transcript regression, migration drift check and whitespace check also passed. Live voice smoke results are recorded separately after deployment. No test result alone establishes that physical home devices changed state or that a human listener prefers the voice.
