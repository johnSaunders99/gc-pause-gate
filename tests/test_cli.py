import gzip
import json
import re
import subprocess
import sys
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
                        str(ROOT / "src/GcPauseGate.java"), str(ROOT / "examples/ForcePause.java"),
                        str(ROOT / "examples/ForcePauses.java")],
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

    def test_baseline_slowest_keeps_cross_file_ties_and_does_not_enable_current_ranking(self):
        with tempfile.TemporaryDirectory() as tmp:
            first, second = [Path(tmp) / name for name in ("first.gc", "second.gc")]
            first.write_text("[info][gc] GC(1) Pause Remark 5.0ms\nignored\n[info][gc] GC(2) Pause Remark 5.00ms\n",
                             encoding="utf-8")
            second.write_text("[info][gc] GC(3) Pause Remark 5.000ms\n", encoding="utf-8")
            args = ("examples/sample.gc", "--baseline", str(first), "--baseline-append", str(second))
            run = self.run_gate(*args, "--baseline-slowest", "10", "--p95-ms", "10", "--json")
            self.assertEqual(run.returncode, 1, run.stderr)
            report = json.loads(run.stdout)
            self.assertNotIn("slowest", report)
            self.assertEqual([(p["gc_id"], p["line"], p["file"]) for p in report["baseline"]["slowest"]],
                             [("1", 1, str(first)), ("2", 3, str(first)), ("3", 1, str(second))])
            text = self.run_gate(*args, "--baseline-slowest", "1")
            self.assertEqual(text.returncode, 0, text.stderr)
            self.assertIn(f"baseline slowest | GC(1) | line 1 | 5.0 ms | file {first}", text.stdout)
            self.assertNotIn("slowest", json.loads(self.run_gate(*args, "--json").stdout)["baseline"])

    def test_baseline_slowest_requires_baseline_and_positive_count(self):
        r = self.run_gate("examples/sample.gc", "--baseline-slowest", "1")
        self.assertEqual(r.returncode, 2)
        self.assertIn("requires --baseline", r.stderr)
        for value in ("0", "-1", "1.5", "2147483648"):
            with self.subTest(value=value):
                self.assertEqual(self.run_gate("examples/sample.gc", "--baseline", "examples/sample.gc",
                                               "--baseline-slowest", value).returncode, 2)
        r = self.run_gate("examples/sample.gc", "--baseline", "examples/sample.gc",
                          "--baseline-slowest", "1", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["baseline"]["slowest"][0]["file"], "examples/sample.gc")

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

    def test_baseline_minimum_counts_only_retained_pauses_and_keeps_budget(self):
        file = "examples/sample.gc"
        with tempfile.TemporaryDirectory() as tmp:
            repeat = Path(tmp) / "repeat.gc"
            repeat.write_bytes((ROOT / file).read_bytes().splitlines()[2] + b"\n")
            args = ("examples/baseline.gc", "--baseline", file, "--baseline-append", str(repeat),
                    "--baseline-dedupe-exact-overlap", "--min-pauses", "20", "--json")
            failed = self.run_gate(*args, "--baseline-min-pauses", "4")
            self.assertEqual(failed.returncode, 2)
            self.assertEqual(failed.stdout, "")
            self.assertIn("baseline pauses: observed 3, required 4", failed.stderr)
            for budget, expected in (("19", 0), ("18", 1)):
                with self.subTest(budget=budget):
                    boundary = self.run_gate(*args, "--baseline-min-pauses", "3", "--p95-ms", budget)
                    self.assertEqual(boundary.returncode, expected, boundary.stderr)
                    baseline = json.loads(boundary.stdout)["baseline"]
                    self.assertEqual((baseline["pauses"], baseline["min_pauses"], baseline["skipped_duplicate_pauses"]),
                                     (3, 3, 1))
            self.assertNotIn("min_pauses", json.loads(self.run_gate(*args).stdout)["baseline"])

    def test_baseline_minimum_requires_baseline_and_positive_integer(self):
        bad = self.run_gate("examples/sample.gc", "--baseline-min-pauses", "3")
        self.assertEqual(bad.returncode, 2)
        self.assertIn("requires --baseline", bad.stderr)
        for value in ("0", "-1", "1.5", "2147483648", "--json"):
            with self.subTest(value=value):
                self.assertEqual(self.run_gate("examples/sample.gc", "--baseline", "examples/sample.gc",
                                               "--baseline-min-pauses", value).returncode, 2)

    def test_baseline_regression_gate_is_independent_of_absolute_budget(self):
        args = ("examples/baseline.gc", "--baseline", "examples/sample.gc", "--json")
        for limit, budget, code, bounds in (
                ("1.6", "19", 0, ("within_limit", "within_budget")),
                ("1.59", "19", 1, ("regressed", "within_budget")),
                ("1.6", "18", 1, ("within_limit", "over_budget")),
                ("1.59", "18", 1, ("regressed", "over_budget"))):
            with self.subTest(limit=limit, budget=budget):
                r = self.run_gate(*args, "--max-p95-increase-ms", limit, "--p95-ms", budget)
                self.assertEqual(r.returncode, code, r.stderr)
                report = json.loads(r.stdout)
                self.assertEqual((report["baseline"]["regression_status"], report["status"]), bounds)
                self.assertEqual(report["baseline"]["delta_p95_ms"], 1.6)
                self.assertEqual(report["baseline"]["max_p95_increase_ms"], float(limit))
        improved = self.run_gate("examples/sample.gc", "--baseline", "examples/baseline.gc",
                                 "--max-p95-increase-ms", "0", "--json")
        self.assertEqual(improved.returncode, 0, improved.stderr)
        self.assertEqual(json.loads(improved.stdout)["baseline"]["delta_p95_ms"], -1.6)
        r = self.run_gate("examples/baseline.gc", "--baseline", "examples/sample.gc",
                          "--max-p95-increase-ms", "1.5")
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("p95 increase regressed (limit 1.5 ms)", r.stdout)

    def test_baseline_regression_limit_rejects_missing_baseline_and_invalid_values(self):
        r = self.run_gate("examples/sample.gc", "--max-p95-increase-ms", "0")
        self.assertEqual(r.returncode, 2)
        self.assertIn("requires --baseline", r.stderr)
        for value in ("-1", "1e2", "NaN", "--json"):
            with self.subTest(value=value):
                r = self.run_gate("examples/sample.gc", "--baseline", "examples/sample.gc",
                                  "--max-p95-increase-ms", value)
                self.assertEqual(r.returncode, 2)
                self.assertEqual(r.stdout, "")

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

    def test_append_combines_fragments_and_keeps_source_location(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = Path(tmp) / "first.gc", Path(tmp) / "second.gc"
            a.write_text("[info][gc] GC(0) Pause Remark 1.0ms\n", encoding="utf-8")
            b.write_text("ignored\n[info][gc] GC(1) Pause Remark 4.0ms\n", encoding="utf-8")
            result = self.run_gate(str(a), "--append", str(b), "--slowest", "1", "--min-pauses", "2", "--p95-ms", "4", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual((report["pauses"], report["p95_ms"], report["input_files"]), (2, 4, 2))
            self.assertEqual(report["slowest"], [dict(gc_id="1", line=2, duration_ms=4, file=str(b))])

    def test_append_refuses_overlap_and_same_file_aliases(self):
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "copy.gc"
            copy.write_bytes((ROOT / "examples/sample.gc").read_bytes())
            for extra in (str(copy), str(ROOT / "examples/../examples/sample.gc")):
                with self.subTest(extra=extra):
                    result = self.run_gate("examples/sample.gc", "--append", extra, "--json")
                    self.assertEqual(result.returncode, 2)
                    self.assertEqual(result.stdout, "")

    def test_append_empty_fragments_and_broken_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty = Path(tmp) / "empty.gc"
            empty.write_text("[info][gc,start] GC(0) Pause Young\n", encoding="utf-8")
            self.assertEqual(self.run_gate(str(empty), "--append", "examples/sample.gc").returncode, 0)
            other = Path(tmp) / "other.gc"
            other.write_text("[info][gc] Using G1\n", encoding="utf-8")
            self.assertEqual(self.run_gate(str(empty), "--append", str(other)).returncode, 2)
            other.write_text("[info][gc] GC(4) Pause Remark truncated\n", encoding="utf-8")
            result = self.run_gate("examples/sample.gc", "--append", str(other))
            self.assertEqual(result.returncode, 2)
            self.assertIn(str(other), result.stderr)
            self.assertEqual(self.run_gate("-", "--append", str(empty), data="").returncode, 2)

    def test_pid_guard_accepts_independent_pids_but_rejects_mixed_fragments(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b, old, other = [Path(tmp) / name for name in ("a.gc", "b.gz", "old.gc", "other.gc")]
            a.write_text("[44][info][gc] GC(0) Pause Remark 5.00ms\n", encoding="utf-8")
            b.write_bytes(gzip.compress(b"[44][gc] GC(1) Pause Remark 2.00ms\n"))
            old.write_text("[55][info][gc] GC(0) Pause Remark 7.00ms\n", encoding="utf-8")
            other.write_text("[66][info][gc] GC(1) Pause Remark 1.00ms\n", encoding="utf-8")
            args = (str(a), "--append", str(b), "--baseline", str(old), "--require-consistent-pid", "--json")
            result = self.run_gate(*args)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual((report["pid"], report["baseline"]["pid"], report["pauses"]), ("44", "55", 2))
            for flag, expected in (("--append", "44"), ("--baseline-append", "55")):
                with self.subTest(flag=flag):
                    blocked = self.run_gate(*args, flag, str(other))
                    self.assertEqual(blocked.returncode, 2)
                    self.assertEqual(blocked.stdout, "")
                    self.assertIn(f"{other}: line 1: mixed JVM PIDs: expected {expected}, found 66", blocked.stderr)

    def test_jvm_origin_rejects_same_pid_from_different_hosts(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            a, b, baseline = (folder / name for name in ("a.gc", "b.gc", "baseline.gc"))
            a.write_text("[worker-a.example][44][info][gc] GC(0) Pause Full 3ms\n", encoding="utf-8")
            b.write_text("[worker-a.example][44][gc] GC(1) Pause Full 4ms\n", encoding="utf-8")
            baseline.write_text("[worker-b][99][info][gc] GC(0) Pause Full 2ms\n", encoding="utf-8")
            flags = (str(a), "--append", str(b), "--baseline", str(baseline), "--require-consistent-jvm", "--json")
            result = self.run_gate(*flags)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual((report["hostname"], report["pid"], report["pauses"]), ("worker-a.example", "44", 2))
            self.assertEqual((report["baseline"]["hostname"], report["baseline"]["pid"]), ("worker-b", "99"))
            for prefix, error in (
                ("[worker-b][44]", "mixed JVM origins: expected worker-a.example:44, found worker-b:44"),
                ("[worker-a.example][45]", "mixed JVM origins: expected worker-a.example:44, found worker-a.example:45"),
                ("[44]", "expected hostname and PID decorations"),
            ):
                with self.subTest(prefix=prefix):
                    b.write_text(f"{prefix}[info][gc] GC(1) Pause Full 4ms\n", encoding="utf-8")
                    result = self.run_gate(*flags)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn(f"{b}: line 1: {error}", result.stderr)
                    self.assertEqual(result.stdout, "")

    def test_jvm_origin_accepts_uptime_in_hotspot_order_without_treating_it_as_identity(self):
        lines = ("[0.013s][worker-a][44][info][gc] GC(0) Pause Full 3ms\n"
                 "[12.345s][worker-a][44][gc] GC(1) Pause Full 4ms\n")
        flags = ("-", "--require-consistent-jvm", "--json")
        passed = self.run_gate(*flags, data=lines)
        self.assertEqual(passed.returncode, 0, passed.stderr)
        report = json.loads(passed.stdout)
        self.assertEqual((report["hostname"], report["pid"], report["pauses"]), ("worker-a", "44", 2))
        millis = lines.replace("0.013s", "13ms").replace("12.345s", "12345ms")
        passed = self.run_gate(*flags, data=millis)
        self.assertEqual(passed.returncode, 0, passed.stderr)
        self.assertEqual(json.loads(passed.stdout)["pauses"], 2)
        for prefix, error in (
            ("[12345ms][worker-b][44]", "mixed JVM origins"),
            ("[worker-a][44][12.345s]", "expected hostname and PID decorations"),
            ("[12.345ms][worker-a][44]", "expected hostname and PID decorations"),
            ("[12.345s][worker-b][44]", "mixed JVM origins"),
        ):
            with self.subTest(prefix=prefix):
                changed = lines.replace("[12.345s][worker-a][44]", prefix)
                result = self.run_gate(*flags, data=changed)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(f"-: line 2: {error}", result.stderr)
                self.assertEqual(result.stdout, "")

    def test_pid_guard_requires_known_decoration_shape_and_preserves_default(self):
        for decoration in ("[info][gc]", "[0.1s][44][info][gc]", "[44][12][info][gc]"):
            with self.subTest(decoration=decoration):
                data = f"{decoration} GC(1) Pause Remark 5ms\n"
                ordinary = self.run_gate("-", "--json", data=data)
                self.assertEqual(ordinary.returncode, 0, ordinary.stderr)
                self.assertNotIn("pid", json.loads(ordinary.stdout))
                guarded = self.run_gate("-", "--require-consistent-pid", "--json", data=data)
                self.assertEqual(guarded.returncode, 2)
                self.assertIn("-: line 1: expected a PID decoration", guarded.stderr)
                self.assertEqual(guarded.stdout, "")

    def test_gzip_log_matches_plain_and_retains_compressed_file_provenance(self):
        with tempfile.TemporaryDirectory() as tmp:
            compressed = Path(tmp) / "sample.GZ"
            original = (ROOT / "examples/sample.gc").read_bytes()
            compressed.write_bytes(gzip.compress(original, mtime=0))
            args = ("--p95-ms", "10", "--slowest", "1", "--json")
            plain = self.run_gate("examples/sample.gc", *args)
            zipped = self.run_gate(str(compressed), *args)
            self.assertEqual((plain.returncode, zipped.returncode), (1, 1))
            self.assertEqual(json.loads(zipped.stdout), json.loads(plain.stdout))
            mixed = self.run_gate("examples/sample.gc", "--append", str(compressed),
                                  "--dedupe-exact-overlap", "--show-file-counts", "--json")
            self.assertEqual(mixed.returncode, 0, mixed.stderr)
            result = json.loads(mixed.stdout)
            self.assertEqual(result["pauses"], 3)
            self.assertEqual(result["file_counts"][-1], {
                "file": str(compressed), "pauses": 0, "skipped_duplicate_pauses": 3,
            })
            self.assertEqual(set(Path(tmp).iterdir()), {compressed})

    def test_gzip_log_rejects_partial_or_invalid_input_with_no_report(self):
        original = (ROOT / "examples/sample.gc").read_bytes()
        data = gzip.compress(original, mtime=0)
        bad_crc = data[:-8] + bytes([data[-8] ^ 1]) + data[-7:]
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "bad.gz"
            for damaged in (data[:-1], bad_crc, original, gzip.compress(b"\xff")):
                with self.subTest(size=len(damaged)):
                    file.write_bytes(damaged)
                    result = self.run_gate("examples/sample.gc", "--baseline", str(file), "--json")
                    self.assertEqual(result.returncode, 2)
                    self.assertEqual(result.stdout, "")
                    self.assertIn("cannot read gzip log", result.stderr)
                    self.assertIn(str(file), result.stderr)

    def test_real_rotated_jvm_logs_match_retained_summaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["java", "-Xmx64m", "-XX:+UseG1GC",
                            "-Xlog:gc*:file=rot.gc::filecount=32,filesize=1K", "-cp", self.build.name,
                            "ForcePauses"], cwd=tmp, check=True)
            files = sorted(Path(tmp).glob("rot.gc*"))
            self.assertGreater(len(files), 1)
            lines = [line for file in files for line in file.read_text(encoding="utf-8").splitlines()
                     if re.search(r"\[gc\s*\]\s+GC\(\d+\) Pause .*\s[0-9.]+ms$", line)]
            args = [str(files[0])]
            for file in files[1:]:
                args.extend(("--append", str(file)))
            result = self.run_gate(*args, "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["pauses"], len(lines))
            self.assertEqual(len(lines), 12)
            baseline = ["examples/sample.gc", "--baseline", str(files[0])]
            for file in files[1:]:
                baseline.extend(("--baseline-append", str(file)))
            ranked = self.run_gate(*baseline, "--baseline-slowest", "3", "--json")
            self.assertEqual(ranked.returncode, 0, ranked.stderr)
            slowest = json.loads(ranked.stdout)["baseline"]["slowest"]
            self.assertEqual([p["duration_ms"] for p in slowest],
                             sorted((float(line.rsplit(" ", 1)[1][:-2]) for line in lines), reverse=True)[:3])
            for p in slowest:
                self.assertIn(Path(p["file"]), files)
                source = Path(p["file"]).read_text(encoding="utf-8").splitlines()[p["line"] - 1]
                self.assertIn(f'GC({p["gc_id"]}) Pause', source)
                self.assertEqual(float(source.rsplit(" ", 1)[1][:-2]), p["duration_ms"])

    def test_exact_overlap_preserves_peak_per_file_multiplicity_and_provenance(self):
        with tempfile.TemporaryDirectory() as tmp:
            x, y, z = [Path(tmp) / (letter + ".gc") for letter in "xyz"]
            repeated = "[0.002s][info][gc] GC(0) Pause Remark 7.0ms\n"
            x.write_text(repeated * 2, encoding="utf-8")
            y.write_text(repeated * 3 + repeated.replace("0.002s", "0.003s"), encoding="utf-8")
            z.write_text(repeated, encoding="utf-8")
            args = [str(x), "--append", str(y), "--append", str(z), "--dedupe-exact-overlap"]
            result = self.run_gate(*args, "--slowest", "4", "--min-pauses", "4", "--p95-ms", "7", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual((report["pauses"], report["skipped_duplicate_pauses"], report["p95_ms"]), (4, 3, 7))
            self.assertEqual([(p["file"], p["line"]) for p in report["slowest"]],
                             [(str(x), 1), (str(x), 2), (str(y), 3), (str(y), 4)])
            self.assertEqual(self.run_gate(*args, "--min-pauses", "5").returncode, 2)

    def test_file_counts_include_empty_fragments_and_sum_retained_and_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, empty, b = [Path(tmp) / name for name in ("a.gc", "empty.gc", "b.gc")]
            first = "[info][gc] GC(1) Pause Remark 5.0ms\n"
            second = "[info][gc] GC(2) Pause Remark 7.0ms\n"
            a.write_text(first, encoding="utf-8")
            empty.write_text("[info][gc,start] GC(2) Pause Remark\n", encoding="utf-8")
            b.write_text(first + second, encoding="utf-8")
            args = (str(a), "--append", str(empty), "--append", str(b), "--dedupe-exact-overlap",
                    "--baseline", str(b), "--baseline-append", str(a), "--baseline-dedupe-exact-overlap")
            r = self.run_gate(*args, "--show-file-counts", "--json")
            self.assertEqual(r.returncode, 0, r.stderr)
            report = json.loads(r.stdout)
            for sample, expected in (
                (report, [(str(a), 1, 0), (str(empty), 0, 0), (str(b), 1, 1)]),
                (report["baseline"], [(str(b), 2, 0), (str(a), 0, 1)]),
            ):
                entries = sample["file_counts"]
                self.assertEqual([(x["file"], x["pauses"], x["skipped_duplicate_pauses"]) for x in entries], expected)
                for key in ("pauses", "skipped_duplicate_pauses"):
                    self.assertEqual(sum(x[key] for x in entries), sample[key])
            plain = json.loads(self.run_gate(*args, "--json").stdout)
            self.assertNotIn("file_counts", plain)
            self.assertNotIn("file_counts", plain["baseline"])
            text = self.run_gate(*args, "--show-file-counts")
            self.assertIn("0 kept | 1 duplicate pauses skipped", text.stdout)

    def test_file_counts_can_show_single_stdin_source(self):
        r = self.run_gate("-", "--show-file-counts", "--json", data="[info][gc] GC(1) Pause Remark 5.0ms\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["file_counts"],
                         [{"file": "-", "pauses": 1, "skipped_duplicate_pauses": 0}])

    def test_exact_overlap_requires_multiple_distinct_files(self):
        file = "examples/sample.gc"
        for args in ((file,), (file, "--append", file)):
            with self.subTest(args=args):
                result = self.run_gate(*args, "--dedupe-exact-overlap", "--json")
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")

    def test_baseline_append_matches_joined_logs_and_keeps_current_independent(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b, joined = [Path(tmp) / (name + ".gc") for name in ("a", "b", "joined")]
            a.write_text("[0.002s][info][gc] GC(0) Pause Remark 2.0ms\n", encoding="utf-8")
            b.write_text("[0.003s][info][gc] GC(1) Pause Remark 5.0ms\n", encoding="utf-8")
            joined.write_bytes(a.read_bytes() + b.read_bytes())
            args = [str(joined), "--min-pauses", "2", "--p95-ms", "5", "--json"]
            single = self.run_gate(*args, "--baseline", str(joined))
            multi = self.run_gate(*args, "--baseline", str(a), "--baseline-append", str(b))
            self.assertEqual((single.returncode, multi.returncode), (0, 0), multi.stderr)
            one, many = json.loads(single.stdout), json.loads(multi.stdout)
            self.assertEqual(many["baseline"].pop("input_files"), 2)
            self.assertEqual(many, one)
            self.assertEqual(many["baseline"]["delta_p95_ms"], 0)

    def test_baseline_append_rejects_missing_baseline_or_duplicate_baseline_content(self):
        file = "examples/sample.gc"
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "copy.gc"
            copy.write_bytes((ROOT / file).read_bytes())
            cases = [("--baseline-append", file), ("--baseline", file, "--baseline-append", "-"),
                     ("--baseline", file, "--baseline-append", "missing.gc"),
                     ("--baseline", file, "--baseline-append", file),
                     ("--baseline", file, "--baseline-append", str(copy))]
            for args in cases:
                # Current-run deduplication does not waive baseline checks.
                with self.subTest(args=args):
                    result = self.run_gate(file, "--append", str(copy), "--dedupe-exact-overlap", *args, "--json")
                    self.assertEqual(result.returncode, 2)
                    self.assertEqual(result.stdout, "")
            self.assertIn("duplicate pause summary", result.stderr)

    def test_exact_overlap_distinguishes_equal_gc_ids_by_uptime(self):
        with tempfile.TemporaryDirectory() as tmp:
            first, second = Path(tmp) / "first.gc", Path(tmp) / "second.gc.gz"
            line = b"[120ms][worker-a][44][info][gc] GC(7) Pause Remark 3.0ms\n"
            first.write_bytes(line)
            second.write_bytes(gzip.compress(line + line.replace(b"120ms", b"140ms")))
            run = self.run_gate(first, "--append", second, "--dedupe-exact-overlap",
                                "--require-consistent-jvm", "--slowest", "2", "--json")
            self.assertEqual(run.returncode, 0, run.stderr)
            data = json.loads(run.stdout)
            self.assertEqual((data["pauses"], data["skipped_duplicate_pauses"]), (2, 1))
            self.assertEqual([(p["gc_id"], p["uptime"], p["file"], p["line"]) for p in data["slowest"]],
                             [("7", "120ms", str(first), 1), ("7", "140ms", str(second), 2)])

    def test_slowest_text_uptime(self):
        for prefix, suffix in (("[120ms][worker-a][44]", " | uptime 120ms"), ("", "")):
            run = self.run_gate("-", "--slowest", "1", data=f"{prefix}[info][gc] GC(7) Pause Remark 3.0ms\n")
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn("slowest | GC(7) | line 1 | 3.0 ms" + suffix, run.stdout.splitlines())

        with tempfile.TemporaryDirectory() as tmp:
            baseline = Path(tmp) / "baseline.gc"
            baseline.write_text("[120ms][worker-a][44][info][gc] GC(7) Pause Remark 3.0ms\n", encoding="utf-8")
            run = self.run_gate(str(baseline), "--baseline", str(baseline), "--baseline-slowest", "1")
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn(f"baseline slowest | GC(7) | line 1 | 3.0 ms | file {baseline} | uptime 120ms",
                          run.stdout.splitlines())

    def test_slowest_text_and_json_agree_on_baseline_location(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "baseline.gc"
            file.write_text("[100ms][host-a][44][info][gc] GC(1) Pause Remark 1.0ms\n"
                            "[120ms][host-a][44][info][gc] GC(2) Pause Remark 3.0ms\n", encoding="utf-8")
            args = (str(file), "--baseline", str(file), "--baseline-slowest", "1")
            raw = self.run_gate(*args, "--json")
            text = self.run_gate(*args)
            self.assertEqual((raw.returncode, text.returncode), (0, 0))
            pause, = json.loads(raw.stdout)["baseline"]["slowest"]
            self.assertEqual((pause["gc_id"], pause["line"], pause["file"], pause["uptime"]),
                             ("2", 2, str(file), "120ms"))
            self.assertIn(f"baseline slowest | GC({pause['gc_id']}) | line {pause['line']} | 3.0 ms | file {pause['file']} | uptime {pause['uptime']}",
                          text.stdout.splitlines())

    def test_slowest_preserves_uptime_units_without_mistaking_a_hostname_for_a_clock(self):
        for prefix, expected in (("[1.020s][worker-a]", "1.020s"), ("[120ms]", None)):
            with self.subTest(prefix=prefix):
                run = self.run_gate("-", "--require-consistent-jvm", "--slowest", "1", "--json",
                                    data=f"{prefix}[44][gc] GC(1) Pause Full 4ms\n")
                self.assertEqual(run.returncode, 0, run.stderr)
                pause, = json.loads(run.stdout)["slowest"]
                if expected is None:
                    self.assertNotIn("uptime", pause)
                else:
                    self.assertEqual(pause["uptime"], expected)

    def test_gzip_uptime_overlap_text_reports_real_baseline_source(self):
        result = subprocess.run(
            [sys.executable, "examples/rotated_demo.py", "--copy-baseline-overlap", "--gzip-baseline",
             "--require-consistent-jvm", "--with-uptimemillis", "--baseline-slowest", "1", "--text"],
            cwd=ROOT, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        line, = [row for row in result.stdout.splitlines() if row.startswith("baseline slowest |")]
        self.assertRegex(line, r" \| line [1-9]\d* \| .* \| file .*\.gz \| uptime \d+ms$")

    def test_gzip_uptime_overlap_preserves_p95_in_real_rotated_demo(self):
        result = subprocess.run(
            [sys.executable, "examples/rotated_demo.py", "--copy-baseline-overlap", "--gzip-baseline",
             "--require-consistent-jvm", "--with-uptimemillis", "--baseline-slowest", "1",
             "--max-p95-increase-ms", "0"],
            cwd=ROOT, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout.splitlines()[-1])
        baseline = report["baseline"]
        self.assertRegex(report["slowest"][0]["uptime"], r"^\d+ms$")
        self.assertEqual(report["slowest"][0]["uptime"], baseline["slowest"][0]["uptime"])
        self.assertEqual(baseline["skipped_duplicate_pauses"], 1)
        self.assertEqual(report["pauses"], baseline["pauses"])
        self.assertEqual(report["p95_ms"], baseline["p95_ms"])
        self.assertEqual(baseline["delta_p95_ms"], 0)

    def test_baseline_dedupe_keeps_skip_counts_and_current_budget_separate(self):
        with tempfile.TemporaryDirectory() as tmp:
            original = str(ROOT / "examples/sample.gc")
            first_pause = Path(original).read_bytes().splitlines()[2]
            copy = Path(tmp) / "copy.gc"
            copy.write_bytes(first_pause + b"\n")
            flags = ("--baseline", original, "--baseline-append", str(copy), "--baseline-dedupe-exact-overlap")
            run = self.run_gate("examples/baseline.gc", *flags, "--p95-ms", "18", "--min-pauses", "20", "--json")
            self.assertEqual(run.returncode, 1, run.stderr)
            result = json.loads(run.stdout)
            self.assertEqual(result["pauses"], 20)
            self.assertEqual(result["status"], "over_budget")
            self.assertNotIn("skipped_duplicate_pauses", result)
            self.assertEqual(result["baseline"], dict(pauses=3, p95_ms=17.4, delta_p95_ms=1.6,
                                                     input_files=2, skipped_duplicate_pauses=1))
            text = self.run_gate("examples/baseline.gc", *flags)
            self.assertIn("1 baseline duplicate pauses skipped", text.stdout)
            current_overlap = self.run_gate(original, "--append", str(copy), *flags)
            self.assertEqual(current_overlap.returncode, 2)
            self.assertIn("duplicate pause summary", current_overlap.stderr)

    def test_baseline_dedupe_requires_multiple_files_and_blocks_same_file(self):
        file = "examples/sample.gc"
        for flags, expected in (
            ((), "requires --baseline and --baseline-append"),
            (("--baseline", file), "requires --baseline and --baseline-append"),
            (("--baseline", file, "--baseline-append", file), "same log file"),
        ):
            with self.subTest(flags=flags):
                run = self.run_gate(file, "--baseline-dedupe-exact-overlap", *flags, "--json")
                self.assertEqual(run.returncode, 2)
                self.assertIn(expected, run.stderr)
                self.assertEqual(run.stdout, "")

    def test_exact_overlap_reports_zero_when_nothing_matches(self):
        result = self.run_gate("examples/sample.gc", "--append", "examples/baseline.gc",
                               "--dedupe-exact-overlap", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual((report["pauses"], report["skipped_duplicate_pauses"]), (23, 0))


if __name__ == "__main__":
    unittest.main()
