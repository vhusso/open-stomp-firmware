# Sample-based drum kits (`.oskit` v1)

Optional sample playback for `firmware/dsp/drums.{h,c}` alongside the zero-storage built-in **Synth** engine
(which remains the default whenever `kit == NULL` or `dr_kit == 0`).

## Binary format (`.oskit` v1, little-endian)

Total maximum file size: **`130,944` bytes** (`<= SHELL_FILE_MAX = 131,008 B`, fitting both `rx_buf` and 32
4 KiB sectors in the shared flash pool, and fitting in `.sdram` with ~17.4 KiB spare).

1. **Header (64 bytes)**:
   - `magic[4]`: `"OSKT"`
   - `version`: `uint32 = 1`
   - `sample_rate`: `uint32 = 48000`
   - `voices`: `uint32 = 5` (`DR_KICK`, `DR_SNARE`, `DR_HAT`, `DR_OHAT`, `DR_RIM`)
   - `total_samples`: `uint32 <= 65400` (~1.36 s total mono 48 kHz audio across all 5 voices)
   - `flags`: `uint32 = 0` (non-zero rejected)
   - `name[32]`: UTF-8 NUL-padded display name (at most 31 bytes + NUL)
   - `reserved[2]`: `uint32 = 0, 0`
2. **Voice table (`5 x 16 = 80` bytes)**:
   - `offset`: `uint32` start index in `pcm[]`
   - `length`: `uint32` sample count (`0` = silent voice; `offset + length <= total_samples` checked overflow-safely)
   - `gain`: `float32` linear mix gain (finite, `[0.0, 4.0]`, applied before `drums.c` `MIX = 0.45f`)
   - `choke_mask`: `uint32` bitmask of voices choked on trigger (self-bit masked off; default closed hat chokes open hat)
3. **PCM payload (`total_samples x 2` bytes)**:
   - `int16` mono 48 kHz samples.

## Converter (`tools/kit2os.py`)

Converts WAV files (pure Python stdlib, 8/16/24/32-bit PCM and 32/64-bit float, 8–384 kHz), FLAC/OGG/AIFF
(when `soundfile` is installed), sample folders, or Hydrogen `.h2drumkit` archives (`tar`/`tar.gz`/`tar.bz2`/`tar.xz`/`zip`, including
1.x XML namespaces and velocity-layer selection) into `.oskit` v1.

Archive extraction is selective and bounded: only `drumkit.xml` (`<= 1 MiB`) and up to 5 chosen voice members
(`<= 16 MiB` each, `<= 30 s` at the source sample rate, `<= 3,000,000` decoded mono frames, `<= 8` channels,
8–384 kHz) are decoded via bounded block reads. Archives are capped at `64 MiB` compressed / `256 MiB` scanned /
`64 KiB` tar extended headers / `2048` entries, path-traversal entries are rejected, Hydrogen `<filename>`
references resolve relative to `drumkit.xml` first (with deterministic case-insensitive fallback and ambiguity
rejection), and truncated/corrupt archives fail cleanly.
Deterministic coverage lives in `tests/kit2os_check.py`.

## Storage, audio safety, and USB commands

- **Flash storage (`drivers/pool.{h,c}`)**: stored as `POOL_KIT` (appended at enum index 8 so existing pool kinds
  0..7 and `pool` map characters `.esnilrx` are unchanged; kits render as `'k'` in `pool`). Up to 16 slots
  (`0..15` internal, `1..16` over USB and UI). `pool_del_slots()` (`pooldrop slots`) intentionally deletes only
  `POOL_NAM`, `POOL_IR`, and `POOL_LIGHT` so Manager slot restores do not erase uploaded drum kits.
- **Audio playback (`firmware/dsp/drums.c`, `apps/v7-ui/main.c`)**:
  - `dr_kit` (`struct drum_kit`, ~128 KiB) lives in `.sdram.buf` (cached SDRAM, ISR-safe).
  - Switching kits pauses DSP briefly (`audio_dsp_pause(1/0)`) only after `drums_kit_check()` succeeds; failed or
    corrupt uploads never disturb a currently playing kit.
  - Selecting an empty or corrupted slot falls back to **Synth** once (`dr_kit_seen` tracks the reconciled slot),
    avoiding repeated flash reads, DSP pauses, or `kit_gen` voice resets on subsequent `prefs_apply()` ticks.
  - Sampled voices render with ~8 ms exponential choking, retrigger continuity de-click, and subtle velocity tone
    shaping (`lpa = 0.45 + 0.55 * vel`).
- **USB / BLE commands**:
  - `kitlist` -> `kitlist cur=<0..16> max=130944 [<slot>=<pct_name> ...]`
  - `kitput <slot> <len> <crc32>` -> `ready`, raw `.oskit` bytes -> `ok kitput <slot> <pct_name>` / `err kitput <why>`
  - `kitdel <slot>` -> `ok kitdel <slot>` / `err kitdel <why>`
  - `dr_kit <0..16>` -> saved setting selecting `0` (Synth) or slot `1..16`.

## Open Stomp Manager compatibility

**Current Manager (no changes required for basic compatibility):**
- `dr_kit` is appended at the end of `skeys[]`; existing Manager parses settings by key name and ignores unknown keys.
- `room` keeps its exact output format (`room free= fx= shell= nam= ir=`).
- `pool` output is identical to build 198 when no kits are installed; when kits are installed, kit sectors appear as `'k'`.
- `pooldrop slots` during Manager backup/restore preserves uploaded drum kits instead of silently deleting them.

**Separate Manager changes needed for full UI & backup integration:**
1. **`app/src/fwParams.ts`**: add `dr_kit` (`0..16`, `0 = Synth`, slots `1..16` populated from `kitlist`) to the Drums group.
2. **`app/src-tauri/src/fw_proto.rs`**: add `kitlist`, `kitput <slot> <len> <crc32>`, and `kitdel <slot>` helpers, and recognize `'k'` in `pool` map parsing / storage legend.
3. **Manager UI**: add a Drum Kits panel to upload `.oskit` (or convert WAV/folder/`.h2drumkit`), rename/delete, and select the active kit.
4. **Backup / restore of kits (future firmware + Manager follow-up)**: add `slotat kit` to `commands.h` so Manager can back up `POOL_KIT` blobs via `flashread` and restore them via `kitput` (omitting them when `fw_layout.rs` targets pre-kit firmware).
