"""Bidirectional converters between WAV markers and text/EDL interchange formats.

Format references cited inline per format:
- Audacity label tracks: https://manual.audacityteam.org/man/importing_and_exporting_labels.html
- REAPER Region/Marker Manager CSV: https://www.reaper.fm/userguide.php (Region/Marker Manager)
- FFmpeg ffmetadata: https://ffmpeg.org/ffmpeg-formats.html#Metadata-1
- DaVinci Resolve marker EDL (CMX 3600 comment tags |C:, |M:, |D:):
  DaVinci Resolve Reference Manual (Timelines > Export/Import Timeline Markers EDL)
"""

from __future__ import annotations

import csv
import io
import re
from fractions import Fraction

from .errors import MalformedFileError, UsageError
from .model import LtxtEntry, Marker, WavDocument


def _clean_inline(text: str) -> str:
    return text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").replace("\t", " ")


def _seconds_to_frame(seconds: float | Fraction, sample_rate: int) -> int:
    return int(round(Fraction(seconds) * sample_rate))


def _parse_time_value(raw: str, sample_rate: int) -> int:
    """Parse seconds (float), M:SS.mmm, H:MM:SS.mmm, or integer samples into frames."""
    val = raw.strip()
    if not val:
        raise MalformedFileError("Empty timestamp value")
    if ":" in val:
        parts = val.split(":")
        if len(parts) == 2:
            minutes = int(parts[0])
            seconds = Fraction(parts[1])
            return int(round((minutes * 60 + seconds) * sample_rate))
        if len(parts) == 3:
            hours = int(parts[0])
            minutes = int(parts[1])
            seconds = Fraction(parts[2])
            return int(round((hours * 3600 + minutes * 60 + seconds) * sample_rate))
        raise MalformedFileError(f"Unrecognized time format: {raw!r}")
    if "." in val or "e" in val.lower():
        return int(round(Fraction(val) * sample_rate))
    # Integer value without decimal point or colon: treat as seconds in time-based
    # formats like Audacity/REAPER unless caller passes decimal seconds.
    return int(round(Fraction(val) * sample_rate))


# ---------------------------------------------------------------------------
# Audacity label track format
# Spec: https://manual.audacityteam.org/man/importing_and_exporting_labels.html
# Columns: <start_seconds>\t<end_seconds>\t<label_text>
# Point labels have start == end; region labels have end > start.
# Extended spectral format may add a second line with "<low_hz>\t<high_hz>".
# ---------------------------------------------------------------------------


def export_audacity(doc: WavDocument) -> str:
    lines: list[str] = []
    for m in doc.markers:
        start_s = m.frame / doc.sample_rate
        end_s = (m.frame + m.length) / doc.sample_rate
        text = _clean_inline(m.labl if m.labl is not None else "")
        lines.append(f"{start_s:.6f}\t{end_s:.6f}\t{text}")
    return ("\n".join(lines) + "\n") if lines else ""


def import_audacity(text: str, sample_rate: int) -> list[Marker]:
    markers: list[Marker] = []
    next_id = 1
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        raw_line = lines[i]
        i += 1
        if not raw_line.strip():
            continue
        cols = raw_line.split("\t")
        if len(cols) < 2:
            raise MalformedFileError(f"Invalid Audacity label line {i}: {raw_line!r}")
        # Skip optional spectral frequency line (backslash-prefixed or 2 numeric values after a label).
        if cols[0].strip() == "\\":
            continue
        try:
            start_frame = _parse_time_value(cols[0], sample_rate)
            end_frame = _parse_time_value(cols[1], sample_rate)
        except (ValueError, ZeroDivisionError) as exc:
            raise MalformedFileError(f"Invalid timestamp on Audacity line {i}: {exc}") from exc
        if start_frame < 0 or end_frame < start_frame:
            raise MalformedFileError(
                f"Invalid Audacity label range on line {i}: {cols[0]!r}..{cols[1]!r}"
            )
        label = cols[2] if len(cols) >= 3 else ""
        length = end_frame - start_frame
        ltxt = LtxtEntry(length=length, purpose="rgn ") if length > 0 else None
        markers.append(
            Marker(
                id=next_id,
                frame=start_frame,
                fcc_chunk="data",
                sample_offset=start_frame,
                labl=label if label != "" else None,
                note=None,
                ltxt=ltxt,
            )
        )
        next_id += 1
    return markers


# ---------------------------------------------------------------------------
# REAPER Region/Marker Manager CSV format
# Columns: #,Name,Start,End,Length,Color
# Markers use prefix "M<n>" with empty End and Length; regions use "R<n>".
# ---------------------------------------------------------------------------


def export_reaper_csv(doc: WavDocument) -> str:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["#", "Name", "Start", "End", "Length", "Color"])
    for m in doc.markers:
        name = m.labl if m.labl is not None else ""
        start_s = f"{m.frame / doc.sample_rate:.6f}"
        if m.is_region:
            end_s = f"{(m.frame + m.length) / doc.sample_rate:.6f}"
            len_s = f"{m.length / doc.sample_rate:.6f}"
            writer.writerow([f"R{m.id}", name, start_s, end_s, len_s, ""])
        else:
            writer.writerow([f"M{m.id}", name, start_s, "", "", ""])
    return buf.getvalue()


def import_reaper_csv(text: str, sample_rate: int) -> list[Marker]:
    buf = io.StringIO(text.lstrip("\ufeff"))
    reader = csv.DictReader(buf)
    if not reader.fieldnames or "#" not in reader.fieldnames or "Start" not in reader.fieldnames:
        raise MalformedFileError(
            "Invalid REAPER CSV: expected header with columns #,Name,Start,End,Length,Color"
        )
    markers: list[Marker] = []
    fallback_id = 1
    for row_num, row in enumerate(reader, start=2):
        tag = (row.get("#") or "").strip()
        if not tag:
            continue
        is_region_tag = tag[0].upper() == "R"
        num_match = re.search(r"\d+", tag)
        cue_id = int(num_match.group(0)) if num_match else fallback_id
        fallback_id = max(fallback_id + 1, cue_id + 1)

        name = row.get("Name")
        start_raw = (row.get("Start") or "").strip()
        end_raw = (row.get("End") or "").strip()
        len_raw = (row.get("Length") or "").strip()
        try:
            start_frame = _parse_time_value(start_raw, sample_rate)
            length = 0
            if end_raw:
                end_frame = _parse_time_value(end_raw, sample_rate)
                if end_frame < start_frame:
                    raise MalformedFileError(f"REAPER CSV row {row_num}: End precedes Start")
                length = end_frame - start_frame
            elif len_raw:
                length = _parse_time_value(len_raw, sample_rate)
        except (ValueError, ZeroDivisionError) as exc:
            raise MalformedFileError(f"Invalid timestamp on REAPER CSV row {row_num}: {exc}") from exc

        ltxt = LtxtEntry(length=length, purpose="rgn ") if (is_region_tag or length > 0) else None
        markers.append(
            Marker(
                id=cue_id,
                frame=start_frame,
                fcc_chunk="data",
                sample_offset=start_frame,
                labl=name if name not in (None, "") else None,
                note=None,
                ltxt=ltxt,
            )
        )
    return markers


# ---------------------------------------------------------------------------
# Lossless wavcues CSV format
# Preserves cue, labl, note, and ltxt fields separately.
# ---------------------------------------------------------------------------

RICH_CSV_FIELDS = [
    "id",
    "frame",
    "length",
    "purpose",
    "labl",
    "note",
    "ltxt_text",
    "country",
    "language",
    "dialect",
    "codepage",
]


def export_csv(doc: WavDocument) -> str:
    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=RICH_CSV_FIELDS, lineterminator="\n")
    writer.writeheader()
    for m in doc.markers:
        ltxt = m.ltxt
        writer.writerow(
            {
                "id": m.id,
                "frame": m.frame,
                "length": ltxt.length if ltxt is not None else "",
                "purpose": ltxt.purpose if ltxt is not None else "",
                "labl": m.labl if m.labl is not None else "",
                "note": m.note if m.note is not None else "",
                "ltxt_text": ltxt.text if ltxt is not None else "",
                "country": ltxt.country if ltxt is not None else "",
                "language": ltxt.language if ltxt is not None else "",
                "dialect": ltxt.dialect if ltxt is not None else "",
                "codepage": ltxt.codepage if ltxt is not None else "",
            }
        )
    return buf.getvalue()


def import_csv(text: str) -> list[Marker]:
    buf = io.StringIO(text.lstrip("\ufeff"))
    reader = csv.DictReader(buf)
    if not reader.fieldnames or "frame" not in reader.fieldnames:
        raise MalformedFileError("Invalid CSV: expected header containing at least `frame`")
    markers: list[Marker] = []
    for row_num, row in enumerate(reader, start=2):
        raw_frame = (row.get("frame") or "").strip()
        if not raw_frame:
            continue
        try:
            frame = int(raw_frame)
            cue_id = int(row["id"]) if (row.get("id") or "").strip() else row_num - 1
        except ValueError as exc:
            raise MalformedFileError(f"Invalid integer on CSV row {row_num}: {exc}") from exc
        if frame < 0:
            raise MalformedFileError(f"Negative frame on CSV row {row_num}: {frame}")

        raw_len = (row.get("length") or "").strip()
        purpose = row.get("purpose") or ""
        ltxt_text = row.get("ltxt_text") or ""
        has_ltxt = bool(raw_len or purpose or ltxt_text)
        ltxt = None
        if has_ltxt:
            try:
                length = int(raw_len) if raw_len else 0
                country = int(row["country"]) if (row.get("country") or "").strip() else 0
                language = int(row["language"]) if (row.get("language") or "").strip() else 0
                dialect = int(row["dialect"]) if (row.get("dialect") or "").strip() else 0
                codepage = int(row["codepage"]) if (row.get("codepage") or "").strip() else 0
            except ValueError as exc:
                raise MalformedFileError(f"Invalid ltxt field on CSV row {row_num}: {exc}") from exc
            ltxt = LtxtEntry(
                length=length,
                purpose=purpose or "rgn ",
                country=country,
                language=language,
                dialect=dialect,
                codepage=codepage,
                text=ltxt_text,
            )

        labl = row.get("labl")
        note = row.get("note")
        markers.append(
            Marker(
                id=cue_id,
                frame=frame,
                fcc_chunk="data",
                sample_offset=frame,
                labl=labl if labl not in (None, "") else None,
                note=note if note not in (None, "") else None,
                ltxt=ltxt,
            )
        )
    return markers


# ---------------------------------------------------------------------------
# FFmpeg ffmetadata format
# Spec: https://ffmpeg.org/ffmpeg-formats.html#Metadata-1
# Escapes '=', ';', '#', '\', and '\n' with a leading backslash.
# Uses TIMEBASE=1/<sample_rate> for exact sample-accurate round-trips.
# ---------------------------------------------------------------------------


def _ffmeta_escape(value: str) -> str:
    out: list[str] = []
    for ch in value:
        if ch in ("\\", "=", ";", "#", "\n"):
            out.append("\\" + ch)
        elif ch == "\r":
            continue
        else:
            out.append(ch)
    return "".join(out)


def _ffmeta_unescape(value: str) -> str:
    out: list[str] = []
    i = 0
    n = len(value)
    while i < n:
        if value[i] == "\\" and i + 1 < n:
            out.append(value[i + 1])
            i += 2
        else:
            out.append(value[i])
            i += 1
    return "".join(out)


def export_ffmetadata(doc: WavDocument) -> str:
    lines = [";FFMETADATA1"]
    for m in doc.markers:
        lines.append("")
        lines.append("[CHAPTER]")
        lines.append(f"TIMEBASE=1/{doc.sample_rate}")
        lines.append(f"START={m.frame}")
        lines.append(f"END={m.frame + m.length}")
        if m.labl is not None:
            lines.append(f"title={_ffmeta_escape(m.labl)}")
        if m.note is not None:
            lines.append(f"note={_ffmeta_escape(m.note)}")
        if m.ltxt is not None and m.ltxt.text:
            lines.append(f"ltxt_text={_ffmeta_escape(m.ltxt.text)}")
    return "\n".join(lines) + "\n"


def _split_ffmeta_kv(line: str) -> tuple[str, str] | None:
    i = 0
    n = len(line)
    while i < n:
        if line[i] == "\\" and i + 1 < n:
            i += 2
            continue
        if line[i] == "=":
            return _ffmeta_unescape(line[:i]), _ffmeta_unescape(line[i + 1 :])
        i += 1
    return None


def import_ffmetadata(text: str, sample_rate: int) -> list[Marker]:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    chapters: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    i = 0
    while i < len(lines):
        raw = lines[i]
        i += 1
        if not raw or raw.startswith(";") or raw.startswith("#"):
            continue
        if raw.startswith("[") and raw.endswith("]"):
            sec = raw[1:-1].strip()
            if sec == "CHAPTER":
                current = {}
                chapters.append(current)
            else:
                current = None
            continue
        if current is None:
            continue
        # Join backslash-escaped line continuations.
        acc = raw
        while _ends_with_unescaped_backslash(acc) and i < len(lines):
            acc = acc + "\n" + lines[i]
            i += 1
        kv = _split_ffmeta_kv(acc)
        if kv is not None:
            current[kv[0]] = kv[1]

    markers: list[Marker] = []
    for idx, ch in enumerate(chapters, start=1):
        tb_raw = ch.get("TIMEBASE", "1/1000000000")
        try:
            if "/" in tb_raw:
                num_s, den_s = tb_raw.split("/", 1)
                timebase = Fraction(int(num_s), int(den_s))
            else:
                timebase = Fraction(int(tb_raw), 1)
            start_val = int(ch["START"])
            end_val = int(ch["END"])
        except (KeyError, ValueError, ZeroDivisionError) as exc:
            raise MalformedFileError(f"Invalid ffmetadata CHAPTER {idx}: {exc}") from exc
        if end_val < start_val:
            raise MalformedFileError(f"ffmetadata CHAPTER {idx}: END precedes START")
        start_frame = int(round(start_val * timebase * sample_rate))
        end_frame = int(round(end_val * timebase * sample_rate))
        length = end_frame - start_frame
        ltxt_text = ch.get("ltxt_text", "")
        ltxt = (
            LtxtEntry(length=length, purpose="rgn ", text=ltxt_text)
            if (length > 0 or ltxt_text)
            else None
        )
        markers.append(
            Marker(
                id=idx,
                frame=start_frame,
                fcc_chunk="data",
                sample_offset=start_frame,
                labl=ch.get("title") or None,
                note=ch.get("note") or None,
                ltxt=ltxt,
            )
        )
    return markers


def _ends_with_unescaped_backslash(s: str) -> bool:
    count = 0
    for ch in reversed(s):
        if ch == "\\":
            count += 1
        else:
            break
    return (count % 2) == 1


# ---------------------------------------------------------------------------
# DaVinci Resolve marker EDL export (CMX 3600 with |C:, |M:, |D: tags)
# Event line: NNN  AX       V     C        HH:MM:SS:FF HH:MM:SS:FF HH:MM:SS:FF HH:MM:SS:FF
# Comment line: |C:ResolveColorBlue |M:<name> |D:<duration_frames>
# Frame rounding: round-half-to-even via exact Fraction(abs_sample, sr) * fps.
# ---------------------------------------------------------------------------


def parse_fps(raw: str) -> Fraction:
    s = raw.strip()
    try:
        if "/" in s:
            num, den = s.split("/", 1)
            fps = Fraction(int(num), int(den))
        else:
            fps = Fraction(s)
    except (ValueError, ZeroDivisionError) as exc:
        raise UsageError(f"Invalid --fps value: {raw!r}") from exc
    if fps <= 0:
        raise UsageError(f"--fps must be positive, got {raw!r}")
    return fps


def _frames_to_tc(total_frames: int, fps: Fraction, drop_frame: bool) -> str:
    nominal = int(round(float(fps)))
    if nominal <= 0:
        nominal = 1
    if drop_frame:
        if nominal == 30:
            drop = 2
        elif nominal == 60:
            drop = 4
        else:
            raise UsageError(f"--drop-frame is only supported for 29.97/30 or 59.94/60 fps, got {fps}")
        frames_per_10min = nominal * 600 - drop * 9
        frames_per_min = nominal * 60 - drop
        d, m = divmod(total_frames, frames_per_10min)
        adjusted = total_frames + drop * 9 * d
        if m >= drop:
            adjusted += drop * ((m - drop) // frames_per_min)
        ff = adjusted % nominal
        rem = adjusted // nominal
        ss = rem % 60
        rem //= 60
        mm = rem % 60
        hh = (rem // 60) % 24
        return f"{hh:02d}:{mm:02d}:{ss:02d};{ff:02d}"

    ff = total_frames % nominal
    rem = total_frames // nominal
    ss = rem % 60
    rem //= 60
    mm = rem % 60
    hh = (rem // 60) % 24
    return f"{hh:02d}:{mm:02d}:{ss:02d}:{ff:02d}"


def export_edl(doc: WavDocument, fps: Fraction, drop_frame: bool = False) -> str:
    base_samples = doc.bext.time_reference if doc.bext is not None else 0
    title = re.sub(r"[^A-Za-z0-9_ -]", "_", doc.path.stem).upper() or "WAVCUES"
    fcm = "DROP FRAME" if drop_frame else "NON-DROP FRAME"
    lines = [f"TITLE: {title}", f"FCM: {fcm}", ""]

    for idx, m in enumerate(doc.markers, start=1):
        abs_start = base_samples + m.frame
        tc_in_frame = int(round(Fraction(abs_start, doc.sample_rate) * fps))
        if m.is_region:
            dur_frames = max(1, int(round(Fraction(m.length, doc.sample_rate) * fps)))
        else:
            dur_frames = 1
        tc_out_frame = tc_in_frame + dur_frames
        tc_in = _frames_to_tc(tc_in_frame, fps, drop_frame)
        tc_out = _frames_to_tc(tc_out_frame, fps, drop_frame)
        raw_name = m.labl if m.labl is not None else (m.note if m.note is not None else f"Marker {m.id}")
        name = _clean_inline(raw_name).replace("|", "/")
        lines.append(f"{idx:03d}  AX       V     C        {tc_in} {tc_out} {tc_in} {tc_out}")
        lines.append(f"|C:ResolveColorBlue |M:{name} |D:{dur_frames}")
    return "\n".join(lines) + "\n"
