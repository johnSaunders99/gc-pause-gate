"""Generate real G1 rotated logs and feed all retained fragments to the gate."""
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
work = ROOT / "work"
work.mkdir(exist_ok=True)
with tempfile.TemporaryDirectory(dir=work) as tmp:
    subprocess.run(["javac", "--release", "11", "-d", tmp, str(ROOT / "examples/ForcePauses.java")], check=True)
    subprocess.run(["java", "-Xmx64m", "-XX:+UseG1GC", "-Xlog:gc*:file=rot.gc::filecount=32,filesize=1K",
                    "-cp", tmp, "ForcePauses"], cwd=tmp, check=True)
    files = sorted(Path(tmp).glob("rot.gc*"))
    args = ["java", str(ROOT / "src/GcPauseGate.java"), str(files[0])]
    for file in files[1:]:
        args.extend(("--append", str(file)))
    print(f"retained_files={len(files)}", flush=True)
    raise SystemExit(subprocess.run([*args, "--slowest", "1", "--min-pauses", "12", "--p95-ms", "1000", "--json"]).returncode)
