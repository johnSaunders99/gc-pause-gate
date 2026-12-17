"""Generate real G1 rotated logs and feed all retained fragments to the gate."""
import argparse
import gzip
import re
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser(description=__doc__)
mode = parser.add_mutually_exclusive_group()
mode.add_argument("--copy-overlap", action="store_true", help="include a copied real pause and deduplicate it")
mode.add_argument("--compare-baseline", action="store_true", help="compare a joined log against its original rotations")
mode.add_argument("--copy-baseline-overlap", action="store_true", help="compare against rotations with a copied baseline pause")
parser.add_argument("--baseline-min-pauses", type=int, metavar="N", help="minimum completed baseline pauses")
parser.add_argument("--baseline-slowest", type=int, metavar="N", help="report the N longest baseline pauses")
parser.add_argument("--max-p95-increase-ms", metavar="MS", help="maximum p95 increase over the baseline")
parser.add_argument("--show-file-counts", action="store_true", help="report retained and skipped samples by input file")
parser.add_argument("--gzip-baseline", action="store_true", help="compress the real baseline rotations before comparison")
origin = parser.add_mutually_exclusive_group()
origin.add_argument("--require-consistent-pid", action="store_true", help="log and check one PID per sample")
origin.add_argument("--require-consistent-jvm", action="store_true", help="log and check hostname and PID per sample")
clock = parser.add_mutually_exclusive_group()
clock.add_argument("--with-uptime", action="store_true", help="include uptime with the JVM origin decorators")
clock.add_argument("--with-uptimemillis", action="store_true", help="include millisecond uptime with the JVM origin decorators")
parser.add_argument("--text", action="store_true", help="show the gate text report instead of JSON")
options = parser.parse_args()
if (options.with_uptime or options.with_uptimemillis) and not options.require_consistent_jvm:
    parser.error("uptime options require --require-consistent-jvm")
if options.gzip_baseline and not (options.compare_baseline or options.copy_baseline_overlap):
    parser.error("--gzip-baseline requires a baseline demo mode")
if options.baseline_min_pauses is not None and not (options.compare_baseline or options.copy_baseline_overlap):
    parser.error("--baseline-min-pauses requires a baseline demo mode")
if options.baseline_slowest is not None and not (options.compare_baseline or options.copy_baseline_overlap):
    parser.error("--baseline-slowest requires a baseline demo mode")
if options.max_p95_increase_ms is not None and not (options.compare_baseline or options.copy_baseline_overlap):
    parser.error("--max-p95-increase-ms requires a baseline demo mode")
work = ROOT / "work"
work.mkdir(exist_ok=True)
with tempfile.TemporaryDirectory(dir=work) as tmp:
    subprocess.run(["javac", "--release", "11", "-d", tmp, str(ROOT / "examples/ForcePauses.java")], check=True)
    decorators = ("hostname,pid,level,tags" if options.require_consistent_jvm
                  else "pid,level,tags" if options.require_consistent_pid else "")
    if options.with_uptime:
        decorators = "uptime," + decorators
    elif options.with_uptimemillis:
        decorators = "uptimemillis," + decorators
    subprocess.run(["java", "-Xmx64m", "-XX:+UseG1GC", f"-Xlog:gc*:file=rot.gc:{decorators}:filecount=32,filesize=1K",
                    "-cp", tmp, "ForcePauses"], cwd=tmp, check=True)
    files = sorted(Path(tmp).glob("rot.gc*"))
    args = ["java", str(ROOT / "src/GcPauseGate.java")]
    if options.compare_baseline or options.copy_baseline_overlap:
        joined = Path(tmp) / "joined.gc"
        joined.write_bytes(b"\n".join(file.read_bytes() for file in files))
        baseline = files
        if options.gzip_baseline:
            baseline = []
            for file in files:
                compressed = file.with_name(file.name + ".gz")
                compressed.write_bytes(gzip.compress(file.read_bytes(), mtime=0))
                baseline.append(compressed)
        args.extend((str(joined), "--baseline", str(baseline[0])))
        for file in baseline[1:]:
            args.extend(("--baseline-append", str(file)))
    else:
        args.append(str(files[0]))
        for file in files[1:]:
            args.extend(("--append", str(file)))
    if options.copy_overlap or options.copy_baseline_overlap:
        pause = next(line for file in files for line in file.read_text(encoding="utf-8").splitlines()
                     if re.search(r"\[gc\s*\]\s+GC\(\d+\) Pause .*\s[0-9.]+ms$", line))
        copy = Path(tmp) / "overlap.gc"
        if options.gzip_baseline:
            copy = copy.with_suffix(".gc.gz")
            copy.write_bytes(gzip.compress((pause + "\n").encode("utf-8"), mtime=0))
        else:
            copy.write_text(pause + "\n", encoding="utf-8")
        if options.copy_baseline_overlap:
            args.extend(("--baseline-append", str(copy), "--baseline-dedupe-exact-overlap"))
        else:
            args.extend(("--append", str(copy), "--dedupe-exact-overlap"))
    print(f"retained_files={len(files)}", flush=True)
    if options.baseline_min_pauses is not None:
        args.extend(("--baseline-min-pauses", str(options.baseline_min_pauses)))
    if options.baseline_slowest is not None:
        args.extend(("--baseline-slowest", str(options.baseline_slowest)))
    if options.max_p95_increase_ms is not None:
        args.extend(("--max-p95-increase-ms", options.max_p95_increase_ms))
    if options.show_file_counts:
        args.append("--show-file-counts")
    if options.require_consistent_pid:
        args.append("--require-consistent-pid")
    if options.require_consistent_jvm:
        args.append("--require-consistent-jvm")
    raise SystemExit(subprocess.run([*args, "--slowest", "1", "--min-pauses", "12", "--p95-ms", "1000", *([] if options.text else ["--json"])]).returncode)
