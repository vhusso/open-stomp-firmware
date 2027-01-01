# Open Stomp memory headroom • build 198

Target [JackMechem/open-stomp-firmware](https://github.com/JackMechem/open-stomp-firmware/tree/cd9f2e895a8ffea40b51cf2b8db702306ac29079), commit cd9f2e895a8ffea40b51cf2b8db702306ac29079. Local GPL-3.0-only proposal. OpenAI Codex assisted with analysis, development and testing. No flashable images are included.

## What to review first

Start with patches 01–04. They preserve the USB memory layout and gain 2,688 bytes of code space and 784 bytes of fast data space. Treat 06 as a separate experiment until tested with a pedal and USB host under load. Patches 07 and 08 are optional DSP work already included in the earlier series. Start with an unmodified checkout to avoid applying changes twice.

| Patches | Purpose |
|---|---|
| 01–02 | Share NAM setup, initialize engines statically, optimize infrequent code for size and check arena limits once. |
| 03 | Give the four model pickers independent zero-initialized scratch tables in OCRAM. Their initialized structs previously embedded 808 bytes of empty arrays in the app image. |
| 04 | Share repeated conversions between floating-point settings and integers or flags. This adds small calls to the main loop. |
| 05 | Move test scratch space beyond the app's 256 KiB OCRAM into the emulator-only mapping and accept both GCC spellings of the AmpLearn symbol. No firmware changes. |
| 06 | Relocate CPU-only TinyUSB class state and audio FIFOs to OCRAM. Hardware endpoint buffers remain in the original uncached DMA region. Verify the four input section names in the map after any TinyUSB or toolchain update. |
| 07–08 | Optional four-frame processing for 2/4/8 channels (#114), then direct C3 silent initialization (#125) and its regression test. |

## Application memory

All quantities are bytes measured from linked v7-ui ELFs with ARM GNU 14.2.1. The measurements are specific to this toolchain, default UI and revision. ITCM is space beyond the required 49,152-byte effect code reserve. DTCM is space beyond the required 24,576-byte stack reservation. Neither measures CPU load or actual stack peak. Data and instructions are separate pools. The remaining USB DMA window overlaps the OCRAM address space and must not be added as extra capacity.

| Configuration | ITCM | DTCM | OCRAM | Resource flash |
|---|---:|---:|---:|---:|
| Stock | 1,024 | 108 | 37,156 | 804 |
| 03–04 alone | 2,688 | 892 | 36,348 | 884 |
| 01–04 (core) | 3,712 | 892 | 36,348 | 884 |
| 01–06 (room) | 3,712 | 9,548 | 27,696 | 884 |
| 01–08 (all) | 2,816 | 9,548 | 27,696 | 884 |

Reclaiming the fast RAM uses 9,460 bytes of spare OCRAM including alignment. The tightest remaining budget for UI assets is resource flash. The changes do not raise the NAM weight or arena limits.

## Reproduce

Use the project's build environment or equivalent with GNU Arm, Python 3, Unicorn 2.1.4 and pyelftools 0.33. From a disposable clean checkout at the pinned revision, set P to this extracted directory. The command below builds the stock and 01–06 versions. Stop at 05 for the conservative version, or apply 07–08 in sequence for the full series. Use a separate output directory or clean build for each configuration.

```bash
set -eu
make -C firmware -j4 OUT=baseline baseline/v7-ui.bin
for f in "$P"/0[1-6]-*.patch; do git apply --check "$f"; git apply "$f"; done
make -C firmware -j4 OUT=review review/v7-ui.bin
python3 "$P/memory.py" firmware/{baseline,review}/v7-ui.elf --protect ITCM DTCM RES
python3 "$P/alloc.py" firmware/{baseline,review}/v7-ui.elf
export OS_TEST_NAM=$(bash tests/test_nam.sh)
for t in res_check emu_mpu emu_usb emu_usb_audio emu_overload emu_tuner emu_flash; do
    python3 -I "tests/$t.py" firmware/review/v7-ui.elf
done
```

The optional --protect flag fails if a named pool drops below the first ELF. Choose a baseline that reflects the project's desired capacity. The script also checks that no tracked pool goes negative. Update the constants if the linker layout changes.

The allocator check runs compiled firmware in Unicorn with empty flash reads and successful module startup stubbed. State 2 means ready. It exercises Yellow Dist, Red Comp, RS Comp, Phaser, Chorus, Rotary, Mod Delay, Digital Delay, Plate and Spring. The emulated loader leaves 216 bytes on stock, 2,904 on core and room, and 2,008 with both DSP changes included.

## Before release

Run upstream CI in the pinned Nix environment, then test on hardware. Check both amp pickers, saved presets, footswitch response, USB audio in both directions, MIDI and editor traffic with BLE active. Compare underruns, worst processing load and stack watermark on identical presets. Test cold startup and resume. The emulator does not model real cache contention or DMA timing. If USB stability regresses, omit patch 06. No hardware testing has been done.

## Evidence and validation

The room and all builds passed emu_flash, emu_usb, emu_usb_audio, emu_overload, emu_mpu, emu_tuner and res_check on GCC 14.2.1 with Python 3.12, Unicorn 2.1.4 and pyelftools 0.33. The flash suite used its public stand-in and skipped the comparison requiring the vendor's private firmware image. Patch 05 is used for testing all variants. The vendored TinyUSB source and the DMA allocation were left unchanged.

After patch 06, run the additional ELF layout check below. It checks the section and complete address range of nine objects, rejects missing symbols and catches a silently ineffective linker rule. It is expected to reject builds without patch 06.

```bash
python3 "$P/usb_layout.py" firmware/review/v7-ui.elf
```

Open memory.txt for the per-pool measurements, usb_layout.txt for the checked buffer addresses, allocator.log for the effect chain and checks.txt for the emulator results. These files contain observations for the local builds only. This series includes the earlier NAM source patches, so there is no need to apply them separately.
