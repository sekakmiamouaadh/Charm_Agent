# Timing corrections and evidence — 13 October 2026

## Changes in this workspace

1. Relative timers now use a server-owned request timestamp, rather than the later tool-creation time. Voice uses the latest unique human transcript fragment, captured before reasoning starts. A continuation/correction changes that anchor; duplicate packets and assistant speech do not. Text starts its clock at agent entry. Absolute clock-time validation is unchanged.
2. A timer that expires while reasoning finishes retains its deadline and becomes immediately eligible. More than 30 seconds late requires a new request. An idempotent retry returns the original saved plan/deadline, even after expiration. Timed device durations still start after the initial matching observation; these are different semantics.
3. Automation scanning defaults to 100 ms instead of one second. `--poll-interval` supports 0.05–5 seconds; processing time is subtracted from the wait and long batches drain immediately. Database/OS/bridge work can add delay beyond the interval. Ten scans per second adds idle database reads; tune the interval under production load.
4. A complete single saved schedule/watch can finish with its truthful receipt after planner reasoning and independent review. A fresh strict `request_complete=true` attestation must cover the entire human goal. Missing/false/malformed coverage, additional questions, partial plans and timed-action durations continue the normal reasoning loop. There is no keyword routing and no removal of planner/reviewer reasoning.
5. Before rendering a schedule answer, server-owned receipts refresh the owned plan's execution state and bounded action outcomes. A fired attempt is not success. Accepted/pending/unverified effects stay unverified; notification insertion does not prove the phone displayed it. Refreshing never re-executes a plan.

## Measured local scheduler dispatch

The actual worker command ran against a fresh PostgreSQL 18 fixture, with 12 synthetic inbox reminders per interval, spread over one second. No provider calls, house devices, audio or real accounts were involved. Lateness is the event insertion timestamp minus its stored due time.

| Poll interval | Median dispatch lateness | Maximum lateness | Samples |
|---|---:|---:|---:|
| 1 second | 516.486 ms | 874.939 ms | 12 |
| 100 ms | 76.520 ms | 120.121 ms | 12 |

This run reduced **median scheduler dispatch lateness by 6.75×**. It does **not** establish a 6.75× end-to-end voice improvement. Raw values: [scheduler-local.json](benchmarks/2026-10-13/scheduler-local.json). Reproduce with `CHARM_BENCHMARK_DATABASE_URL=... .venv/bin/python tools/benchmark_scheduler.py`; the tool refuses anything except a disposable `charm_benchmark_*` database on loopback.

## Existing live voice baseline

The preserved [step report](benchmarks/2026-10-13/report.html) records earlier real GPT Live + DeepSeek calls with a simulated Home Assistant bridge. It predates these standalone changes and contains one sample per phrase/release, not a distribution. In the latest recorded timer case, a five-second schedule was saved 7.156 seconds after speech ended and became due 12.154 seconds after speech ended: processing incorrectly restarted its five-second countdown. The new clock fixes that source of drift, but cannot retroactively execute a deadline already missed during reasoning.

The same baseline reported roughly 6.26–6.46 seconds to the first outcome transcript for immediate on/off, and 9.29 seconds for the timer. The timer included a final planner call of about 1.29 seconds. The new covered-plan path removes that call when a fresh review attests to complete coverage; incomplete requests still need it. These old durations are not measured savings for this release.

Remaining end-to-end costs include provider transcription/end-of-turn, planner reasoning, independent action review, bridge/device acknowledgment, speech generation and playback. Hindsight semantic refresh is asynchronous and cached local memory/preferences remain on the foreground path; provider-side memory outages still require service diagnosis. The unchanged 2.5-second write/delivery settle gate overlaps early reasoning to protect late negations. It was not shortened blindly.

A new real microphone/device run is required to measure speech-end → command observed → first audible receipt with calibrated clocks, interruptions and unavailable devices. No claim of five-times-faster whole-app voice is supported yet. Container startup and native simulator/physical-speaker checks were not rerun in this Linux-only extraction.
