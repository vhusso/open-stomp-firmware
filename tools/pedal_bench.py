#!/usr/bin/env python3
"""Automated USB-CDC hardware benchmark & health-check runner for Open Stomp pedals.

Designed for repeatable Stage 1 / Stage 2 / Stage 3 hardware comparisons (e.g. Stock vs
fork/full-optimization vs perf/dsp-easy-wins vs fork/sample-drums) on a real Soran Dual Stomp
Pedal Lite or Tiny Stomp, or against tools/pedal_pty.py.

Subcommands:
    pedal_bench.py smoke [--port PATH]
        Read-only health check (version, mods, room, crashlog, prof, live status line).

    pedal_bench.py run --label NAME --out FILE.json [--port PATH] [options]
        Run standardized in-RAM DSP scenarios (never writes presets or erases flash), capture
        settled `prof` worst-case CPU% windows and status telemetry, restore the starting
        preset on exit, and write a JSON report.

    pedal_bench.py compare BASE.json CAND.json [--md REPORT.md]
        Compare two captured JSON runs and print (or save) a Markdown delta table.

Zero external dependencies: Python stdlib + termios/select. Auto-detects Open Stomp USB-CDC
(VID:PID 3962:2000 or 1209:0001) on both macOS (/dev/cu.usbmodem* via ioreg) and Linux
(/sys/class/tty/ttyACM*).
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import select
import statistics
import subprocess
import sys
import termios
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

USB_IDS = {("3962", "2000"), ("1209", "0001")}

EQ10_CURVE = [
    ("eq10_31", "2"), ("eq10_62", "-3"), ("eq10_125", "5"), ("eq10_250", "-4"),
    ("eq10_500", "3"), ("eq10_1k", "5"), ("eq10_2k", "-6"), ("eq10_4k", "4"),
    ("eq10_8k", "-7"), ("eq10_16k", "2"), ("eq10_level", "-1"),
]


@dataclass
class Scenario:
    name: str
    description: str
    setup: list[str]
    stress: list[str] = None  # optional loop commands executed before prof measurement
    query_mods: bool = False
    requires_settings: bool = False
    requires_drums: bool = False


def build_scenarios(include_settings: bool = False, with_drums: bool = False) -> list[Scenario]:
    """Return the ordered list of standardized in-RAM benchmark scenarios.

    Note: firmware `chain free` switches to free-chain mode and ignores trailing tokens on the
    same line (firmware/apps/v7-ui/chain.h), so every scenario starts with `chain free` followed
    by a separate `chain clear` or `chain <blocks>` command.
    """
    eq10_cmds = ["eq 1", "eq_type 2"] + [f"{k} {v}" for k, v in EQ10_CURVE]
    scenarios = [
        Scenario(
            name="dry_empty",
            description="Empty free chain (baseline ISR + framework overhead)",
            setup=["chain free", "chain clear"],
        ),
        Scenario(
            name="g10_eq",
            description="10-band graphic EQ only",
            setup=["chain free", "chain eq"] + eq10_cmds,
        ),
        Scenario(
            name="cab_512",
            description="Cab IR 512 samples (11 ms, cab_len=3) + 10-band EQ",
            setup=["chain free", "chain cab,eq", "cab 1", "cab_len 3"] + eq10_cmds,
        ),
        Scenario(
            name="cab_1024",
            description="Cab IR 1024 samples (21 ms, cab_len=2) + 10-band EQ",
            setup=["chain free", "chain cab,eq", "cab 1", "cab_len 2"] + eq10_cmds,
        ),
        Scenario(
            name="cab_2048",
            description="Cab IR 2048 samples (43 ms, cab_len=1) + 10-band EQ",
            setup=["chain free", "chain cab,eq", "cab 1", "cab_len 1"] + eq10_cmds,
        ),
        Scenario(
            name="cab_4096",
            description="Cab IR Full (up to 4096 samples, cab_len=0) + 10-band EQ",
            setup=["chain free", "chain cab,eq", "cab 1", "cab_len 0"] + eq10_cmds,
        ),
        Scenario(
            name="rev_room",
            description="Room reverb (rev_type=0)",
            setup=["chain free", "chain rev", "rev 1", "rev_type 0"],
        ),
        Scenario(
            name="rev_hall",
            description="Hall reverb (rev_type=1)",
            setup=["chain free", "chain rev", "rev 1", "rev_type 1"],
        ),
        Scenario(
            name="rev_plate",
            description="Plate reverb (rev_type=2)",
            setup=["chain free", "chain rev", "rev 1", "rev_type 2"],
        ),
        Scenario(
            name="rev_spring",
            description="Spring reverb (rev_type=3)",
            setup=["chain free", "chain rev", "rev 1", "rev_type 3"],
        ),
        Scenario(
            name="rev_shimmer",
            description="Shimmer reverb (rev_type=4)",
            setup=["chain free", "chain rev", "rev 1", "rev_type 4"],
        ),
        Scenario(
            name="od_comp_stack",
            description="Yellow Dist + Red Comp + RS Comp (3 OD/FX slots)",
            setup=[
                "chain free",
                "chain drive,drive2,drive3",
                "drive_on 1", "od_type 3",
                "drive2 1", "drive2_type 1",
                "drive3 1", "drive3_type 2",
            ],
        ),
        Scenario(
            name="amp_native_cab4096",
            description="Native NAM Amp + Full Cab IR + 10-band EQ",
            setup=["chain free", "chain amp,cab,eq", "amp 1", "amp_mode 0", "cab 1", "cab_len 0"] + eq10_cmds,
        ),
        Scenario(
            name="amp_light_cab1024",
            description="Light Amp (Fitted Filter) + Cab 1024 + 10-band EQ",
            setup=["chain free", "chain amp,cab,eq", "amp 1", "amp_mode 1", "cab 1", "cab_len 2"] + eq10_cmds,
        ),
        Scenario(
            name="dense_10_chain",
            description="Dense 10-effect chain across Drive/Mod/Delay/Reverb + mods pool check",
            setup=[
                "chain free",
                "chain drive,drive2,drive3,mod,mod2,mod3,delay,delay2,rev,rev2",
                "drive_on 1", "od_type 3",
                "drive2 1", "drive2_type 1",
                "drive3 1", "drive3_type 2",
                "mod 1", "mod_type 3",
                "mod2 1", "mod2_type 0",
                "mod3 1", "mod3_type 6",
                "delay 1", "delay_type 3",
                "delay2 1", "delay2_type 0",
                "rev 1", "rev_type 2",
                "rev2 1", "rev2_type 3",
            ],
            query_mods=True,
        ),
        Scenario(
            name="reorder_stress",
            description="10 live free-chain reorder swaps (checks ducking & overload stability)",
            setup=["chain free", "chain eq,drive,rev", "eq 1", "drive_on 1", "rev 1", "rev_type 1"],
            stress=["chain rev,eq,drive", "chain eq,drive,rev"] * 5,
        ),
        Scenario(
            name="cab_len_cycle",
            description="20 live Cab Length 512<->Full cycles (checks stability & zero overloads)",
            setup=["chain free", "chain cab", "cab 1", "cab_len 0"],
            stress=["cab_len 3", "cab_len 0"] * 10,
        ),
    ]
    if include_settings:
        scenarios.append(
            Scenario(
                name="dual_cab_split_stereo",
                description="Stereo Split + Dual Cab (4096 + 1024) + 10-band EQ + GEQ (restores settings)",
                setup=[
                    "out_stereo 1", "geq 1",
                    "chain free",
                    "chain split,cab,cab2,eq",
                    "split 1", "row_cab 1", "row_cab2 2",
                    "cab 1", "cab_len 0", "cab_lcut 90", "cab_hcut 7500",
                    "cab2 1", "cab2_len 2", "cab2_lcut 80", "cab2_hcut 8000",
                ] + eq10_cmds,
                requires_settings=True,
            )
        )
    if with_drums:
        scenarios.append(
            Scenario(
                name="drums_playback",
                description="Drums active over empty chain (probes kitlist if supported)",
                setup=["chain free", "chain clear", "drums on"],
                requires_drums=True,
            )
        )
    return scenarios


def find_port() -> Path | None:
    """Auto-detect Open Stomp USB-CDC serial port on Linux or macOS."""
    env_port = os.environ.get("STOMP_FIRMWARE_PORT")
    if env_port:
        p = Path(env_port)
        return p if p.exists() else None

    # Linux sysfs lookup
    sys_tty = Path("/sys/class/tty")
    if sys_tty.is_dir():
        for tty in sorted(sys_tty.glob("ttyACM*")):
            dev = (tty / "device").resolve().parent
            try:
                vid = (dev / "idVendor").read_text().strip().lower()
                pid = (dev / "idProduct").read_text().strip().lower()
                if (vid, pid) in USB_IDS:
                    return Path("/dev") / tty.name
            except OSError:
                pass
        return None

    # macOS IOKit lookup via ioreg for VID:PID 0x3962:0x2000 or 0x1209:0x0001
    if sys.platform == "darwin":
        try:
            out = subprocess.check_output(
                ["ioreg", "-r", "-c", "IOUSBHostDevice", "-l", "-w", "0"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=3,
            )
            blocks = out.split("+-o ")
            for blk in blocks:
                vm = re.search(r'"idVendor"\s*=\s*(\d+)', blk)
                pm = re.search(r'"idProduct"\s*=\s*(\d+)', blk)
                if not vm or not pm:
                    continue
                vid = f"{int(vm.group(1)):04x}"
                pid = f"{int(pm.group(1)):04x}"
                if (vid, pid) in USB_IDS:
                    cm = re.search(r'"IOCalloutDevice"\s*=\s*"([^"]+)"', blk)
                    if cm and Path(cm.group(1)).exists():
                        return Path(cm.group(1))
        except (OSError, subprocess.SubprocessError):
            pass
        # Fallback: single /dev/cu.usbmodem* if unambiguous
        modems = sorted(glob.glob("/dev/cu.usbmodem*"))
        if len(modems) == 1:
            return Path(modems[0])
    return None


def parse_kv_tokens(line: str) -> dict[str, str]:
    """Parse space-separated `k=v` tokens from a firmware reply or status line."""
    out: dict[str, str] = {}
    for tok in line.split():
        if "=" in tok:
            k, v = tok.split("=", 1)
            out[k] = v
    return out


def parse_prof(line: str) -> dict:
    """Parse `prof worst=12.3% amp=8.1 cab=2.4 rest=1.8` into structured floats."""
    if not line.startswith("prof "):
        raise ValueError(f"unexpected prof reply: {line!r}")
    kv = parse_kv_tokens(line[5:])
    if "worst" not in kv:
        raise ValueError(f"missing worst= in prof reply: {line!r}")
    worst = float(kv["worst"].rstrip("%"))
    blocks = {}
    for k, v in kv.items():
        if k == "worst":
            continue
        try:
            blocks[k] = float(v.rstrip("%"))
        except ValueError:
            pass
    return {"worst_pct": worst, "blocks": blocks, "raw": line}


def parse_mods(line: str) -> dict:
    """Parse `mods sandbox=on code=38400/50176 ram=200000/4194304 fails=0 ...`."""
    kv = parse_kv_tokens(line)
    res: dict = {"raw": line, "fails": int(kv.get("fails", "0")), "sandbox": kv.get("sandbox", "")}
    for key in ("code", "ram"):
        if key in kv and "/" in kv[key]:
            used_s, total_s = kv[key].split("/", 1)
            used, total = int(used_s), int(total_s)
            res[f"{key}_used"] = used
            res[f"{key}_total"] = total
            res[f"{key}_free"] = total - used
    slots = {}
    for k, v in kv.items():
        if k in ("sandbox", "code", "ram", "fails"):
            continue
        slots[k] = v
    res["slots"] = slots
    return res


def parse_status(line: str) -> dict[str, str]:
    """Parse a live `t=... dsp=... ovl=...` status line."""
    return parse_kv_tokens(line)


class SerialLink:
    """Raw termios serial/PTY/socket transport compatible with Open Stomp USB-CDC CLI."""

    def __init__(self, port: Path | None = None, fd: int | None = None, label: str | None = None):
        if fd is not None:
            self.port = Path(label or "<fd>")
            self.fd = fd
        else:
            assert port is not None
            self.port = port
            self.fd = os.open(str(port), os.O_RDWR | os.O_NOCTTY)
        try:
            attrs = termios.tcgetattr(self.fd)
            attrs[0] = attrs[1] = attrs[3] = 0
            attrs[2] |= termios.CS8 | termios.CREAD | termios.CLOCAL
            attrs[6][termios.VMIN] = 0
            attrs[6][termios.VTIME] = 0
            termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
        except termios.error:
            # Allow socketpairs / non-tty fds in unit tests
            pass
        self._buf = b""
        self.last_status: dict[str, str] = {}
        self.status_history: list[dict[str, str]] = []

    @classmethod
    def from_fd(cls, fd: int, label: str = "<mock>") -> SerialLink:
        return cls(fd=fd, label=label)

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def __enter__(self) -> SerialLink:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def _iter_lines(self, timeout: float):
        end = time.monotonic() + timeout
        while True:
            while b"\n" in self._buf:
                raw, self._buf = self._buf.split(b"\n", 1)
                yield raw.decode("utf-8", errors="replace").rstrip("\r")
            rem = end - time.monotonic()
            if rem <= 0:
                return
            r, _, _ = select.select([self.fd], [], [], min(0.05, rem))
            if not r:
                continue
            chunk = os.read(self.fd, 4096)
            if not chunk:
                return
            self._buf += chunk

    def drain(self, seconds: float = 0.25) -> None:
        for line in self._iter_lines(seconds):
            if line.startswith("t="):
                st = parse_status(line)
                self.last_status = st
                self.status_history.append(st)

    def command(self, cmd: str, until: tuple[str, ...] = ("ok", "err", "? "), timeout: float = 3.0) -> list[str]:
        os.write(self.fd, (cmd + "\n").encode("utf-8"))
        out: list[str] = []
        for line in self._iter_lines(timeout):
            if not line:
                continue
            if line.startswith("t="):
                st = parse_status(line)
                self.last_status = st
                self.status_history.append(st)
                continue
            out.append(line)
            if until and line.startswith(until):
                break
        return out


def _status_int(st: dict[str, str], key: str) -> int:
    try:
        return int(float(st.get(key, "0")))
    except ValueError:
        return 0


def _status_float(st: dict[str, str], key: str) -> float | None:
    if key not in st:
        return None
    try:
        return float(st[key])
    except ValueError:
        return None


def capture_metadata(link: SerialLink) -> dict:
    """Query read-only firmware metadata and current status snapshot."""
    link.drain(0.35)
    ver_lines = link.command("version", ("ok version", "err", "? "))
    mods_lines = link.command("mods", ("mods ", "err", "? "))
    room_lines = link.command("room", ("room ", "err", "? "))
    crash_lines = link.command("crashlog", ("crashlog", "ok ", "err", "? "))
    fx_lines = link.command("fxlist", ("fxlist ", "err", "? "))

    # Wait briefly if we haven't seen a status line yet (status ticks every ~1 s)
    if not link.last_status:
        link.drain(1.2)

    meta = {
        "version": ver_lines[-1] if ver_lines else "",
        "mods": parse_mods(mods_lines[-1]) if mods_lines and mods_lines[-1].startswith("mods ") else {},
        "room": parse_kv_tokens(room_lines[-1]) if room_lines else {},
        "crashlog": crash_lines[-1] if crash_lines else "",
        "fxlist": parse_kv_tokens(fx_lines[-1]) if fx_lines else {},
        "initial_status": dict(link.last_status),
    }
    return meta


def run_benchmark(
    link: SerialLink,
    label: str,
    scenarios: list[Scenario],
    windows: int = 3,
    window_s: float = 1.0,
    settle_s: float = 0.4,
    restore_preset: int | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict:
    """Execute benchmark scenarios against an open SerialLink and return a JSON-serializable report."""
    meta = capture_metadata(link)
    init_st = meta["initial_status"]
    start_preset = restore_preset
    if start_preset is None:
        pnum = _status_int(init_st, "preset")
        if 1 <= pnum <= 100:
            start_preset = pnum

    saved_settings: dict[str, str] = {}
    if any(sc.requires_settings for sc in scenarios):
        slines = link.command("settings", ("settings ", "err", "? "), timeout=4.0)
        if slines:
            kv = parse_kv_tokens(slines[-1])
            for k in ("out_stereo", "geq"):
                if k in kv:
                    saved_settings[k] = kv[k]

    results: dict[str, dict] = {}
    drums_started = False
    try:
        for sc in scenarios:
            cmd_errors: list[str] = []

            def send_checked(cmd: str) -> None:
                nonlocal drums_started
                until = ("chain ", "ok", "err", "? ") if cmd.startswith("chain ") else ("ok", "err", "? ")
                rep = link.command(cmd, until=until)
                last = rep[-1] if rep else ""
                if not last or last.startswith(("err", "? ")):
                    cmd_errors.append(f"{cmd} -> {last or 'timeout'}")
                elif cmd.startswith("chain ") and cmd not in ("chain free", "chain fixed", "chain clear"):
                    want = "ok chain free " + cmd[6:].strip()
                    if last != want:
                        cmd_errors.append(f"{cmd} -> {last!r} (expected {want!r})")
                if cmd == "drums on" and last.startswith("ok"):
                    drums_started = True

            for cmd in sc.setup:
                send_checked(cmd)

            if sc.stress:
                for cmd in sc.stress:
                    send_checked(cmd)

            # Let audio settle, then send a priming `prof` to reset the worst-case tracker
            if settle_s > 0:
                link.drain(settle_s)
            link.command("prof", ("prof ", "err", "? "))

            ovl0 = _status_int(link.last_status, "ovl")
            err0 = _status_int(link.last_status, "err")
            hist_start = len(link.status_history)

            samples: list[dict] = []
            for _ in range(windows):
                if window_s > 0:
                    link.drain(window_s)
                else:
                    sleep_fn(0.0)
                plines = link.command("prof", ("prof ", "err", "? "))
                if plines and plines[-1].startswith("prof "):
                    samples.append(parse_prof(plines[-1]))
                else:
                    cmd_errors.append(f"prof -> {plines[-1] if plines else 'timeout'}")

            ovl1 = _status_int(link.last_status, "ovl")
            err1 = _status_int(link.last_status, "err")
            win_status = link.status_history[hist_start:]
            dsp_vals = [v for v in (_status_float(s, "dsp") for s in win_status) if v is not None]

            worsts = [s["worst_pct"] for s in samples]
            block_keys = sorted({k for s in samples for k in s["blocks"]})
            block_medians = {
                k: round(statistics.median([s["blocks"].get(k, 0.0) for s in samples]), 2)
                for k in block_keys
            }

            entry: dict = {
                "description": sc.description,
                "windows": len(samples),
                "prof_worst_median_pct": round(statistics.median(worsts), 2) if worsts else None,
                "prof_worst_max_pct": round(max(worsts), 2) if worsts else None,
                "prof_samples_pct": worsts,
                "blocks_median_pct": block_medians,
                "status_dsp_median_pct": round(statistics.median(dsp_vals), 2) if dsp_vals else None,
                "ovl_delta": max(0, ovl1 - ovl0),
                "err_delta": max(0, err1 - err0),
                "errors": cmd_errors,
            }

            if sc.query_mods:
                mlines = link.command("mods", ("mods ", "err", "? "))
                if mlines and mlines[-1].startswith("mods "):
                    entry["mods"] = parse_mods(mlines[-1])

            if sc.requires_drums:
                klines = link.command("kitlist", ("kitlist", "err", "? "))
                entry["kitlist"] = klines[-1] if klines else ""
                link.command("drums off")
                drums_started = False

            results[sc.name] = entry
    finally:
        if drums_started:
            link.command("drums off")
        for k, v in saved_settings.items():
            link.command(f"{k} {v}")
        if start_preset is not None:
            link.command(f"preset {start_preset}")

    crash_after = link.command("crashlog", ("crashlog", "ok ", "err", "? "))
    return {
        "schema": 1,
        "label": label,
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "port": str(link.port),
        "meta": meta,
        "crashlog_after": crash_after[-1] if crash_after else "",
        "restored_preset": start_preset,
        "scenarios": results,
    }


def format_run_summary(report: dict) -> str:
    """Format a single benchmark run as a readable Markdown table."""
    lines = [
        f"# Pedal Benchmark — {report['label']}",
        "",
        f"- Firmware: `{report['meta'].get('version', 'unknown')}`",
        f"- Captured: `{report['captured_at']}` on `{report['port']}`",
        f"- Crashlog after: `{report.get('crashlog_after', '')}`",
        "",
        "| Scenario | `prof` worst med (%) | `prof` worst max (%) | Top blocks (%) | Ovl Δ | Errors |",
        "|---|---:|---:|---|---:|---:|",
    ]
    for name, sc in report["scenarios"].items():
        med = "-" if sc["prof_worst_median_pct"] is None else f"{sc['prof_worst_median_pct']:.1f}"
        mx = "-" if sc["prof_worst_max_pct"] is None else f"{sc['prof_worst_max_pct']:.1f}"
        top = sorted(sc["blocks_median_pct"].items(), key=lambda kv: -kv[1])[:3]
        top_s = ", ".join(f"{k}={v:.1f}" for k, v in top)
        lines.append(f"| `{name}` | {med} | {mx} | {top_s} | {sc['ovl_delta']} | {len(sc['errors'])} |")
    return "\n".join(lines) + "\n"


def format_comparison(base: dict, cand: dict) -> str:
    """Format a Markdown before/after comparison table between two captured runs."""
    lines = [
        f"# Hardware Comparison: `{base['label']}` vs `{cand['label']}`",
        "",
        f"- Baseline (`{base['label']}`): `{base['meta'].get('version', 'unknown')}`",
        f"- Candidate (`{cand['label']}`): `{cand['meta'].get('version', 'unknown')}`",
        "",
        "| Scenario | Base med (%) | Cand med (%) | Δ (pp) | Δ (%) | Base ovl | Cand ovl |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    all_names = list(dict.fromkeys(list(base["scenarios"]) + list(cand["scenarios"])))
    for name in all_names:
        b = base["scenarios"].get(name)
        c = cand["scenarios"].get(name)
        bm = b["prof_worst_median_pct"] if b else None
        cm = c["prof_worst_median_pct"] if c else None
        if bm is not None and cm is not None:
            dpp = cm - bm
            dpct = (100.0 * dpp / bm) if bm > 0 else 0.0
            dpp_s = f"{dpp:+.1f}"
            dpct_s = f"{dpct:+.1f}%"
        else:
            dpp_s = dpct_s = "-"
        bm_s = "-" if bm is None else f"{bm:.1f}"
        cm_s = "-" if cm is None else f"{cm:.1f}"
        bo = b["ovl_delta"] if b else "-"
        co = c["ovl_delta"] if c else "-"
        lines.append(f"| `{name}` | {bm_s} | {cm_s} | {dpp_s} | {dpct_s} | {bo} | {co} |")

    b_mods = base["scenarios"].get("dense_10_chain", {}).get("mods") or base["meta"].get("mods") or {}
    c_mods = cand["scenarios"].get("dense_10_chain", {}).get("mods") or cand["meta"].get("mods") or {}
    if "code_free" in b_mods and "code_free" in c_mods:
        lines += [
            "",
            "## Effect Module Pool (`mods`)",
            "",
            f"- Code free: `{b_mods['code_free']} B` → `{c_mods['code_free']} B` ({c_mods['code_free'] - b_mods['code_free']:+d} B), fails `{b_mods.get('fails', 0)}` → `{c_mods.get('fails', 0)}`",
            f"- RAM free: `{b_mods.get('ram_free', 0)} B` → `{c_mods.get('ram_free', 0)} B` ({c_mods.get('ram_free', 0) - b_mods.get('ram_free', 0):+d} B)",
        ]
    return "\n".join(lines) + "\n"


def resolve_port(port_arg: str | None) -> Path:
    if port_arg:
        p = Path(port_arg)
        if not p.exists():
            sys.exit(f"port not found: {p}")
        return p
    p = find_port()
    if not p:
        sys.exit(
            "Open Stomp pedal not found on USB (VID:PID 3962:2000 or 1209:0001). "
            "Pass --port /dev/cu.usbmodem... (macOS) or --port /dev/ttyACM0 (Linux), "
            "or set STOMP_FIRMWARE_PORT."
        )
    return p


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Open Stomp USB-CDC hardware benchmark and smoke-test tool")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_smoke = sub.add_parser("smoke", help="Read-only pedal health check")
    p_smoke.add_argument("--port", help="Serial port path (auto-detected if omitted)")

    p_run = sub.add_parser("run", help="Run standardized in-RAM DSP scenarios and save JSON")
    p_run.add_argument("--label", required=True, help="Run label (e.g. stock, stage1, stage2)")
    p_run.add_argument("--out", required=True, help="Output JSON path")
    p_run.add_argument("--port", help="Serial port path (auto-detected if omitted)")
    p_run.add_argument("--windows", type=int, default=3, help="Number of prof windows per scenario (default 3)")
    p_run.add_argument("--window-s", type=float, default=1.0, help="Seconds per prof window (default 1.0)")
    p_run.add_argument("--settle-s", type=float, default=0.4, help="Settle seconds before priming prof (default 0.4)")
    p_run.add_argument("--restore-preset", type=int, help="Preset 1..100 to restore on exit (default: initial)")
    p_run.add_argument("--include-settings", action="store_true", help="Also run stereo Split + GEQ (restores settings)")
    p_run.add_argument("--with-drums", action="store_true", help="Also probe drums + kitlist (Stage 3)")
    p_run.add_argument("--only", help="Comma-separated subset of scenario names to run")
    p_run.add_argument("--dry-run", action="store_true", help="Print scenarios and commands without opening serial")

    p_cmp = sub.add_parser("compare", help="Compare two captured JSON benchmark runs")
    p_cmp.add_argument("base", help="Baseline JSON file")
    p_cmp.add_argument("cand", help="Candidate JSON file")
    p_cmp.add_argument("--md", help="Optional path to write Markdown report")

    args = ap.parse_args(argv)

    if args.cmd == "compare":
        base = json.loads(Path(args.base).read_text())
        cand = json.loads(Path(args.cand).read_text())
        md = format_comparison(base, cand)
        if args.md:
            Path(args.md).write_text(md)
        print(md, end="")
        return 0

    if args.cmd == "smoke":
        port = resolve_port(args.port)
        with SerialLink(port) as link:
            meta = capture_metadata(link)
            plines = link.command("prof", ("prof ", "err", "? "))
            prof = parse_prof(plines[-1]) if plines and plines[-1].startswith("prof ") else {}
        print(json.dumps({"port": str(port), "meta": meta, "prof": prof}, indent=2))
        return 0

    scenarios = build_scenarios(include_settings=args.include_settings, with_drums=args.with_drums)
    if args.only:
        want = [s.strip() for s in args.only.split(",") if s.strip()]
        by_name = {s.name: s for s in scenarios}
        unknown = [w for w in want if w not in by_name]
        if unknown:
            sys.exit(f"unknown scenarios: {', '.join(unknown)}")
        scenarios = [by_name[w] for w in want]

    if args.dry_run:
        for sc in scenarios:
            print(f"[{sc.name}] {sc.description}")
            for c in sc.setup:
                print(f"  {c}")
            if sc.stress:
                print(f"  # stress ({len(sc.stress)} commands)")
        return 0

    port = resolve_port(args.port)
    with SerialLink(port) as link:
        report = run_benchmark(
            link,
            label=args.label,
            scenarios=scenarios,
            windows=args.windows,
            window_s=args.window_s,
            settle_s=args.settle_s,
            restore_preset=args.restore_preset,
        )
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(report, indent=2) + "\n")
    print(format_run_summary(report), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
