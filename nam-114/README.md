# Open Stomp #114 · ARM instruction study

Prototype against JackMechem/open-stomp-firmware build 190. OpenAI Codex assisted with the source analysis, development, benchmarking and tests. GPL-3.0-only. No on-pedal tests.

## Decision

Try nam-114.patch on a development pedal before considering a merge. It shares convolution weights across four consecutive frames, uses an unrolled residual dot product for widths 2, 4 and 8, skips the unused last residual, and builds the affected helpers at O2 on GCC. The existing scalar tail handles short blocks. It does not change the C=3 processing path. This patch is independent of the reset proposal in issue #125.

Mean Unicorn instruction callbacks per 32-frame block, rounded. Lower is better.

| Fixture | Before #112 | Build 190 | O3 alone | Candidate | Saved vs 190 |
|---|---:|---:|---:|---:|---:|
| C2 | 33,994 | 96,575 | 82,047 | 64,425 | 33.3% |
| C4 | 67,786 | 194,286 | 167,855 | 124,375 | 36.0% |
| C8 | 286,078 | 512,872 | 439,002 | 304,210 | 40.7% |
| C3 | 49,751 | 36,164 | 36,164 | 36,164 | 0% |
| Pinned A2 Lite | 174,961 | 141,138 | 141,138 | 141,138 | 0% |

The regression remains partly unresolved. #112 replaced batched compile-time specialization with a shared scalar loop on these widths. O3 alone recovers only 14–15%. Restoring compile-time widths across the whole loop gave much lower instruction counts but failed the application linker's module reserve assertion. The compact variant keeps 49,920 bytes of ITCM for modules, down from 50,496. Only 768 bytes above the 49,152 minimum remain. Static stack space is unchanged at 24,712 bytes. Actual stack high-water usage is unmeasured.

## Method and limitations

GCC arm-none-eabi 14.2.1, Thumb Cortex-M7 hard float, Unicorn 2.1.4 and pyelftools 0.33. Same toolchain and current header for all isolated source variants. Engine 0, repeated deterministic 32-frame input, two uncounted blocks followed by eight measured blocks. UC_HOOK_CODE measures emulated instructions, not CPU cycles. Cache stalls, memory placement, other blocks and interrupt timing need hardware. Numeric fixtures use eight layers, kernel 3, dilations 1 through 128 and a 16-tap head. The real fixture uses the repo's pinned A2 file converted to its 23-layer Lite submodel. The small C8 fixture says nothing about full A2 fitting the pedal.

averaged.txt gives variant, width or fixture, mean, minimum, maximum and output SHA-256 prefix. All ten output blocks were compared byte for byte. verify.py separately checks in-place streaming on both engines, 20 model shapes, 17 block lengths from 1 to 513, 47,160 output samples across 680 comparisons. Assertions must be enabled. These are bounded tests, not a proof for every capture.

## Reproduce

From the extracted folder on Linux with Git, patch, Python, the packages above and arm-none-eabi GCC with newlib, run the following. Use a disposable checkout. The script downloads the pinned test model via the project helper.

```sh
git clone https://github.com/JackMechem/open-stomp-firmware.git upstream
git -C upstream checkout 6b8506d48679b84465eb9455ce2a7bbe272fb6eb
bash reproduce.sh upstream
```

For the application link check, use the project's build environment. Compare the symbols before and after applying the patch.

```sh
cd upstream
make -C firmware build/v7-ui.elf
arm-none-eabi-nm firmware/build/v7-ui.elf | grep -E 'modcode|stack_top|bss_end'
git apply ../nam-114.patch
make -C firmware build/v7-ui.elf
arm-none-eabi-nm firmware/build/v7-ui.elf | grep -E 'modcode|stack_top|bss_end'
python3 tests/res_check.py firmware/build/v7-ui.elf
make -C firmware/harness build/chain_check
(cd firmware/harness && ./build/chain_check)
```

The application link, resource check and desktop chain_check passed here. Full CI is pending. On hardware, compare identical native captures on both amps with fixed gain and sample rate. Confirm the overload guard has not substituted a filter. Record worst DSP load and late or overloaded blocks for each width and the C3 control. At 48 kHz each 32-frame block has 666.7 microseconds. Check for clicks and dropouts. Keep the guard settings unchanged.
