#!/usr/bin/env python3
"""Summarize privacy-safe Charm agent timing and provider usage log lines.

Reads successful turns only. Older logs without separate interpretation-review
timings remain supported; missing timings are never treated as zero. Cache
writes cannot be inferred from missed input tokens.
"""

import argparse
import re
import sys
from math import ceil


FIELDS = re.compile(
    r"Charm agent turn steps=(?P<steps>\d+) "
    r"(?:interpretation_checks=(?P<interpretation_checks>\d+) )?"
    r"tools=[^ ]* model_ms=(?P<model_ms>\d+) tool_ms=(?P<tool_ms>\d+) "
    r"total_ms=(?P<total_ms>\d+) prompt_tokens=(?P<prompt>\d+) "
    r"cached_prompt_tokens=(?P<cached>\d+) completion_tokens=(?P<completion>\d+)\b"
)
REVIEW_MS = re.compile(r"(?:^|\s)review_ms=(\d+)(?=\s|$)")
REVIEW_STEPS_MS = re.compile(r"(?:^|\s)review_steps_ms=(\d+(?:,\d+)*)(?=\s|$)")
REVIEW_COUNTS = {
    name: re.compile(r"(?:^|\s)" + name + r"=(\d+)(?=\s|$)")
    for name in ("review_cache_hits", "review_model_calls")
}


def percentile(values, percentage):
    return sorted(values)[max(0, ceil(len(values) * percentage) - 1)]


def summarize(lines):
    turns = []
    for line in lines:
        match = FIELDS.search(line)
        if match:
            turn = {name: int(value) for name, value in match.groupdict().items()
                    if value is not None}
            suffix = line[match.end():]
            review = REVIEW_MS.search(suffix)
            if review:
                turn["review_ms"] = int(review.group(1))
                turn["tool_executor_estimate_ms"] = max(0, turn["tool_ms"] - turn["review_ms"])
            review_steps = REVIEW_STEPS_MS.search(suffix)
            if review_steps:
                turn["review_steps_ms"] = [int(value) for value in review_steps.group(1).split(",")]
            for name, pattern in REVIEW_COUNTS.items():
                count = pattern.search(suffix)
                if count:
                    turn[name] = int(count.group(1))
            turns.append(turn)
    if not turns:
        return "No successful Charm agent turn metrics found."
    result = [f"Successful turns: {len(turns)}"]
    for name in ("total_ms", "model_ms", "tool_ms", "steps"):
        values = [row[name] for row in turns]
        result.append(f"{name}: p50={percentile(values, 0.50)} p95={percentile(values, 0.95)}")
    result.append("tool_ms includes interpretation review when enabled; executor time is "
                  "estimated only for turns with review_ms.")
    for name in ("interpretation_checks", "review_model_calls", "review_cache_hits",
                 "review_ms", "tool_executor_estimate_ms"):
        values = [row[name] for row in turns if name in row]
        if values:
            result.append(f"{name}: p50={percentile(values, 0.50)} "
                          f"p95={percentile(values, 0.95)} measured_turns={len(values)}")
    if any(name in row for row in turns for name in REVIEW_COUNTS):
        result.append("interpretation_checks includes local validation and receipt replays; "
                      "review_model_calls counts completed provider reviews; "
                      "review_cache_hits counts successful same-turn receipt replays.")
    review_steps = [value for row in turns for value in row.get("review_steps_ms", [])]
    if review_steps:
        result.append(f"review_step_ms: p50={percentile(review_steps, 0.50)} "
                      f"p95={percentile(review_steps, 0.95)} measured_checks={len(review_steps)}")
        result.append("review_step_ms measures each check, including local preparation and cache hits.")
    prompt = sum(row["prompt"] for row in turns)
    cached = sum(row["cached"] for row in turns)
    completion = sum(row["completion"] for row in turns)
    result.append(f"Input tokens: {prompt}; provider-reported cache reads: {cached}; "
                  f"other input: {prompt - cached}; output tokens: {completion}")
    result.append("Cache writes and actual billing are not measured by these logs.")
    return "\n".join(result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", nargs="?", help="Server log file; default is stdin")
    args = parser.parse_args()
    if args.log:
        with open(args.log, encoding="utf-8") as stream:
            print(summarize(stream))
    else:
        print(summarize(sys.stdin))


if __name__ == "__main__":
    main()
