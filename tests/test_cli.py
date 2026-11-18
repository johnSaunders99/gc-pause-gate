import json
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class GateCLI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.build = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.build.cleanup)
        subprocess.run(["javac", "--release", "11", "-d", cls.build.name,
                        str(ROOT / "src/GcPauseGate.java"), str(ROOT / "examples/ForcePause.java")],
                       check=True)

    def run_gate(self, *args, data=None):
        return subprocess.run(["java", "-cp", self.build.name, "GcPauseGate", *args],
                              cwd=ROOT, input=data, capture_output=True, text=True)

    def test_completed_pauses_only_and_equal_budget(self):
        r = self.run_gate("examples/sample.gc", "--p95-ms", "17.4", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), dict(pauses=3, p50_ms=3.2, p95_ms=17.4,
                         max_ms=17.4, budget_p95_ms=17.4, status="within_budget"))

    def test_gate_fails_with_report(self):
        r = self.run_gate("examples/sample.gc", "--p95-ms", "10", "--json")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(json.loads(r.stdout)["status"], "over_budget")

    def test_nearest_rank_not_max(self):
        lines = [f"[5s][info][gc] GC({n}) Pause Remark 4M->4M(64M) {n}.0ms"
                 for n in range(20, 0, -1)]
        r = self.run_gate("-", "--json", data="\n".join(lines))
        self.assertEqual((json.loads(r.stdout)["p95_ms"], json.loads(r.stdout)["max_ms"]), (19, 20))

    def test_missing_data_is_not_a_pass(self):
        for s in ("[info][gc] Using G1", "[info][gc] GC(0) Pause Remark truncated"):
            with self.subTest(s=s):
                self.assertEqual(self.run_gate("-", data=s).returncode, 2)

    def test_real_hotspot_g1_process(self):
        with tempfile.TemporaryDirectory() as run:
            subprocess.run(["java", "-Xmx64m", "-XX:+UseG1GC", "-Xlog:gc*:file=probe.gc",
                            "-cp", self.build.name, "ForcePause"], cwd=run, check=True)
            result = self.run_gate(str(Path(run) / "probe.gc"), "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertGreaterEqual(json.loads(result.stdout)["pauses"], 1)

    def test_baseline_reports_independent_sample_counts_and_signed_delta(self):
        r = self.run_gate("examples/sample.gc", "--baseline", "examples/baseline.gc", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        report = json.loads(r.stdout)
        self.assertEqual(report["pauses"], 3)
        self.assertEqual(report["baseline"], dict(pauses=20, p95_ms=19, delta_p95_ms=-1.6))
        r = self.run_gate("examples/baseline.gc", "--baseline", "examples/sample.gc",
                          "--p95-ms", "18", "--json")
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertEqual(json.loads(r.stdout)["baseline"]["delta_p95_ms"], 1.6)

    def test_baseline_does_not_change_budget_gate(self):
        r = self.run_gate("examples/sample.gc", "--baseline", "examples/sample.gc",
                          "--p95-ms", "17.4")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("delta p95 0.000 ms", r.stdout)

    def test_unusable_baseline_is_an_error_not_a_pass(self):
        for baseline in ("examples/absent.gc", "-", "--json"):
            with self.subTest(baseline=baseline):
                r = self.run_gate("examples/sample.gc", "--baseline", baseline, "--json")
                self.assertEqual(r.returncode, 2)
                self.assertEqual(r.stdout, "")
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.gc"
            bad.write_text("[info][gc] GC(0) Pause Remark truncated", encoding="utf-8")
            self.assertEqual(self.run_gate("examples/sample.gc", "--baseline", str(bad)).returncode, 2)

    def test_real_hotspot_baseline_comparison(self):
        with tempfile.TemporaryDirectory() as run:
            for name in ("before.gc", "after.gc"):
                subprocess.run(["java", "-Xmx64m", "-XX:+UseG1GC", f"-Xlog:gc*:file={name}",
                                "-cp", self.build.name, "ForcePause"], cwd=run, check=True)
            r = self.run_gate(str(Path(run) / "after.gc"), "--baseline", str(Path(run) / "before.gc"),
                              "--json")
            self.assertEqual(r.returncode, 0, r.stderr)
            report = json.loads(r.stdout)
            self.assertGreaterEqual(report["baseline"]["pauses"], 1)
            self.assertAlmostEqual(report["baseline"]["delta_p95_ms"],
                                   report["p95_ms"] - report["baseline"]["p95_ms"])

    def test_slowest_keeps_source_location_and_budget(self):
        r = self.run_gate("examples/sample.gc", "--slowest", "2", "--p95-ms", "10", "--json")
        self.assertEqual(r.returncode, 1, r.stderr)
        report = json.loads(r.stdout)
        self.assertEqual(report["slowest"], [dict(gc_id="3", line=6, duration_ms=17.4),
                                            dict(gc_id="0", line=3, duration_ms=3.2)])
        self.assertEqual(report["p95_ms"], 17.4)

    def test_slowest_ties_keep_line_order_and_clamp_to_sample_count(self):
        log = "\n".join(["ignored", "[info][gc,start] GC(9) Pause Young",
                         "[info][gc] GC(9) Pause Remark 5.00ms",
                         "[info][gc] GC(2) Pause Remark 5.0ms"])
        r = self.run_gate("-", "--slowest", "10", "--json", data=log)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([(x["gc_id"], x["line"]) for x in json.loads(r.stdout)["slowest"]],
                         [("9", 3), ("2", 4)])
        text = self.run_gate("-", "--slowest", "1", data=log)
        self.assertIn("slowest | GC(9) | line 3 | 5.00 ms", text.stdout)

    def test_invalid_slowest_count(self):
        for value in ("0", "-1", "1.5", "2147483648"):
            with self.subTest(value=value):
                self.assertEqual(self.run_gate("examples/sample.gc", "--slowest", value).returncode, 2)

    def test_real_hotspot_slowest_line_matches_original_log(self):
        with tempfile.TemporaryDirectory() as run:
            subprocess.run(["java", "-Xmx64m", "-XX:+UseG1GC", "-Xlog:gc*:file=probe.gc",
                            "-cp", self.build.name, "ForcePause"], cwd=run, check=True)
            file = Path(run) / "probe.gc"
            result = self.run_gate(str(file), "--slowest", "1", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            top = json.loads(result.stdout)["slowest"][0]
            line = file.read_text(encoding="utf-8").splitlines()[top["line"] - 1]
            self.assertIn(f'GC({top["gc_id"]}) Pause', line)
            self.assertEqual(float(line.rsplit(" ", 1)[1].removesuffix("ms")), top["duration_ms"])

    def test_minimum_sample_gate_rejects_optimistic_small_run(self):
        r = self.run_gate("examples/sample.gc", "--p95-ms", "20", "--min-pauses", "20", "--json")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(r.stdout, "")
        self.assertIn("observed 3, required 20", r.stderr)

    def test_minimum_sample_equality_and_budget_still_apply(self):
        for budget, expected in (("19", 0), ("18", 1)):
            with self.subTest(budget=budget):
                r = self.run_gate("examples/baseline.gc", "--min-pauses", "20", "--p95-ms", budget, "--json")
                self.assertEqual(r.returncode, expected, r.stderr)
                self.assertEqual(json.loads(r.stdout)["p95_ms"], 19)

    def test_minimum_only_applies_to_current_run(self):
        r = self.run_gate("examples/baseline.gc", "--baseline", "examples/sample.gc", "--min-pauses", "20", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["baseline"]["pauses"], 3)

    def test_invalid_minimum(self):
        for value in ("0", "-1", "1.5", "2147483648", "--json"):
            with self.subTest(value=value):
                self.assertEqual(self.run_gate("examples/sample.gc", "--min-pauses", value).returncode, 2)

    def test_real_jvm_single_pause_is_insufficient_when_two_required(self):
        with tempfile.TemporaryDirectory() as run:
            subprocess.run(["java", "-Xmx64m", "-XX:+UseG1GC", "-Xlog:gc*:file=probe.gc",
                            "-cp", self.build.name, "ForcePause"], cwd=run, check=True)
            result = self.run_gate(str(Path(run) / "probe.gc"), "--p95-ms", "1000", "--min-pauses", "2", "--json")
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("observed 1, required 2", result.stderr)


if __name__ == "__main__":
    unittest.main()
