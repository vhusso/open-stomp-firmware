# Reproducing the build 198 comparison

The reference is [upstream build 198](https://github.com/JackMechem/open-stomp-firmware/commit/cd9f2e895a8ffea40b51cf2b8db702306ac29079).
For the comparison, use [the research files](https://github.com/vhusso/open-stomp-firmware/tree/f25cb6ca7f53418cdd408f892fe6163ccb2710ed)
from the fork. The procedure needs that Git object locally. The patches apply only inside a temporary build tree.
Patch 05 changes unrelated emulator tests. Patch 06 moves USB state and needs separate hardware validation.

Run the following from the root of the fork with the suite checked out. Leave `OS_TEST_NAM` unset for the pinned fixture.

```bash
ref=cd9f2e895a8ffea40b51cf2b8db702306ac29079
study=f25cb6ca7f53418cdd408f892fe6163ccb2710ed
work=$(mktemp -d)
git archive "$study" memory-review nam-114 | tar -xf - -C "$work"
nix develop ./firmware -c python3 -I tests/perf/run.py --full --base "$ref" --rev "$ref" \
    --patch "$work"/memory-review/0[123478]-*.patch --output firmware/build-review
```

The measured host was Apple silicon with Arm GNU 14.2.Rel1, Python 3.12.16, Unicorn 2.1.4 and pyelftools 0.33.
This is a reproducible reference revision and procedure. Generate the paired JSON files together on your
toolchain. Compiler versions can change code layout and the effect chain's ability to fit.

## Observations

Full mode compared 120 output digests across ten fixtures and both engines. All matched. Selected mean
Unicorn instruction counts for engine 0 follow. The process rows use eight 32-frame calls after warm-up.

| Operation | Stock | 01–04 + 07–08 | Change |
|---|---:|---:|---:|
| C2 | 96,571 | 64,433 | −33.28% |
| C3 | 36,258 | 36,234 | −0.07% |
| C4 | 194,281 | 124,383 | −35.98% |
| C8 | 512,866 | 304,216 | −40.68% |
| A2 Lite | 141,113 | 140,954 | −0.11% |
| A2 Lite cold load including reset | 28,394,692 | 107,035 | −99.62% |
| A2 Lite reset | 28,385,702 | 96,108 | −99.66% |

For [#114](https://github.com/JackMechem/open-stomp-firmware/issues/114), replaying the earlier `nam-114/bench.py`
workload with the pre-#112 source at `13793f7` and the build 198 NAM object reproduced the regression. C2 went
from 33,994 to 96,575 instructions, C4 from 67,786 to 194,286 and C8 from 286,078 to 512,872. A2 dropped
from 174,961 to 141,138. These synthetic C8 results are specific to these model dimensions. The older study
used two warm-up blocks and repeated input, so its counts differ slightly from the table. The batching
prototype recovers only part of the losses.

Full mode also detected increases. The single-layer C3 model rose from 4,136 to 4,173 instructions per
32 frames. The negative-slope C3 model added 27. Both increases reproduced with 01–04 alone. The batching
patch alone matched stock on both. The core changes altered GCC inlining of C3 processing into
`nam_process_at`. The largest mean increase was 1.30% on engine 1 for the single-layer C3 one-frame call.

For [#125](https://github.com/JackMechem/open-stomp-firmware/issues/125), the pinned model needs 6,347
silent samples to initialize. Direct initialization matched the continuation after explicit prewarm.
The measurement covers the engine only. A complete preset change also pauses audio around model and IR
selection, flash access and other work.

For [#132](https://github.com/JackMechem/open-stomp-firmware/issues/132), these are bytes remaining after
reserves. The chain uses the same ten effects in each build.

| Build | ITCM | DTCM | OCRAM | Resource flash | Effect code after chain |
|---|---:|---:|---:|---:|---:|
| Stock | 1,024 | 108 | 37,156 | 804 | 216 |
| 01–04 | 3,712 | 892 | 36,348 | 884 | 2,904 |
| 01–04 + 07–08 | 2,816 | 892 | 36,348 | 884 | 2,008 |
| Batching alone | 448 | 108 | 37,156 | 804 | Spring failed |

To reproduce the last row, run the following in the same shell. Expect a nonzero exit at slot 10.
The link succeeds because the 48 KiB minimum still fits. Allocation fails before DSP measurements.

```bash
nix develop ./firmware -c python3 -I tests/perf/run.py --rev "$ref" \
    --patch "$work/nam-114/nam-114.patch" --output firmware/build-batch-only
```

The local two-build comparison took about 3.6 minutes in smoke mode and 4.7 minutes in full mode.
Each fresh build took about 83 seconds. Measurements took 36 and 15 seconds for stock and prototype smoke,
95 and 21 seconds for full. Allow extra time for the CI runner and Nix setup. No hosted job or pedal was used.

OpenAI Codex assisted with the experiments, implementation, review and write-up.
