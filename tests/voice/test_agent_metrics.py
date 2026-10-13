"""Timing reports accept deployed log formats without exposing request data."""

import importlib.util
import unittest
from pathlib import Path


spec = importlib.util.spec_from_file_location(
    "agent_metrics", Path(__file__).resolve().parents[2] / "tools/agent-metrics.py")
agent_metrics = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent_metrics)


LEGACY = (
    "backend | INFO Charm agent turn steps=3 tools=home_list_devices,home_control_device "
    "model_ms=7000 tool_ms=2300 total_ms=9400 prompt_tokens=2000 "
    "cached_prompt_tokens=1000 completion_tokens=300 model_steps_ms=2000,3000,2000\n"
)
CURRENT = (
    "voiceworker | INFO Charm agent turn steps=2 interpretation_checks=1 "
    "tools=home_control_device model_ms=5000 tool_ms=2200 total_ms=7300 "
    "prompt_tokens=1500 cached_prompt_tokens=500 completion_tokens=200 "
    "model_steps_ms=3000,2000\n"
)
REVIEW_TIMING = (
    "voiceworker | INFO Charm agent turn steps=2 interpretation_checks=2 "
    "tools=home_control_device model_ms=5100 tool_ms=2250 total_ms=7450 "
    "prompt_tokens=1600 cached_prompt_tokens=600 completion_tokens=250 "
    "model_steps_ms=3000,2100 review_ms=2000 review_steps_ms=800,1200\n"
)
REVIEW_COUNTERS = (
    "voiceworker | INFO Charm agent turn steps=2 interpretation_checks=4 "
    "tools=home_control_device model_ms=5100 tool_ms=2250 total_ms=7450 "
    "prompt_tokens=1600 cached_prompt_tokens=600 completion_tokens=250 "
    "model_steps_ms=3000,2100 review_ms=2000 review_steps_ms=1800,100,50,50 "
    "review_cache_hits=2 review_model_calls=1\n"
)


class AgentMetricsTests(unittest.TestCase):
    def test_legacy_log_keeps_turn_and_usage_metrics_without_inventing_review_times(self):
        report = agent_metrics.summarize([LEGACY])
        self.assertIn("Successful turns: 1", report)
        self.assertIn("model_ms: p50=7000 p95=7000", report)
        self.assertIn("tool_ms: p50=2300 p95=2300", report)
        self.assertIn("Input tokens: 2000; provider-reported cache reads: 1000; "
                      "other input: 1000; output tokens: 300", report)
        self.assertNotIn("interpretation_checks:", report)
        self.assertNotIn("review_ms:", report)
        self.assertNotIn("tool_executor_estimate_ms:", report)
        self.assertIn("tool_ms includes interpretation review when enabled", report)

    def test_current_deployed_format_counts_interpretation_checks(self):
        report = agent_metrics.summarize([CURRENT])
        self.assertIn("Successful turns: 1", report)
        self.assertIn("interpretation_checks: p50=1 p95=1 measured_turns=1", report)
        self.assertIn("steps: p50=2 p95=2", report)
        self.assertNotIn("review_ms:", report)

    def test_review_instrumentation_separates_review_and_executor_estimate(self):
        report = agent_metrics.summarize([REVIEW_TIMING])
        self.assertIn("review_ms: p50=2000 p95=2000 measured_turns=1", report)
        self.assertIn("tool_executor_estimate_ms: p50=250 p95=250 measured_turns=1", report)
        self.assertIn("review_step_ms: p50=800 p95=1200 measured_checks=2", report)
        self.assertIn("review_step_ms measures each check, including local preparation and cache hits.",
                      report)

    def test_candidate_checks_provider_calls_and_receipt_replays_remain_distinct(self):
        report = agent_metrics.summarize([REVIEW_COUNTERS])
        self.assertIn("interpretation_checks: p50=4 p95=4 measured_turns=1", report)
        self.assertIn("review_model_calls: p50=1 p95=1 measured_turns=1", report)
        self.assertIn("review_cache_hits: p50=2 p95=2 measured_turns=1", report)
        self.assertIn("review_step_ms: p50=50 p95=1800 measured_checks=4", report)
        self.assertIn("review_model_calls counts completed provider reviews", report)
        self.assertIn("review_cache_hits counts successful same-turn receipt replays", report)
        self.assertNotIn("measured_reviews=", report)

    def test_zero_provider_calls_and_cache_hits_are_measured_values(self):
        log = REVIEW_COUNTERS.replace("review_model_calls=1", "review_model_calls=0").replace(
            "review_cache_hits=2", "review_cache_hits=0")
        report = agent_metrics.summarize([log])
        self.assertIn("review_model_calls: p50=0 p95=0 measured_turns=1", report)
        self.assertIn("review_cache_hits: p50=0 p95=0 measured_turns=1", report)

    def test_mixed_versions_do_not_treat_missing_review_counts_as_zero(self):
        report = agent_metrics.summarize([LEGACY, CURRENT, REVIEW_TIMING, REVIEW_COUNTERS])
        self.assertIn("Successful turns: 4", report)
        self.assertIn("review_model_calls: p50=1 p95=1 measured_turns=1", report)
        self.assertIn("review_cache_hits: p50=2 p95=2 measured_turns=1", report)

    def test_one_optional_review_count_does_not_infer_the_other(self):
        log = REVIEW_COUNTERS.replace(" review_model_calls=1", "")
        report = agent_metrics.summarize([log])
        self.assertIn("review_cache_hits: p50=2 p95=2 measured_turns=1", report)
        self.assertNotIn("review_model_calls:", report)

    def test_malformed_optional_review_counts_do_not_drop_valid_turn(self):
        log = REVIEW_COUNTERS.replace("review_cache_hits=2", "review_cache_hits=2invalid").replace(
            "review_model_calls=1", "review_model_calls=-1")
        report = agent_metrics.summarize([log])
        self.assertIn("Successful turns: 1", report)
        self.assertNotIn("review_cache_hits:", report)
        self.assertNotIn("review_model_calls:", report)

    def test_mixed_log_versions_use_only_available_timing_samples(self):
        report = agent_metrics.summarize([LEGACY, CURRENT, REVIEW_TIMING])
        self.assertIn("Successful turns: 3", report)
        self.assertIn("total_ms: p50=7450 p95=9400", report)
        self.assertIn("interpretation_checks: p50=1 p95=2 measured_turns=2", report)
        self.assertIn("review_ms: p50=2000 p95=2000 measured_turns=1", report)
        self.assertIn("Input tokens: 5100; provider-reported cache reads: 2100; "
                      "other input: 3000; output tokens: 750", report)

    def test_independently_rounded_timings_do_not_produce_negative_executor_estimate(self):
        log = REVIEW_TIMING.replace("review_ms=2000", "review_ms=2251")
        self.assertIn("tool_executor_estimate_ms: p50=0 p95=0 measured_turns=1",
                      agent_metrics.summarize([log]))

    def test_non_metric_lines_and_log_content_never_appear_in_output(self):
        private_text = "A private request or provider failure must not be repeated"
        report = agent_metrics.summarize([private_text, CURRENT.replace(
            "tools=home_control_device", "tools=private_device_name"),
            "Charm agent turn steps=2 tools=missing_metrics"])
        self.assertIn("Successful turns: 1", report)
        self.assertNotIn(private_text, report)
        self.assertNotIn("private_device_name", report)
        self.assertNotIn("missing_metrics", report)

    def test_malformed_optional_timings_do_not_drop_valid_turn(self):
        log = REVIEW_TIMING.replace("review_ms=2000", "review_ms=2000invalid").replace(
            "review_steps_ms=800,1200", "review_steps_ms=800,broken")
        report = agent_metrics.summarize([log])
        self.assertIn("Successful turns: 1", report)
        self.assertNotIn("review_ms:", report)
        self.assertNotIn("review_step_ms:", report)

    def test_missing_log_has_clear_result(self):
        self.assertEqual(agent_metrics.summarize(["unrelated server log"]),
                         "No successful Charm agent turn metrics found.")

    def test_nearest_rank_percentiles_work_for_small_and_larger_samples(self):
        self.assertEqual(agent_metrics.percentile([5], 0.95), 5)
        self.assertEqual(agent_metrics.percentile([20, 10], 0.50), 10)
        self.assertEqual(agent_metrics.percentile(list(range(100, 0, -1)), 0.95), 95)


if __name__ == "__main__":
    unittest.main()
