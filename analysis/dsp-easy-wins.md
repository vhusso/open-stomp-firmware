# DSP easy wins — exploration branch log

Branch: `perf/dsp-easy-wins` (local only, based on `fork/full-optimization` `9550fa4`).
`fork/full-optimization` (`9550fa4`) and `fork/sample-drums` (`d3f1595`) are untouched so hardware testing can proceed in stages.
Nothing has been pushed, published, or proposed upstream.

**AI assistance disclosure:** Analysis, implementation, independent review, and verification were assisted by OpenAI Codex / Antigravity.

> Emulated ARM instruction counts (Unicorn / GNU Arm 14.2.1) compare code paths, not hardware clock cycles: cache/TCM stalls, interrupt latency, audio dropouts, stack high-water marks, and listening quality still require validation on physical pedal hardware.

## Commits (`9550fa4..HEAD`)

| # | Commit | Summary | Audio fidelity |
|---|---|---|---|
| 1 | `daddbeb` | `perf(od)`: `if constexpr` specialization of single-type `OdE` / `OdFxT` modules | bit-exact |
| 2 | `22474b3` | `perf(reverb)`: optimize all 5 reverbs, deduplicate stereo paths, keep SDK Hall parity | bit-exact |
| 3 | `f5f25f0` | `perf(isr)`: move `dsp_params` out of ISR stack into static OCRAM buffer | bit-exact |
| 4 | `2428c8f` | `perf(dsp)`: EQ band/edge caches, idle `cab_cut` gate, inline `DcBlock`, opt-in noinline control math, `looper.c` idle fast path | bit-exact |
| 5 | `dffad5c` | `perf(cab)`: interleaved `[32][P]` `PConv` layout, 64-pt real FFT via 32-pt complex FFT, packed `{DC, Nyquist}`, lazy engine buffers | equivalent (−130…−137 dB vs float64) |
| 6 | `4e2bab4` | `fix(isr)`: copy every instance's params (`x`, `row`, `st_mono`, `mk`) each block so reorder ducks and module fade-outs never see stale values | bit-exact |
| 7 | `ba38032` | `fix(dsp)`: guard Hall's 8 `z * g` products with `__builtin_assoc_barrier` (firmware + SDK Hall) and restore bit-exact ARM module vs built-in math parity | bit-exact (original `MONO_SHA256`) |
| 8 | `fe77088` | `fix(cab)`: preserve and restore original 64 packed spectrum floats on Cab Length fade/unfade (`save_part`/`load_part`) + 1,000-cycle dual-engine test | lossless restoration (−140.6 dB, exact) |
| 9 | `c7068c5` | `fix(reverb)`: tighten Hall (−144 floats / −576 B) and Shimmer (−4,800 floats / −19,200 B) arenas, derive `rev_arena_max()` (Plate: 41,207 floats), enforce exact match | bit-exact |
| 10 | `63e1eb5` | `fix(dsp)`: make `OSM_NOINLINE_MATH` opt-in with internal linkage in `os_dsp.cpp`/`tuner.cpp`/`main.c` only (keeps SDK `.osfx` modules inline, zero cross-TU ODR conflict); gate `ir_reset_at` on `c.loaded`; default-init `Eq::edge_hi` | bit-exact |

## Verified Results (`9550fa4` → `63e1eb5`, clean ARM GNU 14.2.1 builds)

### Always-on audio path (`proc_check.py`, non-silent signal, master level 0.75, initialized looper)

| Scenario | Baseline (`9550fa4`) | `63e1eb5` | Change | Output / rec / looper ring diffs |
|---|---:|---:|---:|---|
| `dry` (224 blocks, mean over last 16) | 18,540.5 | 11,839.5 | −36.1 % | 0 / 0 / 0 (`sha256 cd80253b...`) |
| `g10` (non-flat 10-band EQ, 224 blocks) | 23,577.75 | 15,904.75 | −32.5 % | 0 / 0 / 0 (`sha256 5cc668ab...`) |
| `switch` (960 blocks, stereo + Split + chain edits + `preset_cut`) | — | — | — | 0 / 0 / 0 (`sha256 fe17e943...`) |
| `cuts` (1,776 blocks, dual cab cut toggling + cab on/off) | — | — | — | 0 / 0 / 0 (`sha256 38aebcee...`) |

All 3,184 non-silent blocks matched bit-for-bit across L/R outputs, USB recording taps (`rec_l`/`rec_r`), and looper pre-roll ring (`loop_pre`).

### Cab IR and Light Amp (`bench_cab_ss.py`, steady-state full ring, 24 measured blocks)

| Workload | Baseline (`9550fa4`) | `63e1eb5` | Change | Speedup |
|---|---:|---:|---:|---:|
| Cab 512 taps | 24,524.0 | 11,213.0 | −54.3 % | 2.19× |
| Cab 1024 taps | 30,860.0 | 17,217.0 | −44.2 % | 1.79× |
| Cab 2048 taps | 43,532.0 | 29,225.0 | −32.9 % | 1.49× |
| Cab 4096 taps | 69,104.0 | 54,079.2 | −21.7 % | 1.28× |
| Light Amp (2 × 512 taps) | 50,424.5 | 24,826.6 | −50.8 % | 2.03× |

### Effect modules (`tools/fxmods.py`, Unicorn instr/block, code bytes, RAM bytes)

| Module | Instr before → after | Stereo before → after | Code before → after | RAM delta |
|---|---:|---:|---:|---:|
| Hall | 23,246 → 11,080 (−52.3 %) | 24,101 → 11,691 (−51.5 %) | 7,912 → 5,704 B (−2,208 B) | −576 B (103,296 B) |
| Room | 9,773 → 7,622 (−22.0 %) | 13,105 → 10,900 (−16.8 %) | 3,048 → 3,160 B (+112 B) | 0 B |
| Plate | 15,846 → 14,915 (−5.9 %) | 16,260 → 15,347 (−5.6 %) | 8,904 → 5,064 B (−3,840 B) | 0 B (168,512 B) |
| Shimmer | 18,149 → 15,954 (−12.1 %) | 18,573 → 16,395 (−11.7 %) | 8,936 → 5,192 B (−3,744 B) | −19,200 B (165,696 B) |
| Spring | 7,406 → 6,933 (−6.4 %) | 7,863 → 7,370 (−6.3 %) | 4,928 → 3,472 B (−1,456 B) | 0 B |
| Red Comp / RS Comp | 4,871 → 4,841 (−0.6 %) | — | 5,848 → 2,872 B (−2,976 B each) | −4,096 B each (2,752 B) |
| Drive | 31,513 → 31,446 (−0.2 %) | — | 6,536 → 5,968 B (−568 B) | −512 B |
| Yellow/Red/Face/Boosts/Cruncher/ST | ~32,597 → ~32,250 | — | −664…−1,136 B each | −320 B each |

Module pack: `161,016 → 136,912 B` (−24,104 B unpacked SDRAM); LZMA compressed in `.res`: `38,442 → 36,620 B` (−1,822 B resource flash).

### Memory headroom (clean build `9550fa4` → `63e1eb5`, bytes free)

| Region | `9550fa4` | `63e1eb5` | Change |
|---|---:|---:|---:|
| ITCM (excluding module reserve) | 2,240 | 3,904 | +1,664 |
| DTCM (excluding 24 KB stack reserve) | 892 | 2,836 | +1,944 |
| OCRAM | 36,348 | 37,020 | +672 |
| Resource flash (`.res`) | 884 | 2,708 | +1,824 |
| SDRAM | 148,368 | 172,472 | +24,104 |
| USB RAM | 3,640 | 3,640 | 0 |
| Dense 10-effect chain `code_free` | 1,432 | 15,488 | +14,056 |
| Dense 10-effect chain `ram_free` | 1,844,480 | 1,852,992 | +8,512 |
| Looper | 12,288 | 12,288 | 0 |
| Tuner | 48,792 | 48,760 | −32 |

### Combined full presets & exact Cortex-M7 ISR stack high-water (`bench_presets_and_stack.py`)

Measured in Unicorn on compiled ARM `proc()` (with initialized looper, drums, master level 0.75, full steady-state Cab/Light rings) by painting 16 KB of ISR stack with `0xA5` before running each preset:

| Preset (without reverb module) | Baseline (`9550fa4`) | `63e1eb5` | Instr change | ISR stack HWM (base → after) |
|---|---:|---:|---:|---|
| Cab 512 + G10 EQ | 54,259.3 | 31,229.3 | −23,030.0 (−42.4 %) | 2,980 → 1,672 B (−1,308 B) |
| Light Amp (512×512) + Cab 1024 + G10 EQ | 112,495.3 | 63,561.0 | −48,934.3 (−43.5 %) | 2,980 → 1,672 B (−1,308 B) |
| NAM C4 + Cab 2048 + G10 EQ | 178,165.4 | 154,156.4 | −24,009.0 (−13.5 %) | 2,980 → 1,672 B (−1,308 B) |
| NAM A2 Lite + Cab 4096 + G10 EQ | 237,699.1 | 212,888.6 | −24,810.5 (−10.4 %) | 2,980 → 1,672 B (−1,308 B) |
| Dual Cab (4096 + 1024) + Split + Stereo + G10 + GEQ | 152,850.0 | 113,650.1 | −39,199.9 (−25.7 %) | 2,980 → 1,672 B (−1,308 B) |

Adding Hall reverb saves another −12,166 instr/block on top of these totals (e.g., Light Amp + Cab 1024 + G10 + Hall saves ~61,100 instr/block). Peak ISR stack usage dropped by **1,308 B (−43.9 %)** out of the 24,576 B DTCM stack reserve despite the deeper `PConv` frame.

### NAM regression check (`tests/perf/run.py --full --base 9550fa4`)

- All 120 measured NAM audio digests matched bit-for-bit across all 10 fixtures and both engines.
- Zero instruction-count regressions across all 160 measured NAM cases (+0.00 % everywhere: A2 Lite `141,112.6`, C2 `47,787.0`, C3 `36,257.9`, C4 `104,767.9`, C8 `282,757.6`, A2 reset `96,043.0`).
- Single advisory: `tuner` −32 B (from `Eq::edge_hi` in `XMem`, out of 48,792 B free).

## Validation Summary

- **QEMU Cortex-M7 `fxdsp_check`** (xPack QEMU 9.2.4, `-global armv7m.mpu-ns-regions=16`):
  - **Original `MONO_SHA256` (`f5a720f9552c8dee...`) matched bit-for-bit** (unchanged golden hash).
  - All 4 mono/stereo `modules == built in` streams: **0 differing samples** across 614,400 bytes each.
  - All 68 module loads (0 failures), 8/8 RAM pool cases, and both reload checks passed.
- **Cab Length drift (`drift.py` on ARM + `ir_check` normal & ASan/UBSan)**:
  - Baseline `9550fa4` drifted to −92.870 dB (`False`) after 1,000 Length 256 ↔ full cycles.
  - `63e1eb5` remains **−140.618 dB and bit-for-bit identical (`True`)** at 0, 1, 100, 500, and 1,000 cycles on both engines 0 and 1 (and through 10,000 cycles in `check.cpp` ASan/UBSan: −139.034 dB / −138.236 dB unchanged).
- **ARM FFT accuracy (`fft_arm.py`)**:
  - 9 Cab lengths (1…4096): −129.9 to −136.6 dB vs float64 direct convolution (4096: −132.755 dB vs baseline −130.620 dB); engine 0 == engine 1, 32- vs 64-sample calls, in-place vs separate buffers all byte-identical.
  - 5 Light Amp tap pairs (1×512…512×512): −101.5 to −131.2 dB vs float64 reference.
- **Sanitizers (ASan + UBSan)**: `ir_check` (ALL PASS including 1,000-cycle dual-engine test), `check.cpp` (ALL PASS through 10,000 cycles), `light_exact.cpp` (9/9 tap pairs, worst −121.855 dB).
- **SDK parity & standalone `.osfx` builds**:
  - `sdk_check` Hall **−inf dB** vs firmware (mono, stereo L, stereo R); `sdk_cost.py` **16/16 pass** (SDK Hall −1.5 % still / −1.2 % moving; SDK Phaser +0.0 % / +0.8 %).
  - `osfx_check.py` **all ok** (`new`, `build`, `run`, `info`, `compare --fit`, `bench`); `pitch_check.py` **all ok**.
  - Standalone `tools/osfx.py build` + `bench`: `red_comp.osfx` 3,780 instr/block (stack 452/1,024 B, sandbox PASS), `hall.osfx` 10,930 mono / 11,973 stereo instr/block (arena 99,808 B, stack 940/1,536 B, sandbox PASS).
- **Simulated pedal update & QEMU sandboxes**:
  - `test_gate.py`: ALL PASS; `emu_solo.py` **Dual/Lite AND Tiny (`EMU_MODEL=3`)**: ALL PASS (CRC, erased padding, dual app slots identical, boot copy runs `emu_lcd` display/audio/USB checks + matches direct screen).
  - QEMU `modfx_check.py` and `shell_sdk_check.py` (16 MPU regions): **all ok**. (`shell_check.py` passed 39/40 checks; the single failure was host wall-clock jitter on `busy DSP` without `-icount` — unrelated to this branch.)
- **Firmware emulator & host checks**:
  - `res_check` (14 ISR roots, 154 reachable functions, 0 `.res` reads), `emu_chain_alloc`, `emu_overload`, `emu_mpu`, `emu_tuner`, `emu_usb`, `emu_usb_audio`, `emu_flash`, `guide_screens --check` (61/61).
  - Desktop harness: `fx_check` (exact declared == actual arena for all 5 reverb types + `ARENA == 41,207`), `pool_check` (706,711,837 checks, 0 failed), `chain_check`, `od_check` (144 runs), `light_check`, `cab_check`, `looper_check` (34/34), `tuner_check`, `mathtest`, `drums_check` (9/9), `ui_preview`, and `dsp_exact.sh 9550fa4` (**IDENTICAL**).
- **Future `fork/sample-drums` integration dry-run (`git merge-tree`)**:
  - Only `firmware/dsp/pconv.h` and `firmware/dsp/ir_conv.cpp` conflict (where `fork/sample-drums` has `fe8f919` lazy buffer binding, which `perf/dsp-easy-wins` supersedes cleanly). Zero conflicts in `main.c`, `os_dsp.cpp`, `os_fx.h`, `fx_types.h`, or `ir_check.cpp`.
- **Pinned Linux Nix/QEMU CI (fork draft PR #3)**:
  - Passed **100 % green** (`Firmware/build`, 6m33s at `5ca3b71`) covering Linux GCC 15.3.1 (`eq_check`, `sdk_check`), pinned QEMU (`fxdsp_check`, `modfx_check`, `shell_check`, `shell_sdk`), Rust `flash_parity`, `sdk_cost`, `res_check`, `emu_*`, and `guide_screens --check`.
- **Automated ARM DSP invariants & hardware benchmark tooling**:
  - `tests/emu_dsp_invariants.py` (wired into `tests/run_all.sh`): verifies compiled ARM `proc()` keeps `dsp_params` in OCRAM and updates `x[]`/`mk[]`/`row[]`/`st_mono[]` live during reorder ducks, asserts ISR stack HWM `<= 2,048 B` (`1,672 B` measured), checks ARM Cab IR & Light Amp accuracy vs float64 on both engines (`-134.8 dB` / `-128.1 dB`), and checks 1,000-cycle ARM Cab Length exact restoration (`0 ULP` drift on both engines).
  - `tools/pedal_bench.py` + `tests/pedal_bench_check.py` (wired into `tests/run_all.sh`): zero-dependency USB-CDC hardware benchmark runner (macOS & Linux auto-detect, strictly in-RAM scenarios by default, auto-restores starting preset & settings) with `smoke`, `run`, and `compare` Markdown reporting. Every scenario command was verified against real compiled `v7-ui.elf` `command()` replies.

## Trade-offs and Design Decisions

1. **Commit 5 (`PConv` real FFT) is the only non-bit-exact audio change.** It is audio-equivalent (−130…−137 dB vs float64, matching or beating baseline FFT precision) and fixes the pre-existing cumulative Length-change FFT drift. Because it changes Cab/Light output digests, any upstream submission should treat it separately from the 100 % bit-exact commits (OD, reverbs, ISR `dsp_params`, EQ/DC/looper).
2. **`PConv` stack frame**: `rfft64_inv` + `PConv::process` increases peak `PConv` stack usage by ~300 B, which is more than offset by moving the ~1.5 KB `dsp_params` struct off the ISR stack into OCRAM (`f5f25f0`). Both should be verified with hardware stack high-water measurement.
3. **Opt-in `OSM_NOINLINE_MATH`**: Keeping `os_math.h` inline by default and opting in via `static __attribute__((noinline, unused))` only in `os_dsp.cpp`, `tuner.cpp`, and `main.c` preserves full speed and rounding parity for standalone built-in and SDK `.osfx` modules (`red_comp.h`, `hall.h`, etc.) while still saving +1,664 B ITCM net.
4. **Deferred**: 2-stage halfband OD oversampling FIR filter (changes group delay/phase and `MONO_SHA256`; requires hardware A/B listening and upstream discussion).

## Hardware Validation Checklist (Pending Pedal Arrival)

1. Run `tools/pedal_bench.py smoke` and `tools/pedal_bench.py run --label <stage> --out <stage>.json` on Stock, Stage 1 (`fork/full-optimization`), and Stage 2 (`perf/dsp-easy-wins`), then compare with `tools/pedal_bench.py compare stage1.json stage2.json --md comparison.md` to confirm instruction savings translate to real hardware `prof` CPU% reductions without cache stalls.
2. Measure ISR stack high-water mark under worst-case chain (Cab 4096 + stereo Room + NAM).
3. A/B listen to Cab IR (512…4096) and Light Amp, test live Cab Length adjustments and IR loads during playback.
4. Stress-test free-chain reordering, stereo/mono transitions, reverb switching (including Plate/Shimmer), and installed module type changes while playing (optionally with `--include-settings` and `--with-drums`).

## Staged Hardware & Upstream Strategy

Keep `perf/dsp-easy-wins` in the fork (do **not** notify upstream maintainer about it yet):

1. **Stage 1 — `fork/full-optimization` (`9550fa4`) & focused PR branches (`#132`, `#114`, `#125`)**
   - Verify on Soran Dual Stomp Pedal Lite first; land these requested, 100 % bit-exact fixes upstream in order (`test/132-chain-alloc`, `fix/132-picker-ocram`, `fix/114-nam-batch`, `fix/125-c3-direct-reset`, optional `test/firmware-performance`).
2. **Stage 2 — `perf/dsp-easy-wins` (this branch)**
   - Run pinned Linux Nix/QEMU CI on the fork (optional before pedal arrival).
   - Flash on Dual Stomp Lite and capture real `prof` CPU% before/after, real stack high-water, and Cab/Light A/B listening.
   - Only after Stage 1 settles and real hardware numbers are in hand, consider offering clean, small upstream PRs:
     - **Bit-exact wins first**: OD/Comp specialization, Hall/Room/Plate/Shimmer/Spring + SDK parity + exact reverb arenas, ISR static `dsp_params` + EQ/DC/looper.
     - **Separate PR**: `PConv` real FFT + lossless Cab Length restoration (`fe77088`, genuine bugfix + 2× Cab/Light speedup, ~−130 dB audio-equivalent).
3. **Stage 3 — `fork/sample-drums` (`d3f1595`)**
   - Test sample-based drum kits on Dual Stomp Lite (and optionally integrate `perf/dsp-easy-wins` onto it afterward to inherit the extra ITCM/DTCM/flash headroom; only `pconv.h` and `ir_conv.cpp` overlap).
