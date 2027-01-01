"""Compare saved measurements. Reject mismatched workloads before computing deltas."""
import argparse
import json
import math
from pathlib import Path
import re
from statistics import mean

SCHEMA = 1


def options(parser):
    def percent(value):
        number = float(value)
        if not math.isfinite(number) or number < 0:
            raise argparse.ArgumentTypeError("expected a finite nonnegative percentage")
        return number

    parser.add_argument("--warn-percent", type=percent, default=0,
                        help="report mean or peak increases above this percentage (default 0)")
    parser.add_argument("--warn-bytes", type=int, default=0,
                        help="report capacity losses greater than this many bytes (default 0)")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def validate(result):
    require(result["schema"] == SCHEMA, "unsupported performance report version")
    require(re.fullmatch("[0-9a-f]{40}", result["source"]["commit"]), "invalid source commit")
    require(isinstance(result["source"]["patches"], list), "missing patch provenance")
    for patch in result["source"]["patches"]:
        require(patch["name"] and re.fullmatch("[0-9a-f]{64}", patch["sha256"]), "invalid patch provenance")
    require(result["environment"]["mode"] in ("smoke", "full"), "unknown benchmark mode")
    models = result["environment"]["fixtures"]
    require(set(result["nam"]) == set(models) and {"A2", "C2", "C3", "C4", "C8"} <= models.keys(),
            "missing or unexpected fixtures")
    for name, case in result["nam"].items():
        require(models[name] == case["model_sha256"], f"{name} fixture digest mismatch")
        for engine in ("e0", "e1"):
            require(f"{engine}/32" in case["counts"] and f"{engine}/stream" in case["audio"],
                    f"{name} missing {engine} results")
        for key, series in case["counts"].items():
            require(isinstance(series, list) and series and all(type(n) is int and n > 0 for n in series),
                    f"invalid instruction count for {name}/{key}")
        for digest in case["audio"].values():
            require(re.fullmatch("[0-9a-f]{64}", digest), f"invalid audio digest in {name}")
    layout = result["memory"]
    free = layout["free"]
    require({"ITCM", "DTCM", "OCRAM", "RES", "SDRAM", "USB", "tuner", "looper", "chain_code", "chain_ram"}
            <= free.keys() and all(type(n) is int and n >= 0 for n in free.values()), "invalid memory headroom")
    for group in ("sections", "symbols"):
        require(layout[group] and all(type(n) is int and n >= 0 for n in layout[group].values()),
                f"invalid memory {group}")
    chain = layout["chain"]
    steps = chain["steps"]
    require(steps and all(step["state"] == 2 for step in steps), "failed effect-chain allocation")
    require(chain["code_capacity"] == layout["capacity"]["effect_code"] and
            steps[-1]["free_code"] == free["chain_code"] and steps[-1]["free_ram"] == free["chain_ram"],
            "inconsistent chain capacity")


def chain_identity(layout):
    return [(s["slot"], s["kind"], s["type"], s["name"]) for s in layout["chain"]["steps"]]


def read(path):
    try:
        result = json.loads(path.read_bytes())
        validate(result)
        return result
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise ValueError(f"invalid performance record {path}: {error}") from error


def compatible_environment(base, env):
    old = base["environment"]
    changed = sorted(key for key in old.keys() | env.keys() if key not in old or key not in env or old[key] != env[key])
    require(not changed, "incompatible baseline environment: " + ", ".join(changed))


def compare(base, candidate, percent=0, budget=0):
    require(budget >= 0 and math.isfinite(percent) and percent >= 0, "negative or invalid threshold")
    validate(base)
    validate(candidate)
    compatible_environment(base, candidate["environment"])
    old, new = base["memory"], candidate["memory"]
    require(old["layout"] == new["layout"] and old["free"].keys() == new["free"].keys(),
            "incompatible memory layouts")
    require(chain_identity(old) == chain_identity(new), "incompatible effect chains")
    delta = {"audio_failures": [], "instructions": {}, "warnings": []}
    for group in ("free", "sections", "symbols"):
        a, b = old[group], new[group]
        delta[group] = {k: b.get(k, 0) - a.get(k, 0) for k in sorted(a.keys() | b.keys())
                        if group == "free" or b.get(k, 0) != a.get(k, 0)}
    for key, value in delta["free"].items():
        if value < -budget:
            delta["warnings"].append(key)
    for name, ref in base["nam"].items():
        cur = candidate["nam"][name]
        def workload(case):
            return {k: v for k, v in case.items() if k not in ("counts", "audio")}
        require(workload(ref) == workload(cur), f"incompatible {name} signals or model")
        for group in ("counts", "audio"):
            require(ref[group].keys() == cur[group].keys(), f"incompatible {name} {group} cases")
        for key, digest in ref["audio"].items():
            if digest != cur["audio"][key]:
                delta["audio_failures"].append(f"{name}/{key}")
        for key, series in ref["counts"].items():
            label = f"{name}/{key}"
            other = cur["counts"][key]
            require(len(series) == len(other), f"incompatible sampling for {label}")
            avg, peak = mean(series), max(series)
            new_avg, new_peak = mean(other), max(other)
            change = 100 * (new_avg - avg) / avg
            worst = 100 * (new_peak - peak) / peak
            delta["instructions"][label] = dict(base=avg, candidate=new_avg, percent=change,
                                                 peak_before=peak, peak_after=new_peak, peak_percent=worst)
            if max(change, worst) > percent:
                delta["warnings"].append(label)
    delta["warnings"].sort()
    delta["audio_failures"].sort()
    return delta


def describe(result):
    src = result["source"]
    patches = ", ".join(p["name"] for p in src["patches"])
    return src["commit"][:12] + (" + " + patches if patches else "")


def markdown(base, candidate, delta):
    failed = delta["audio_failures"]
    lines = ["# Open Stomp performance", "", f"Comparing `{describe(base)}` with `{describe(candidate)}` "
             f"({base['environment']['mode']}).", "",
             "Audio differs for " + ", ".join(failed) if failed else "All measured NAM audio matched bit for bit.",
             "", "Unicorn instructions per call. Hardware timing and dropouts require a pedal.", "",
             "| Fixture / engine / call | Mean before | Mean after | Change | Peak before | Peak after |",
             "|---|---:|---:|---:|---:|---:|"]
    for key, row in sorted(delta["instructions"].items()):
        if not (key.endswith("/e0/32") or key in ("A2/e0/reset", "A2/e0/cold", "A2/e0/reload", "A2/e0/first32")):
            continue
        lines.append(f"| {key} | {row['base']:,.1f} | {row['candidate']:,.1f} | {row['percent']:+.2f}% "
                     f"| {row['peak_before']:,} | {row['peak_after']:,} |")
    lines += ["", "The table highlights engine 0. The JSON includes both engines and every block size.",
              "", "| Available bytes | Before | After | Change |", "|---|---:|---:|---:|"]
    for key, diff in delta["free"].items():
        lines.append(f"| {key} | {base['memory']['free'][key]:,} | {candidate['memory']['free'][key]:,} | {diff:+,} |")
    lines += ["", "ITCM and DTCM exclude the module and stack reserves. USB shares OCRAM. "
              "Chain figures assume successful module startup.", "",
              f"Advisories raised for {len(delta['warnings'])} metrics. "
              "See comparison.json for every warning and section or symbol change."]
    warnings = [(max(r["percent"], r["peak_percent"]), k) for k, r in delta["instructions"].items()
                if k in delta["warnings"]]
    if warnings:
        lines += ["", "Largest increases in mean or peak instructions", ""]
        lines.extend(f"- {k} increased by {pct:.3f}%" for pct, k in sorted(warnings, reverse=True)[:5])
    return "\n".join(lines) + "\n"


def report(base, candidate, args, folder):
    delta = compare(base, candidate, args.warn_percent, args.warn_bytes)
    delta.update(baseline=base["source"], candidate=candidate["source"],
                 warn_percent=args.warn_percent, warn_bytes=args.warn_bytes)
    summary = markdown(base, candidate, delta)
    with (folder / "comparison.json").open("x") as dst:
        json.dump(delta, dst, indent=2, sort_keys=True, allow_nan=False)
        dst.write("\n")
    with (folder / "comparison.md").open("x") as dst:
        dst.write(summary)
    print(summary)
    require(not delta["audio_failures"], "NAM audio changed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    options(parser)
    args = parser.parse_args()
    try:
        args.output.mkdir(parents=True, exist_ok=False)
        report(read(args.baseline), read(args.candidate), args, args.output)
    except (ValueError, KeyError, OSError) as exc:
        parser.exit(1, f"Comparison failed: {exc}\n")
