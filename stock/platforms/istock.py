"""iStock technical preparation and Getty ESP creative video CSV."""

from datetime import datetime
from fractions import Fraction
from pathlib import Path
import subprocess

from stock.media import probe_video
from stock.records import get_source_date
from stock.renditions import Encoding, VideoProfile, matches_rounded_cfr_duration

LABEL = "iStock"
COLUMNS = ("file name", "description", "title", "country", "poster timecode", "keywords",
           "shot speed", "date created")
PUBLISHING_NOTE = (
    "Review contributor metadata and resolve keywords in ESP. "
    "Upload and submission are manual. Confirm current Getty requirements in ESP."
)
FULL_HD = VideoProfile(
    "Full HD", 1, 1920, 1080,
    (Encoding("h264", "libx264", "High", 30_000_000, "avc1", passes=2),
     Encoding("hevc", "libx265", "Main", 12_000_000, "hvc1")),
)
PROFILES = {"full-hd": FULL_HD}


def _recording(source: Path) -> tuple[str, Fraction]:
    try:
        date = datetime.strptime(get_source_date(source), "%Y-%m-%d")
        video, container, _ = probe_video(source)
        tags = container["tags"]
        if date.year < 1904 or tags["creation_time"][:10] != date.date().isoformat():
            raise ValueError
    except (OSError, KeyError, ValueError, TypeError, subprocess.SubprocessError) as error:
        raise ValueError(f"{source.name}: verify original recording date with ExifTool and ffprobe") from error

    # These are the DJI modes verified against the Croatia and Albania originals.
    fields = [part.strip() for part in str(tags.get("comment", "")).split(",")]
    modes = [field for field in fields if field.startswith("Type=")]
    quality = [field for field in fields if field.startswith("HQ=")]
    try:
        rate = Fraction(video["avg_frame_rate"])
        if (rate <= 0 or modes not in (["Type=Normal"], ["Type=QuickShot"])
                or quality != ["HQ=Normal"]):
            raise ValueError
    except (ValueError, KeyError, TypeError, ZeroDivisionError) as error:
        raise ValueError(f"{source.name}: verify shot speed, check DJI recording mode and frame rate") from error
    return date.strftime("%m/%d/%Y"), rate


def _verify_speed(path: Path, rate: Fraction, review: dict) -> None:
    try:
        video, _, duration = probe_video(path)
        trim = Fraction(str(review["end"])) - Fraction(str(review["start"]))
        count = int(video["nb_frames"])
        if rate <= 0 or Fraction(video["avg_frame_rate"]) != rate or count <= 0:
            raise ValueError
        exact = count / rate
        if abs(trim - exact) > 1 / rate:
            raise ValueError
        if duration != exact and not matches_rounded_cfr_duration(path, duration, count, rate):
            raise ValueError
    except (OSError, KeyError, ValueError, TypeError, ZeroDivisionError, subprocess.SubprocessError) as error:
        raise ValueError(f"{path.name}: verify shot speed against original frame rate and approved trim") from error


def prepared_csv_rows(folder: Path, entries: dict, records: dict) -> list[dict[str, str]]:
    """Read recording evidence only for the selected clips, once per original."""
    sources = {}
    rows = []
    for key, entry in entries.items():
        name = entry["filename"]
        record = records[key]
        source, review = record["source"], record["review"]
        country = record["location"].get("country")
        if not isinstance(country, str) or country.strip().casefold() in ("", "unknown", "n/a"):
            raise ValueError(f"{name}: verify the original GPS location and country")
        for field in ("description", "title", "keywords"):
            value = review.get(field)
            if not isinstance(value, str) or not value.strip(" ,\t\r\n"):
                raise ValueError(f"{name}: check the approved {field}")
        if source not in sources:
            sources[source] = _recording(source)
        date, rate = sources[source]
        _verify_speed(folder / name, rate, review)
        values = (name, review["description"], review["title"], country, "", review["keywords"],
                  "Real Time", date)
        rows.append(dict(zip(COLUMNS, values, strict=True)))
    return rows
