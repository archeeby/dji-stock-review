"""Pond5 metadata adapter.

Transforms a normalized approved clip record into a Pond5 CSV row.
Checks existing video files without modifying them.
"""

import re
import unicodedata
from functools import lru_cache
from fractions import Fraction
from pathlib import Path

from stock.media import duration_issue, media_issues, probe_video
from trim_bounds import MIN_CLIP_SECONDS

PLATFORM = "pond5"
LABEL = "Pond5"
PRICE_LABEL = "Price per clip (USD)"
SUBMISSION_LIMIT = "100 videos per rolling 7 days"
PUBLISHING_NOTE = (
    "Pond5 recommends preserving native resolution, aspect ratio, and frame rate, and lists "
    "non-native MP4 as unsupported. Pond5 has approved clips from our existing H.264 MP4 export workflows. "
    "Local preflight checks do not guarantee marketplace acceptance."
)

COLUMNS = (
    "OriginalFilename",
    "name",
    "Description",
    "Keywords",
    "City",
    "Region",
    "Country",
    "Created",
)


def make_row(record, keywords):
    review = record["review"]
    filename = record["filename"]

    title = str(review["title"]).strip()
    description = str(review["description"]).strip()

    if len(keywords) < 7:
        return None, None, "fewer than 7 keywords"

    if len(title) > 80:
        return None, None, f"Pond5 title exceeds 80 characters ({len(title)} characters)"
    if len(description) > 500:
        return (
            None,
            None,
            "Pond5 title/description exceeds conservative limits",
        )

    location = record.get("location") or {}

    row = {
        "OriginalFilename": filename,
        "name": title,
        "Description": description,
        "Keywords": ", ".join(keywords),
        "City": location.get("city") or "",
        "Region": location.get("region") or "",
        "Country": location.get("country") or "",
        "Created": record.get("created") or "",
    }

    return row, filename, None


@lru_cache(maxsize=2048)
def _validate_video(path, size, mtime_ns, inode):
    video, container, duration = probe_video(path)
    if issue := duration_issue(duration, MIN_CLIP_SECONDS, 60):
        return issue
    try:
        fps = Fraction(video["avg_frame_rate"])
        # MOV and MP4 share an ffprobe demuxer. Require an MP4-compatible
        # major brand rather than trusting its format-name list or suffix.
        tags = container.get("tags")
        brand = tags.get("major_brand") if isinstance(tags, dict) else None
        if ("mp4" not in container["format_name"].split(",")
                or not isinstance(brand, str) or brand.strip() not in {"isom", "iso2", "iso5", "iso6", "mp41", "mp42", "avc1"}
                or video["codec_name"] not in {"h264", "hevc"}):
            return "Pond5 local preflight requires verified H.264 or HEVC MP4"
        if not any(abs(fps - rate) < 0.006 for rate in
                   (23.98, 24, 25, 29.97, 30, 47.95, 47.96, 48, 50, 59.94, 60)):
            return "Pond5 does not list this frame rate"
    except (ValueError, TypeError, KeyError, ZeroDivisionError):
        return "Unable to verify Pond5 video with ffprobe"
    return None


def publishing_row(record, keywords, price):
    review = record["review"]
    description = str(review["description"]).replace("Vl:ora", "Vlora")
    record = dict(record, review=dict(review, description=description))
    row, filename, error = make_row(record, keywords)
    if error:
        return row, filename, error
    if len(keywords) < 10:
        return None, None, "Pond5 CSV requires at least 10 keywords"
    stem = unicodedata.normalize("NFKD", Path(filename).stem).encode("ascii", "ignore").decode()
    stem = re.sub(r"[^A-Za-z0-9_]+", "_", stem).strip("_")
    if not stem or not row["name"]:
        return None, None, "Pond5 requires a usable filename and title"
    filename = stem + ".mp4"
    row = {"OriginalFilename": filename, "Title": row["name"],
           **{key: row[key] for key in ("Description", "Keywords", "City", "Region", "Country")}}
    if price is not None:
        row["Price"] = price
    return row, filename, None


def publication_media_issues(paths):
    return media_issues(paths, _validate_video)
