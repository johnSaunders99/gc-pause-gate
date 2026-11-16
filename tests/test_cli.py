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


if __name__ == "__main__":
    unittest.main()
