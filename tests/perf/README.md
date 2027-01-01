# Firmware performance checks

From the repository root, compare two **commits** with a single command. Use the base commit of the proposed change
in place of `origin/main` when needed. The candidate defaults to HEAD. Local edits are excluded.

```sh
nix develop ./firmware -c python3 -I tests/perf/run.py --base origin/main --output firmware/build-perf
```

This uses the project's x86_64 Linux shell, the default v7-ui build and the pinned model from
[tests/test_nam.sh](../test_nam.sh). It needs Git history for both revisions and network access on the first
model download. Use trusted sources because the command builds both revisions. A local `OS_TEST_NAM` override
must point to a compatible 23-layer C3 model. The hash of the converted model is part of the comparison.

- Smoke mode measures 32-frame calls for both engines on C2, C3, C4, C8 and A2 Lite. It times initial load,
  reload and reset on both engines for the synthetic models. To save time it counts only engine 0 load and
  reset for A2. Both engines still run all the audio checks.
- Add `--full` for five more models, 1, 7, 32 and 64 frames, longer streams and all setup measurements.
  `--jobs 2` limits make and the fixture worker pool. The default is up to four workers.
- Use a new output directory each time. The runner writes `baseline.json`, `candidate.json`, `comparison.json`
  and `comparison.md`. A run without a baseline writes only `candidate.json`. To reuse that measurement,
  pass `--reference path/to/candidate.json` instead of `--base`. Saved references are never updated.

Compare saved runs or exercise the failure checks without recompiling.

```sh
python3 -I tests/perf/compare.py firmware/build-perf/baseline.json firmware/build-perf/candidate.json --output firmware/build-diff
nix develop ./firmware -c python3 -I tests/perf/test_policy.py firmware/build-perf/baseline.json
```

## Reading a comparison

Instruction counts are the number of Unicorn code callbacks during one call on the Cortex-M7 emulator.
The first 32 frames measure startup. A separate stream warms up for at least one receptive field before
each steady series. JSON retains every observation. The mean and largest observed value use two blocks in
smoke and eight in full. Different ring positions cost different amounts. These samples cannot bound worst-case
cycles, cache stalls, interrupt latency or dropouts.

The NAM tests link the release build's own `dsp/nam_a2.o` with the firmware's minimal C library so the public
clear and receptive-field functions remain callable. No test code enters the release image. Cold load starts
with a new emulated engine. A warm reload replaces a played model. Both include the internal reset. The
standalone dirty reset is measured separately. Never add reset to the load total. None of these operations
includes flash reads, UI work, loading other blocks or the preset hold.

The runner checks a known Thumb instruction sequence before measuring. It flushes Unicorn's translation cache
when changing hooks and uses a wall timeout [to avoid stale IT state](../thumb_it.py). It compares timed
audio against an uncounted replay and checks the first output, streaming across ring wrap, in-place and
irregular partitions, direct reset against explicit silent prewarm, A → B → A switching and engine isolation.
Silence, an impulse, a 997 Hz sine and seeded noise form the stream. Every measured output must be finite.
A flat response to the whole varying stream fails. The current optimizations preserve arithmetic order, so
the tolerance is zero. Cross-build checks compare SHA-256 digests of the little-endian float bytes.

[Memory checks](memory.py) inspect the linked app. They account for the ITCM load image of initialized data
and its DTCM runtime storage, section and load-segment overlap, and USB endpoint placement. The reported
ITCM and DTCM margins exclude 48 KiB of effect code and 24 KiB of stack. Stack capacity says nothing about
peak use. USB is the remainder of an 8 KiB DMA window shared with OCRAM. Do not add these figures.
The application SDRAM, tuner, effect RAM and looper have separate address ranges. The ten-effect test
uses the real allocator with empty external flash and successful module startup stubbed. All ten slots
must remain ready. Section totals are authoritative. Symbol deltas group identical names within a section,
and aliases can overlap.

A bad layout, failed chain, non-finite or different audio, incomplete comparison or incompatible baseline
fails the command. An increase in mean or peak instructions or a decline in headroom is advisory. Independent
smoke runs reproduced all 56 counts exactly, so the defaults report every increase. Set `--warn-percent 1`
and `--warn-bytes 64` to highlight only changes beyond those margins. Neither flag relaxes correctness or
memory limits. The JSON comparison includes all deltas regardless of thresholds.

Both revisions use the same test code, converted models and host environment. A comparison rejects changes
in compiler and linker versions, flags, Makefile, measurement scripts, Python packages, workload or sample
count. Even a comment-only Makefile change requires review. Regenerate a separate reference from the original
source with the same runner when the test method changes. Check the source IDs and patch hashes before
interpreting the result. See the [build 198 example](build-198.md).

## Extending the suite

For another NAM shape, add a named `_model` to `models()` in [nam.py](nam.py). Keep the fixture within the
smaller engine's arena. Use full mode first and compare against an unchanged revision before trying a patch.
For another DSP block, start with its existing harness signals and public C entry points. Reuse
[Machine](arm.py) and the raw per-call counts and output digests. Give the new workload its own measurement
function and comparison tests. Review the schema and compatibility checks before mixing result versions.

## CI and hardware

The [optional workflow](../../.github/workflows/performance.yml) runs manually on the selected candidate ref,
keeps read-only permissions and saves the reports. For PR checks, use the PR base SHA as baseline, fetch
both commits and run smoke in the same pinned shell. Keep full mode for substantial DSP changes. Inspect
timings on the hosted runner before making the job mandatory.

For changes intended for a pedal, follow the [project's testing instructions](../../CONTRIBUTING.md#trying-your-build-on-a-pedal).

- Record the pedal, build, model, levels, chain, sample rate, block size and overload settings on both runs.
- Check both amps, confirm the native model stays active and record worst DSP load and late blocks.
- Measure the audio gap from the same switch event to the first valid output. Check clicks and dropouts
  across cold start, preset switches, repeated model changes and resume.
- Check stack high-water usage and the dense chain under simultaneous USB playback, recording, MIDI,
  editor and BLE activity. Exercise both pickers and saved presets.

OpenAI Codex assisted with analysis, implementation, benchmarking, tests, review and documentation.
