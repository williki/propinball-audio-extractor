#!/usr/bin/env python3

"""
ProPinball ADPCM extractor.

Supports two container formats sharing the same custom ADPCM codec:

  * ``44a``  -- ProPinball: The Web. Reads ``sfx.44a`` plus the
                ``sfxdefs.dat`` mapping (and optional ``a2620001.44a``).
                Emits per-record WAVs named by ``SFX_ID_*`` plus macro WAVs
                that concatenate the multi-element callouts.
  * ``44c``  -- .44C soundbank variant used by Big Race USA & Fantastic Journey
                Walks the wrapper/payload chain and emits
                one WAV per ADPCM chunk.

Codec details
-------------
A non-standard ADPCM variant. Instead of IMA ADPCM, the engine multiplies
the signed 4-bit nibble (-7..+7, skipping -8) directly by ``STEP_TABLE``.
That multiplication overshoots 16-bit PCM bounds, so we scale the delta
down (``>> 3``) to reproduce a clean waveform without hard clipping. The
``-8`` nibble is treated as a zero delta that also resets ``step_idx``.
"""

import argparse
import struct
import sys
import wave
from pathlib import Path

STEP_TABLE = [
    1,
    1,
    1,
    1,
    2,
    2,
    3,
    3,
    4,
    5,
    6,
    7,
    8,
    10,
    12,
    14,
    16,
    20,
    24,
    28,
    32,
    40,
    48,
    56,
    64,
    80,
    96,
    112,
    128,
    160,
    192,
    224,
    256,
    320,
    384,
    448,
    512,
    640,
    768,
    896,
    1024,
    1280,
    1536,
    1792,
    2048,
    2560,
    3072,
    3584,
    4096,
    5120,
    6144,
    7168,
    8192,
    10240,
    12288,
    14336,
    16384,
    20480,
    24576,
    28672,
    0,
]
INDEX_ADJUST = [-1, -1, -1, -1, 1, 2, 3, 4]
STEP_MAX = 60
DEFAULT_SAMPLE_RATE = 44100
VALID_RATES = (44100, 22050, 11025)
NUM_SFX_RECORDS = 183
# 100 ms silence @ DEFAULT_SAMPLE_RATE, 16-bit mono. Macro elements with index -1 are delay markers.
SILENCE_PCM = b"\x00" * (DEFAULT_SAMPLE_RATE // 10 * 2)


def decode_adpcm(record: bytes, embedded_state: bool = True) -> bytes:
    """Decode a single ADPCM payload to 16-bit PCM.

    When ``embedded_state`` is True (44a records), the first 4 bytes hold
    ``initial_predictor`` (i16) and ``initial_step_idx`` (u16); the nibble
    stream starts at offset 4. When False (44c chunks), the stream starts at
    offset 0 and decoder state begins at predictor=0, step_idx=0.
    """
    if embedded_state:
        if len(record) < 4:
            return b""
        predictor = struct.unpack_from("<h", record, 0)[0]
        step_idx = struct.unpack_from("<H", record, 2)[0]
        if step_idx > STEP_MAX:
            step_idx = STEP_MAX
        data = record[4:]
    else:
        predictor = 0
        step_idx = 0
        data = record

    out = bytearray(len(data) * 4)
    pos = 0

    # Low nibble first, then high -- confirmed against wgame.exe disassembly.
    for byte in data:
        for nibble in (byte & 0xF, (byte >> 4) & 0xF):
            if nibble == 8:
                # Engine's init loop skips -8, leaving .bss zeros: no delta, step resets.
                delta = 0
                ni = 0
            else:
                m_signed = nibble - 16 if nibble > 8 else nibble
                mag = abs(m_signed)
                step = STEP_TABLE[step_idx]
                # Truncate toward zero, not floor: Python's >> floors negatives,
                # producing asymmetric deltas that drift the predictor (audible
                # as slow level/tone shift mid-record).
                delta = int(m_signed * step / 8)

                ni = step_idx + INDEX_ADJUST[mag]
                if ni < 0:
                    ni = 0
                elif ni > STEP_MAX:
                    ni = STEP_MAX

            predictor += delta
            if predictor > 32767:
                predictor = 32767
            elif predictor < -32768:
                predictor = -32768

            struct.pack_into("<h", out, pos, predictor)
            pos += 2

            step_idx = ni

    return bytes(out)


def write_wav(path: Path, pcm: bytes, sample_rate: int = DEFAULT_SAMPLE_RATE) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm)
    print(f"Wrote {path.name} ({len(pcm) // 2} samples)")


# ---------------------------------------------------------------------------
# sfx.44a (Pro Pinball: The Web)
# ---------------------------------------------------------------------------


def split_sfx(path: Path) -> list[bytes]:
    data = path.read_bytes()
    off = 0
    records = []
    while off < len(data):
        if len(data) - off < 4:
            print(
                f"Warning: {path.name} truncated at offset {off} (< 4 bytes for size header); skipping remainder.",
                file=sys.stderr,
            )
            break
        (sz,) = struct.unpack_from("<I", data, off)
        off += 4
        if sz > len(data) - off:
            print(
                f"Warning: record at offset {off} claims {sz} bytes but only {len(data) - off} remain; truncating.",
                file=sys.stderr,
            )
            sz = len(data) - off
        records.append(data[off : off + sz])
        off += sz
    return records


def load_names_and_macros(defs_path: Path) -> tuple[list, dict]:
    """Parse sfxdefs.dat into a per-record name list plus the macro element table."""
    names: list = []
    macros: dict = {}
    if not defs_path.exists():
        return names, macros

    lines = defs_path.read_text(errors="replace").splitlines()

    pcm_names = []
    for line in lines:
        line = line.strip()
        if ".pcm" in line.lower() and not line.startswith(";"):
            name = line.split("\\")[-1].replace(".pcm", "").replace(".PCM", "")
            pcm_names.append(name)
            if len(pcm_names) == NUM_SFX_RECORDS:
                break

    index_to_sfx: dict = {}
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if line.startswith("; Id="):
            parts = line.split("Id=")
            if len(parts) < 2:
                i += 1
                continue
            current_id_name = parts[1].split(" ")[0]

            num_elements = 0
            for j in range(1, 4):
                if i + j < len(lines) and lines[i + j].startswith(
                    "; Number of elements="
                ):
                    num_elements = int(lines[i + j].split("=")[1])
                    break

            if num_elements == 1:
                for j in range(2, 6):
                    if i + j < len(lines) and lines[i + j].startswith("; play"):
                        if i + j + 1 < len(lines):
                            idx_str = lines[i + j + 1].strip()
                            if idx_str.isdigit():
                                idx = int(idx_str)
                                if idx not in index_to_sfx:
                                    index_to_sfx[idx] = current_id_name
                        break
            elif num_elements > 1:
                elements = []
                j = 1
                found = 0
                while i + j < len(lines) and found < num_elements:
                    next_line = lines[i + j]
                    if next_line.startswith("; play") or next_line.startswith(
                        "; silence"
                    ):
                        # "; silence" => delay marker, encoded as index -1.
                        if i + j + 1 < len(lines):
                            idx_str = lines[i + j + 1].strip()
                            try:
                                idx = int(idx_str)
                                elements.append(idx)
                                found += 1
                            except ValueError:
                                pass
                    j += 1
                macros[current_id_name] = elements

        i += 1

    for i in range(len(pcm_names)):
        names.append(index_to_sfx.get(i, pcm_names[i]))

    return names, macros


def extract_sfx(sfx_dir: Path, out_dir: Path) -> None:
    if not sfx_dir.exists() or not sfx_dir.is_dir():
        print(f"Error: Input directory {sfx_dir} does not exist.", file=sys.stderr)
        sys.exit(1)

    sfx_file = sfx_dir / "sfx.44a"
    defs_file = sfx_dir / "sfxdefs.dat"

    if not sfx_file.exists():
        print(f"Error: {sfx_file} not found.", file=sys.stderr)
        sys.exit(1)

    names, macros = load_names_and_macros(defs_file)
    if not names:
        print(
            f"Warning: {defs_file} not found or empty. Using default indices for file outputs."
        )

    out_dir.mkdir(parents=True, exist_ok=True)
    records = split_sfx(sfx_file)

    print(f"Loaded {len(names)} mapped names, {len(records)} sound records.")

    written = 0
    decoded_pcms = []

    for i, rec in enumerate(records):
        name_str = names[i] if i < len(names) else f"UNKNOWN_{i + 1}"
        # Names come from sfxdefs.dat; strip path separators so a crafted name
        # can't escape out_dir (write only into out_dir, never a parent/subdir).
        name_str = name_str.replace(" ", "_").replace("/", "_").replace("\\", "_")
        if name_str in ("", ".", ".."):
            name_str = f"UNKNOWN_{i + 1}"
        pcm = decode_adpcm(rec)
        decoded_pcms.append(pcm)
        write_wav(out_dir / f"{name_str}.wav", pcm)
        written += 1

    print(f"\nExtracting {len(macros)} macros...")
    for macro_name, elements in macros.items():
        macro_pcm = bytearray()
        for idx in elements:
            if idx == -1:
                macro_pcm.extend(SILENCE_PCM)
            elif 0 <= idx < len(decoded_pcms):
                macro_pcm.extend(decoded_pcms[idx])
        write_wav(out_dir / f"m_{macro_name}.wav", bytes(macro_pcm))
        written += 1

    solo_file = sfx_dir / "a2620001.44a"
    if solo_file.exists():
        solo_pcm = decode_adpcm(solo_file.read_bytes())
        solo_path = out_dir / "standalone_a2620001.wav"
        write_wav(solo_path, solo_pcm)
        print(f"\nExtracted standalone {solo_file.name} to {solo_path.name}")

    print(f"\nExtraction complete: {written} records extracted to {out_dir}")


# ---------------------------------------------------------------------------
# .44C soundbanks (Big Race USA)
# ---------------------------------------------------------------------------


def bank_record_name(stem: str, idv: int | None) -> str:
    """Build the output stem ``BANK_NNN`` (``BANK_dir`` for the id-less direct chunk)."""
    if idv is None:
        return f"{stem}_dir"
    return f"{stem}_{idv:03d}"


def extract_soundbank(
    file_path: Path,
    out_dir: Path,
    compressed: bool = True,
) -> int:
    """Extract one soundbank from the wrapper/payload chain.

    ``compressed`` True  -> payloads are the custom ADPCM codec (``.44C`` etc).
    ``compressed`` False -> payloads are raw 16-bit PCM (``.44U`` etc). The
    container layout is byte-for-byte identical; only the decode step differs,
    so we just hand the payload straight to the WAV writer. Returns the number
    of records written.
    """
    if not file_path.exists() or file_path.is_dir():
        print(f"Error: input file {file_path} is not a valid file.", file=sys.stderr)
        return 0

    data = file_path.read_bytes()
    if len(data) < 4:
        print(f"Error: {file_path} too small ({len(data)} bytes).", file=sys.stderr)
        return 0
    num = struct.unpack_from("<I", data, 0)[0]
    kind = "ADPCM" if compressed else "PCM"
    print(f"\n{file_path.name} [{kind}] -- header ID/Version starts with: {num}")

    out_dir.mkdir(parents=True, exist_ok=True)

    def to_pcm(payload: bytes) -> bytes:
        if compressed:
            return decode_adpcm(payload, embedded_state=False)
        # Raw 16-bit PCM: frames must be an even byte count.
        return payload[: len(payload) & ~1]

    # Include the codec/rate suffix in the stem (e.g. ``MECHBASE_44C``) so a
    # bank and its raw-PCM twin (``MECHBASE.44C`` vs ``MECHBASE.44U``) -- and
    # rate variants -- never collide when everything lands in one flat out dir.
    stem = file_path.name.replace(".", "_")

    off = 4
    i = 0
    extracted_count = 0
    # The leading DIRECT chunk carries no id_val. Empirically a bank's records
    # are a contiguous run of global ids, so the direct chunk's id is
    # (first wrapped id - 1) -- verified on FJ MECHBASE (0) and MECHTEST (24).
    # Defer its write until the first wrapper reveals that id.
    pending_direct: tuple[bytes, int] | None = None
    first_wrapped_id: int | None = None

    while off < len(data):
        if off + 4 > len(data):
            break

        # First chunk may be a direct payload (no 20-byte wrapper).
        if i == 0:
            magic = struct.unpack_from("<I", data, off)[0]
            if magic in VALID_RATES:
                if off + 24 > len(data):
                    print(
                        f"Error: truncated direct header at {off}.",
                        file=sys.stderr,
                    )
                    break
                freq, _channels, _d1, _d2, _align, size = struct.unpack_from(
                    "<IIIIII", data, off
                )
                if size < 12:
                    print(
                        f"Error: direct chunk at {off} declares size={size} "
                        "(< 12-byte inner header); skipping.",
                        file=sys.stderr,
                    )
                    break
                # The direct chunk carries a 12-byte inner header (freq,
                # channels, codec flag) before its payload, mirroring the first
                # 12 bytes of a wrapped chunk's 16-byte inner header. Skip it,
                # else PCM is prefixed by header bytes (a loud pop) and ADPCM
                # decodes 24 samples of header as a click.
                payload_offset = off + 24 + 12
                payload_size = size - 12

                print(f"File {i} [DIRECT {kind}]: freq={freq}, size={size}")
                pcm = to_pcm(data[payload_offset : payload_offset + payload_size])
                # Defer: name needs the id we infer from the first wrapper below.
                pending_direct = (pcm, freq)

                off += 24 + size
                i += 1
                extracted_count += 1
                continue

        if off + 20 > len(data):
            break

        # Bytes [off:off+12] are the opaque hash/id; we don't need them.
        id_val, next_size = struct.unpack_from("<II", data, off + 12)
        wrapper_off = off
        off += 20

        if off + 8 <= len(data):
            freq, _channels = struct.unpack_from("<II", data, off)

            if freq in VALID_RATES:
                if next_size < 16:
                    print(
                        f"Warning: wrapper chunk {i} declares next_size={next_size} (<16); skipping.",
                        file=sys.stderr,
                    )
                else:
                    if first_wrapped_id is None:
                        first_wrapped_id = id_val
                    print(
                        f"File {i} [WRAP {kind}]: id={id_val}, next_chunk={next_size}, freq={freq}"
                    )
                    # Inner headers after the wrapper are 16 bytes: freq, channels, ?, size.
                    payload_offset = off + 16
                    payload_size = next_size - 16
                    pcm = to_pcm(data[payload_offset : payload_offset + payload_size])
                    name = bank_record_name(stem, id_val)
                    write_wav(out_dir / f"{name}.wav", pcm, freq)
                    extracted_count += 1
            else:
                if first_wrapped_id is None:
                    first_wrapped_id = id_val
                print(
                    f"File {i} [WRAP RAW]: id={id_val}, next_chunk={next_size} (freq={freq})"
                )
                out_raw = out_dir / f"{bank_record_name(stem, id_val)}_raw.bin"
                out_raw.write_bytes(data[off : off + next_size])
                print(f"Wrote raw chunk {out_raw.name}")
                extracted_count += 1

        off = wrapper_off + 20 + next_size
        i += 1

    if pending_direct is not None:
        pcm, freq = pending_direct
        # first_wrapped_id of 0 (or None) leaves no valid id to infer -> _dir.
        direct_id = first_wrapped_id - 1 if first_wrapped_id else None
        name = bank_record_name(stem, direct_id)
        write_wav(out_dir / f"{name}.wav", pcm, freq)

    print(f"Extraction complete: {extracted_count} records -> {out_dir}")
    return extracted_count


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _is_soundbank_file(path: Path) -> bool:
    """True for ``.44C``/``.22C``/``.5U`` etc: dot, digits, then 'c' or 'u'."""
    s = path.suffix.lower()
    return len(s) >= 3 and s[1:-1].isdigit() and s[-1] in ("c", "u")


def _is_uncompressed(path: Path) -> bool:
    """``.44U``/``.22U``/... are raw PCM; ``.44C``/... are ADPCM."""
    return path.suffix.lower().endswith("u")


def _select_dir_banks(src: Path) -> tuple[list[Path], int]:
    """Pick the highest-rate banks (.44C + .44U) from a soundbank directory.

    Lower-rate variants (.22C/.11C/.5C and their .U twins) are the same audio
    downsampled, so we skip them by default and report the count.
    """
    banks: list[Path] = []
    skipped = 0
    for p in sorted(src.iterdir()):
        if not p.is_file() or not _is_soundbank_file(p):
            continue
        if p.suffix.lower() in (".44c", ".44u"):
            banks.append(p)
        else:
            skipped += 1
    return banks, skipped


def main() -> None:
    parser = argparse.ArgumentParser(
        description="ProPinball ADPCM extractor. Pass a directory (with sfx.44a "
        "for The Web, or .44C/.44U soundbanks for Big Race USA / Fantastic "
        "Journey), or one or more soundbank files (shell globs welcome)."
    )
    parser.add_argument(
        "-i",
        "--input",
        type=Path,
        nargs="+",
        required=True,
        help="Directory, OR one/more .44C/.44U soundbank files (globs OK)",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Output directory (default: ./sfx_extracted, ./bigrace_extracted, or ./extracted)",
    )
    args = parser.parse_args()

    web_dirs: list[Path] = []  # directories holding sfx.44a (The Web)
    banks: list[tuple[Path, bool]] = []  # (path, compressed) soundbank jobs

    for src in args.input:
        if not src.exists():
            print(f"Error: input {src} does not exist.", file=sys.stderr)
            continue
        if src.is_dir():
            if (src / "sfx.44a").exists():
                web_dirs.append(src)
                continue
            found, skipped = _select_dir_banks(src)
            if not found:
                print(
                    f"Warning: {src} has no sfx.44a and no .44C/.44U files; skipping.",
                    file=sys.stderr,
                )
                continue
            for p in found:
                banks.append((p, not _is_uncompressed(p)))
            if skipped:
                print(
                    f"Note: {src}: extracting {len(found)} .44C/.44U bank(s); "
                    f"skipped {skipped} lower-rate variant(s) (pass them explicitly to extract)."
                )
        elif src.name.lower() == "sfx.44a":
            web_dirs.append(src.parent)
        else:
            banks.append((src, not _is_uncompressed(src)))

    if not web_dirs and not banks:
        print("Error: no extractable inputs found.", file=sys.stderr)
        sys.exit(1)

    if args.output is not None:
        out = args.output
    elif banks and not web_dirs:
        out = Path("./bigrace_extracted")
    elif web_dirs and not banks:
        out = Path("./sfx_extracted")
    else:
        out = Path("./extracted")

    for d in web_dirs:
        extract_sfx(d, out)
    for path, compressed in banks:
        extract_soundbank(path, out, compressed)


if __name__ == "__main__":
    main()
