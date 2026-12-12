"""Pond5 metadata adapter.

Transforms a normalized approved clip record into a Pond5 CSV row.
Does not access the filesystem or modify video files.
"""

import json
import re
import subprocess
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from fractions import Fraction
from pathlib import Path

PLATFORM = "pond5"
LABEL = "Pond5"
PRICE_LABEL = "Price per clip (USD)"
SUBMISSION_LIMIT = "100 videos per rolling 7 days"
PUBLISHING_NOTE = (
    "Pond5 lists non-native MP4 as unsupported. The submitted pilot is evidence of "
    "submission only. Confirm moderation and format compatibility before a wider upload."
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

    if len(title) > 80 or len(description) > 500:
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
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=codec_name,avg_frame_rate:format=format_name,duration", "-of", "json", str(path)],
            capture_output=True, check=True, text=True, timeout=15,
        )
        info = json.loads(result.stdout)
        video, = info["streams"]
        duration = float(info["format"]["duration"])
        fps = Fraction(video["avg_frame_rate"])
        if ("mp4" not in info["format"]["format_name"].split(",")
                or video["codec_name"] not in {"h264", "hevc"}):
            return "Pond5 batch expects an H.264 or HEVC MP4"
        if not 5 <= duration <= 60:
            return "Pond5 footage duration must be 5–60 seconds"
        if not any(abs(fps - rate) < 0.006 for rate in
                   (23.98, 24, 25, 29.97, 30, 47.95, 47.96, 48, 50, 59.94, 60)):
            return "Pond5 does not list this frame rate"
    except (OSError, ValueError, TypeError, KeyError, ZeroDivisionError, subprocess.SubprocessError):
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


def valid_publication_media(paths):
    def valid(path):
        try:
            stat = path.stat()
        except FileNotFoundError:
            return False
        return _validate_video(path, stat.st_size, stat.st_mtime_ns, stat.st_ino) is None

    with ThreadPoolExecutor(max_workers=6) as pool:
        return set(path for path, accepted in zip(paths, pool.map(valid, paths)) if accepted)
