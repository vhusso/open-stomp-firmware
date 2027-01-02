#!/usr/bin/env python3
"""Deterministic tests for tools/pedal_bench.py (protocol safety, firmware key validation,
end-to-end PTY capture, restoration on exit, and Markdown comparison).

    python3 -I tests/pedal_bench_check.py
"""
from __future__ import annotations

import json
import os
import re
import select
import socket
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import pedal_bench as pb  # noqa: E402

FORBIDDEN_PREFIXES = (
    "preset_save", "preset_delete", "preset_new", "preset_name",
    "delete", "save", "pooldrop", "poolraw", "datawrite",
    "kitdel", "kitput", "fxdel", "fxput", "shdel", "shput",
    "crashtest", "restest",
)


def parse_firmware_keys() -> tuple[dict[str, tuple[float, float]], dict[str, tuple[float, float]]]:
    """Extract keys[] and skeys[] names from firmware/apps/v7-ui/main.c."""
    src = (ROOT / "firmware" / "apps" / "v7-ui" / "main.c").read_text()

    def extract_table(marker: str) -> dict[str, tuple[float, float]]:
        start = src.index(marker)
        end = src.index("};", start)
        block = src[start:end]
        out: dict[str, tuple[float, float]] = {}
        for m in re.finditer(r'\{"([a-z0-9_]+)"\s*,', block):
            out[m.group(1)] = (float("-inf"), float("inf"))
        # Expand XHEAD / XKEY / ROWK / MONOK / MK macros used inside keys[]
        for m in re.finditer(r'XHEAD\("([a-z0-9_]+)"', block):
            p = m.group(1)
            out[p] = (0.0, 1.0)
            out[f"{p}_type"] = (0.0, 99.0)
        for m in re.finditer(r'ROWK\("([a-z0-9_]+)"', block):
            out[f"row_{m.group(1)}"] = (0.0, 2.0)
        for m in re.finditer(r'MONOK\("([a-z0-9_]+)"', block):
            out[f"mono_{m.group(1)}"] = (0.0, 1.0)
        return out

    keys = extract_table("static const struct { const char *key; volatile float *v; float lo, hi; uint8_t od; } keys[] = {")
    skeys = extract_table("static const struct { const char *key; volatile float *v; float lo, hi; } skeys[] = {")
    return keys, skeys


class MockPedal:
    """In-process socketpair mock simulating Open Stomp USB-CDC CLI replies."""

    def __init__(self, scale: float = 1.0):
        self.scale = scale
        self.srv_sock, self.cli_sock = socket.socketpair()
        self.master = self.srv_sock.fileno()
        self.stop = threading.Event()
        self.log: list[str] = []
        self.chain = "free eq"
        self.rev_type = 0
        self.cab_len = 0
        self.out_stereo = "0"
        self.geq = "0"
        self.drums = 0
        self.preset = 4
        self.prof_primed = False
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> MockPedal:
        self.thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self.stop.set()
        self.thread.join(timeout=2.0)
        self.srv_sock.close()
        self.cli_sock.close()

    def client_fd(self) -> int:
        return os.dup(self.cli_sock.fileno())

    def _reply(self, line: str) -> None:
        os.write(self.master, (line + "\r\n").encode("utf-8"))

    def _prof_line(self) -> str:
        # First prof after a chain change simulates a switching transient (high worst%),
        # verifying pedal_bench discards the priming reading!
        if not self.prof_primed:
            self.prof_primed = True
            return "prof worst=95.0% rest=95.0"
        base = 8.0
        parts = []
        if "amp" in self.chain:
            v = round(28.0 * self.scale, 1)
            base += v
            parts.append(f"amp={v}")
        if "cab2" in self.chain:
            v = round(14.0 * self.scale, 1)
            base += v
            parts.append(f"cab2={v}")
        if "cab" in self.chain:
            lens = {0: 16.0, 1: 11.0, 2: 7.5, 3: 5.0}
            v = round(lens.get(self.cab_len, 10.0) * self.scale, 1)
            base += v
            parts.append(f"cab={v}")
        if "rev" in self.chain:
            revs = {0: 6.0, 1: 14.0, 2: 9.0, 3: 7.0, 4: 11.0}
            v = round(revs.get(self.rev_type, 8.0) * self.scale, 1)
            base += v
            parts.append(f"rev={v}")
        if "eq" in self.chain:
            v = round(4.5 * self.scale, 1)
            base += v
            parts.append(f"eq={v}")
        rest = round(3.0 * self.scale, 1)
        worst = round(base + rest, 1)
        parts.append(f"rest={rest}")
        return f"prof worst={worst:.1f}% " + " ".join(parts)

    def _handle(self, cmd: str) -> None:
        self.log.append(cmd)
        # Emit an interleaved live status line before replies to verify status filtering.
        self._reply(
            f"t=12.345 dsp=22.5 max=30.0 ovl=0 err=0 preset={self.preset} "
            f"nam=A2_Lite ir=V30_4x12 drums={self.drums}"
        )
        if cmd == "version":
            self._reply("ok version 2.0.0-beta.2 build 198 model=2")
        elif cmd == "mods":
            free_code = 15488 if self.scale < 1.0 else 1432
            used_code = 51200 - free_code
            self._reply(f"mods sandbox=on code={used_code}/51200 ram=140000/4194304 fails=0 od=ready:Yellow_Dist,4000,1200,loads=1")
        elif cmd == "room":
            self._reply("room free=1200000 fx=65536 shell=65536 nam=32768 ir=32768")
        elif cmd == "crashlog":
            self._reply("crashlog none")
        elif cmd == "fxlist":
            self._reply("fxlist n=30 store=0/64 max=65536 format=1 abi=1 sum=12345 free=1200000 big=65536")
        elif cmd == "settings":
            self._reply(f"settings theme=0 out_stereo={self.out_stereo} geq={self.geq}")
        elif cmd == "prof":
            self._reply(self._prof_line())
        elif cmd == "kitlist":
            self._reply("kitlist cur=0 max=130944")
        elif cmd.startswith("chain "):
            arg = cmd[6:].strip()
            if arg.startswith(("free", "fixed")):
                # Firmware chain.h ignores any trailing block names on `chain free ...`!
                self._reply(f"chain {self.chain}")
            elif arg == "clear":
                self.chain = "free"
                self.prof_primed = False
                self._reply("chain free")
            else:
                self.chain = f"free {arg}"
                self.prof_primed = False
                self._reply(f"ok chain free {arg}")
        elif cmd.startswith("drums "):
            self.drums = 1 if cmd.endswith("on") else 0
            self._reply(f"ok {cmd}")
        elif cmd.startswith("preset "):
            self.preset = int(cmd.split()[1])
            self._reply(f"ok loaded {self.preset} Clean")
        elif cmd.startswith("rev_type "):
            self.rev_type = int(float(cmd.split()[1]))
            self.prof_primed = False
            self._reply("ok rev_type")
        elif cmd.startswith("cab_len "):
            self.cab_len = int(float(cmd.split()[1]))
            self.prof_primed = False
            self._reply("ok cab_len")
        elif cmd.startswith("out_stereo "):
            self.out_stereo = cmd.split()[1]
            self._reply("ok out_stereo (saved in 1 s)")
        elif cmd.startswith("geq "):
            self.geq = cmd.split()[1]
            self._reply("ok geq (saved in 1 s)")
        else:
            key = cmd.split()[0]
            self._reply(f"ok {key}")

    def _serve(self) -> None:
        buf = b""
        while not self.stop.is_set():
            r, _, _ = select.select([self.master], [], [], 0.02)
            if not r:
                continue
            try:
                chunk = os.read(self.master, 4096)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                cmd = raw.decode("utf-8", errors="replace").strip()
                if cmd:
                    self._handle(cmd)


def main() -> None:
    ok = True

    def check(label: str, cond: bool, detail: str = "") -> None:
        nonlocal ok
        if not cond:
            ok = False
        print(f"{'PASS' if cond else 'FAIL'}  {label}" + (f" ({detail})" if detail else ""))

    # 1. Non-destructive command audit + firmware key cross-check
    keys, skeys = parse_firmware_keys()
    default_scs = pb.build_scenarios(include_settings=False, with_drums=False)
    all_scs = pb.build_scenarios(include_settings=True, with_drums=True)

    bad_cmds = []
    default_skey_hits = []
    unknown_keys = []
    for sc in all_scs:
        for cmd in sc.setup + (sc.stress or []):
            head = cmd.split()[0]
            if head in FORBIDDEN_PREFIXES:
                bad_cmds.append(cmd)
            if head in ("chain", "drums"):
                continue
            if head not in keys and head not in skeys:
                unknown_keys.append(cmd)
    for sc in default_scs:
        for cmd in sc.setup + (sc.stress or []):
            head = cmd.split()[0]
            if head in skeys and head not in keys:
                default_skey_hits.append(cmd)

    bad_chain_cmds = [
        cmd for sc in all_scs for cmd in sc.setup + (sc.stress or [])
        if cmd.startswith("chain free ") or cmd.startswith("chain fixed ")
    ]
    check("no destructive flash/preset commands in scenarios", not bad_cmds, ", ".join(bad_cmds))
    check("no `chain free <blocks>` single-line commands (firmware ignores trailing blocks)", not bad_chain_cmds, ", ".join(bad_chain_cmds))
    check("default scenarios touch only in-RAM preset keys (no flash-saved skeys)", not default_skey_hits, ", ".join(default_skey_hits))
    check("every scenario CLI key exists in firmware main.c", not unknown_keys, f"{len(all_scs)} scenarios checked")

    # 2. Parser checks
    p = pb.parse_prof("prof worst=42.5% amp=25.0 cab=12.3 rest=5.2")
    check("parse_prof extracts worst and per-block values",
          p["worst_pct"] == 42.5 and p["blocks"] == {"amp": 25.0, "cab": 12.3, "rest": 5.2})
    m = pb.parse_mods("mods sandbox=on code=35712/51200 ram=140000/4194304 fails=0 od=ready:Yellow_Dist,4000,1200,loads=1")
    check("parse_mods computes free bytes and fail count",
          m["code_free"] == 15488 and m["ram_free"] == 4054304 and m["fails"] == 0)

    # 3. End-to-end mock serial benchmark + restoration + comparison
    with tempfile.TemporaryDirectory() as tmp:
        base_json = Path(tmp) / "base.json"
        cand_json = Path(tmp) / "cand.json"
        cmp_md = Path(tmp) / "cmp.md"

        with MockPedal(scale=1.0) as mock_base:
            with pb.SerialLink.from_fd(mock_base.client_fd(), "mock://base") as link:
                rep_base = pb.run_benchmark(
                    link, "stage1", all_scs, windows=2, window_s=0.0, settle_s=0.0
                )
            base_json.write_text(json.dumps(rep_base))
            check("mock run restores preset, settings, and turns drums off",
                  mock_base.preset == 4 and mock_base.out_stereo == "0" and mock_base.geq == "0" and mock_base.drums == 0,
                  f"preset={mock_base.preset}, stereo={mock_base.out_stereo}, geq={mock_base.geq}, drums={mock_base.drums}")
            check("priming prof discards transient switching spike (95.0%)",
                  rep_base["scenarios"]["cab_4096"]["prof_worst_max_pct"] < 50.0,
                  f"cab_4096 max={rep_base['scenarios']['cab_4096']['prof_worst_max_pct']}%")
            check("all scenarios execute with zero command errors",
                  all(not sc["errors"] for sc in rep_base["scenarios"].values()),
                  f"{len(rep_base['scenarios'])} scenarios")

        with MockPedal(scale=0.65) as mock_cand:
            with pb.SerialLink.from_fd(mock_cand.client_fd(), "mock://cand") as link:
                rep_cand = pb.run_benchmark(
                    link, "stage2", all_scs, windows=2, window_s=0.0, settle_s=0.0
                )
            cand_json.write_text(json.dumps(rep_cand))

        rc = pb.main(["compare", str(base_json), str(cand_json), "--md", str(cmp_md)])
        md_text = cmp_md.read_text()
        check("compare CLI generates Markdown deltas and mods headroom",
              rc == 0 and "`cab_4096`" in md_text and "+14056 B" in md_text and "Hardware Comparison" in md_text)

        # 4. Mid-run exception still restores preset, settings, and turns drums off
        with MockPedal(scale=1.0) as mock_abort:
            def boom(_sec: float) -> None:
                raise RuntimeError("simulated abort")

            aborted = False
            with pb.SerialLink.from_fd(mock_abort.client_fd(), "mock://abort") as link:
                try:
                    pb.run_benchmark(
                        link, "abort", [s for s in all_scs if s.requires_settings or s.requires_drums],
                        windows=1, window_s=0.0, settle_s=0.0, sleep_fn=boom,
                    )
                except RuntimeError:
                    aborted = True
            check("mid-run abort still restores preset, settings, and drums off",
                  aborted and mock_abort.preset == 4 and mock_abort.out_stereo == "0"
                  and mock_abort.geq == "0" and mock_abort.drums == 0)

    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
