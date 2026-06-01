# ProPinball ADPCM Audio Extractor

A Python-based reverse engineering tool for extracting and decoding the custom
ADPCM audio formats used by **ProPinball** titles from the mid-1990s, including
**The Web**, **Timeshock!**, **Big Race USA** and **Fantastic Journey**.

Both games share the same non-standard ADPCM codec but ship their assets in
different container formats. This tool decodes either container and emits
standard 16-bit mono WAV files, correctly handling the quirky mathematical
scaling logic hidden inside the engine's audio mixer.

## Usage

Requires Python 3. No external dependencies needed.

The container format is auto-detected from `--input`, which accepts a
**directory** or **one or more files** (shell globs welcome):

* A directory containing `sfx.44a` → The Web bank.
* A directory of `.44C`/`.44U` soundbanks (Timeshock!, Big Race USA, Fantastic Journey) →
  every bank is extracted into the one output directory (flat, no subfolders).
* Individual `.44C` (ADPCM) or `.44U` (uncompressed PCM) files.

### Pro Pinball: The Web (`sfx.44a`)

```bash
python3 extract.py -i "path/to/pc_dat/sfx" -o "output_directory"
```

* `-i`, `--input`: A directory containing `sfx.44a`, `sfxdefs.dat`, and
  optionally `a2620001.44a`.
* `-o`, `--output`: Where to save the `[ID]_[name].wav` output files (defaults
  to `./sfx_extracted`).

### Timeshock! / Big Race USA / Fantastic Journey (`.44C` / `.44U` soundbanks)

```bash
# Whole directory: extracts the highest-rate .44C + .44U banks
python3 extract.py -i "path/to/sfx" -o "output_directory"

# Or hand-pick files (any rate) with a glob
python3 extract.py -i path/to/sfx/*.44C -o "output_directory"
```

* `-i`, `--input`: A soundbank directory, or any number of soundbank files.
  * **Directory:** only the top-rate `.44C` (ADPCM) and `.44U` (PCM) banks are
    extracted; lower-rate twins (`.22C`/`.11C`/`.5C` and their `.U` variants)
    are the same audio downsampled and are skipped (the count is reported).
    Pass them explicitly if you want them.
  * **Files:** each is extracted as named. `.NNC` are decoded as ADPCM,
    `.NNU` are emitted as raw PCM.
* All banks extract flat into the one output directory (no per-bank subfolders).
  Filenames are prefixed with the codec/rate-qualified bank name
  (e.g. `MECHBASE_44C_000.wav`, `MECHBASE_44U_000.wav`) so a bank and its raw-PCM
  twin — and rate variants — never collide.
* `-o`, `--output`: Output directory (defaults to `./bigrace_extracted`, or
  `./extracted` when mixing bank and `sfx.44a` inputs).

## Reverse Engineering Notes

The audio data is compressed using a unique variation of ADPCM. While standard
formats like IMA ADPCM calculate deltas using bitwise flags for sign and
magnitude (`delta = (mag + 0.5) * step / 4`), **The Web** uses its own custom
approach, which was fully documented by reverse-engineering both `game.exe`
(DOS) and `wgame.exe` (Windows 95 Win32s port).

### The Engine's Lookup Table (LUT)

The core decoding loop relies on calculating a delta via a massive precomputed
LUT matrix. Inside the `wgame.exe` binary (located at memory offset
`0x0041b890`), the engine explicitly loops over integer values from `-7` up to
`+7` (skipping `-8`) to generate `m_signed` multiplier masks for each 4-bit
nibble.

```assembly
; wgame.exe @ 0x0041b88e
xor eax, ebp
imul edi, ebx       ; edi = m_signed, ebx = STEP_TABLE[step_idx]
movsx ebx, di
movsx edx, cx
and ebx, 0xffff
shl edx, 0x18
add ebx, edx
```

### The Gain & Clipping Issue

The game's *exact* math (`delta = m_signed * STEP_TABLE[step_idx]`) overshoots
16-bit PCM badly: ~92% of samples hard-clip, giving gain and white noise. The
engine gets away with it because it runs this 32-bit math through its own mixer,
which scales the channel volume down before handing PCM to DirectSound
(`DSound::Lock` in `menu.exe`). We reproduce that missing downscale by dividing
the delta by 8 — as `int(m_signed * step / 8)` (truncate toward zero), **not**
`>> 3`: Python's `>>` floors negatives, giving asymmetric deltas that drift the
predictor (audible level/tone shift).

### The Missing Negative 8 (-8) Nibble

Because the engine's initialization loops iterate manually from `-7` to `+7`, an
interesting edge case appears: what happens if the 4-bit nibble represents `-8`
(`0x8`)?

The engine's memory (`.bss` zero-initialized section) simply evaluates that
specific nibble to `0` across all steps. Applying any delta drops to 0, and the
step table increment (`INDEX_ADJUST`) resets to index 0. The extraction script
mimics this behavior explicitly to prevent desyncing logic on silent or dropped
nibbles.

### Sound Triggers vs. Physical Files (192 vs 183)

The engine defines **192 logical sound triggers** in `sfxdefs.dat`, but only
**183 physical audio records** ship in `sfx.44a`. (At runtime the extractor
reports the 183 record/name count and the macro count separately; the 192 is
those 183 records plus the macro triggers below — it is not printed as a single
number.)

This discrepancy fundamentally highlights how the game engine handles its audio
architecture:

1. **183 Sound Records (`sfx.44a`)**: There are exactly 183 unique physical
   audio recordings (raw ADPCM data) compiled into the container.
2. **192 Mapped Names (`sfxdefs.dat`)**: Inside the engine's
   internal configuration, there are 192 predefined logical sound trigger IDs
   (e.g., `SFX_ID_M_COMB`, `SFX_ID_E_DYRTY`).

While many triggers map 1:1 to a specific physical index, **the game engine
relies heavily on macros to save memory**. Rather than storing a long voice line
that might say *"Multi/Ball/Ready!"* as one large file, it saves the three
individual words as separate recordings. The trigger logic simply defines a
"macro" ID that sequentially strings those multiple physical sound effects
together dynamically inside the game. Consequently, the 183 extracted WAV files
serve as the raw, reusable building blocks for all 192 in-game triggers.

## The `.44C` Container (Timeshock, Big Race USA and Fantastic Journey)

The same ADPCM codec also shows up in later ProPinball titles — notably **Big
Race USA**, which ships its audio banks as `.44C` files. The codec body is
identical (same `STEP_TABLE`, same `INDEX_ADJUST`, same `>> 3` scaling, same
`-8` zero-delta quirk), but the container layout is different.

### Layout

```raw
[u32]  Header ID / version
[chunk 0]               -- usually a "direct" chunk:
                           [u32]      freq (44100 / 22050 / 11025)
                           [u32 x5]   channels, two unknowns, alignment, payload size
                           [u32]      freq        |
                           [u32]      channels    | 12-byte inner header
                           [u32]      codec flag  | (1 = ADPCM, 0 = raw PCM)
                           [bytes]    payload (ADPCM or PCM)
[chunk 1..N]            -- wrapped chunks:
                           [12 bytes] opaque hash / id
                           [u32]      id_val
                           [u32]      next chunk size (includes 16-byte inner header)
                           [u32]      freq        |
                           [u32]      channels    | 16-byte
                           [u32]      codec flag  | inner header
                           [u32]      ?           |
                           [bytes]    payload (ADPCM or PCM)
```

The `codec flag` (third u32 of the inner header) selects the payload codec:
`1` is the custom ADPCM (`.44C` banks), `0` is raw 16-bit PCM (`.44U` banks).
The two share an identical container; only the per-chunk decode differs.

### What you get

Output filenames are `<BANK>_<NNN>.wav`, where `<BANK>` is the codec/rate-qualified
source name (e.g. `MECHBASE_44C`) and `<NNN>` is the wrapper `id_val` — e.g.
`MECHBASE_44C_042.wav`. The leading id-less "direct" chunk is written as
`<BANK>_dir.wav`. The numeric `id_val` keeps chunks identifiable. Unlike the
Pro Pinball The Web bank, the `.44C`/`.44U` format carries no name table or macro
table, so chunks are named by id only and there is no concatenation step; one
input chunk produces one output WAV.

I hope this proves helpful for people recreating these tables in real life or in
[Visual Pinball](https://github.com/vpinball/vpinball) (or the
[VisualPinball.Engine](https://github.com/freezy/VisualPinball.Engine)).

## Disclaimer

This tool is an independent, fan-made reverse-engineering project for
preservation, research, and educational purposes. It is **not affiliated with,
endorsed by, or sponsored by** the creators, publishers, or current rights
holders of Pro Pinball, The Web, Timeshock!, Big Race USA, or Fantastic Journey.
All game titles, trademarks, and audio assets remain the property of their
respective owners.

The tool ships **no game data** — it only decodes assets from files you already
legally own. Extracted audio is copyrighted by the rights holders; do not
redistribute it. You are responsible for ensuring your use complies with
applicable law and the licenses of the original games. Provided **as is**,
without warranty of any kind.
