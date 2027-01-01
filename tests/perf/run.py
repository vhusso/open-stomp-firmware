"""Measure committed firmware in fresh build directories. Run with --help for options."""
import argparse
from concurrent.futures import ProcessPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tarfile
import tempfile
from time import monotonic

import elftools
import unicorn

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(1, str(ROOT / "tools"))
import memory
import nam
import nam2os
import compare
from test_arm import check_counter


def output(*args, cwd=ROOT):
    return subprocess.check_output(args, cwd=cwd, text=True).strip()


def checkout(rev, patches, dest):
    commit = output("git", "rev-parse", "--verify", "--end-of-options", rev + "^{commit}")
    archive = dest / "src.tar"
    subprocess.run(["git", "archive", "-o", archive, commit, "firmware", "tools"], cwd=ROOT, check=True)
    with tarfile.open(archive) as src:
        src.extractall(dest, filter="data")
    applied = []
    for path in patches:
        data = path.read_bytes()
        changes = subprocess.check_output(["git", "apply", "--numstat", "--apply", "--include=firmware/**",
                                           "--include=tools/**", "-"], cwd=dest, input=data)
        if not changes:
            raise ValueError(f"{path} has no firmware or tools changes")
        applied.append({"name": path.name, "sha256": sha256(data).hexdigest()})
    return {"commit": commit, "patches": applied}


def environment(fw, fixtures, full):
    if output("make", "-s", "print-NEWUI_BUILTIN", "print-CUSTOM_HOME", cwd=fw) != "0\n1":
        raise ValueError("the memory contract requires the default external shell build")
    flags = output("make", "-s", "print-CPU", "print-CFLAGS", "print-CXXFLAGS", "print-LDFLAGS",
                   "print-UI_SMALL", "print-NEWUI_OPT", cwd=fw)
    # Include the target-specific override (currently -O3), which print-CXXFLAGS omits.
    nam_command = output("make", "--no-print-directory", "-n", "-B", "OUT=build",
                         "build/dsp/nam_a2.o", cwd=fw).splitlines()[-1]
    return {
        "mode": "full" if full else "smoke",
        "cpu": "Unicorn Cortex-M7 Thumb UC_HOOK_CODE",
        "python": platform.python_version(),
        "unicorn": unicorn.__version__, "unicorn_core": list(unicorn.uc_version()),
        "pyelftools": elftools.__version__,
        "tools": {tool: output(tool, "--version").splitlines()[0]
                  for tool in ("arm-none-eabi-gcc", "arm-none-eabi-g++", "arm-none-eabi-ld", "g++")},
        "flags": flags.splitlines(), "nam_command": nam_command,
        "makefile": sha256((fw / "Makefile").read_bytes()).hexdigest(),
        "fixtures": {key: sha256(value).hexdigest() for key, value in fixtures.items()},
        "measurement": {
            **{key: sha256((HERE / key).read_bytes()).hexdigest()
               for key in ("arm.py", "nam.py", "memory.py", "run.py")},
            "emu_chain_alloc.py": sha256((HERE.parent / "emu_chain_alloc.py").read_bytes()).hexdigest(),
        },
    }


def build(fw, jobs):
    subprocess.run(["make", "-s", f"-j{jobs}", "OUT=build", "build/v7-ui.elf"], cwd=fw, check=True)
    # Retain clear/rf even if GC removed these public functions from the app.
    flags = output("make", "-s", "print-CFLAGS", cwd=fw).split()
    subprocess.run(["arm-none-eabi-gcc", *flags, "-Wl,-Ttext=0x10000,-Tdata=0x40000,-e,nam_load_at",
                    "build/dsp/nam_a2.o", "apps/common/mini_libc.c", "-lgcc", "-o", "build/nam.elf"],
                   cwd=fw, check=True)


def save(path, result):
    with path.open("x") as dst:
        json.dump(result, dst, indent=2, sort_keys=True, allow_nan=False)
        dst.write("\n")


def measure(rev, patches, fixtures, args, path, baseline=None):
    start = monotonic()
    with tempfile.TemporaryDirectory() as tmp:
        fw = Path(tmp) / "firmware"
        source = checkout(rev, patches, Path(tmp))
        env = environment(fw, fixtures, args.full)
        if baseline is not None:
            compare.compatible_environment(baseline, env)
        print(f"Building {source['commit']} with {len(patches)} patches", flush=True)
        build(fw, args.jobs)
        built = monotonic()
        print(f"Build took {built - start:.1f}s. Measuring {args.output / path}", flush=True)
        elf = fw / "build/nam.elf"
        check_counter(elf)
        layout = memory.measure(fw / "build/v7-ui.elf")
        with ProcessPoolExecutor(max_workers=args.jobs) as pool:
            # Start the long A2 prewarms first so they overlap the smaller fixtures.
            order = sorted(fixtures, key=lambda key: key != "A2")
            cases = {k: pool.submit(nam.measure, elf, k, fixtures[k], args.full) for k in order}
            results = {}
            for k, job in cases.items():
                try:
                    results[k] = job.result()
                except Exception as exc:
                    raise RuntimeError(f"{k}: {exc}") from exc
        result = {"schema": compare.SCHEMA, "source": source, "environment": env, "memory": layout, "nam": results}
        compare.validate(result)
        save(args.output / path, result)
        print(f"Measurements took {monotonic() - built:.1f}s", flush=True)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rev", default="HEAD", help="candidate commit (default HEAD, excludes uncommitted changes)")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--base", help="build this baseline commit in the same environment")
    group.add_argument("--reference", type=Path, help="read a previous JSON baseline")
    parser.add_argument("--patch", type=Path, nargs="+", default=[], help="apply ordered firmware/tools patches to candidate")
    parser.add_argument("--output", type=Path, required=True, help="new directory for JSON and Markdown")
    parser.add_argument("--full", action="store_true", help="more models, longer streams and block sizes")
    parser.add_argument("--jobs", type=int, default=min(4, os.cpu_count() or 1))
    compare.options(parser)
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs must be positive")
    if args.warn_bytes < 0:
        parser.error("--warn-bytes must be nonnegative")
    if args.output.exists():
        raise FileExistsError(f"output directory already exists: {args.output}")
    model = Path(output("sh", "tests/test_nam.sh"))
    if not model.is_absolute():
        model = ROOT / model
    blob, _, _, info = nam2os.build_blob(json.loads(model.read_bytes()), fallback_name="A2")
    if info["C"] != 3 or info["L"] != 23:
        parser.error("expected a 23-layer C3 A2 Lite fixture")
    fixtures = nam.models(blob, args.full)
    baseline = None
    if args.reference:
        baseline = compare.read(args.reference)
    args.output.mkdir(parents=True, exist_ok=False)
    if args.base:
        baseline = measure(args.base, [], fixtures, args, "baseline.json")
    candidate = measure(args.rev, args.patch, fixtures, args, "candidate.json", baseline)
    if baseline:
        compare.report(baseline, candidate, args, args.output)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, RuntimeError, OSError, subprocess.CalledProcessError) as error:
        sys.exit(f"Performance suite failed: {error}")
