"""Adobe Stock CSV adapter. No filesystem changes."""

import hashlib
from functools import lru_cache
from pathlib import Path

from stock.media import duration_issue, media_issues, probe_video
from trim_bounds import MIN_CLIP_SECONDS

PLATFORM = "adobe"
DEFAULT_CATEGORY = "21"
PUBLISHING_NOTE = (
    "Set the Adobe Contributor metadata language to English for English titles and keywords. "
    f"Review the category before submission. This library defaults to category {DEFAULT_CATEGORY}."
)

COLUMNS = ("Filename", "Title", "Keywords", "Category", "Releases")
CSV_LINETERMINATOR = "\n"


def destination_name(filename):
    if len(filename) <= 30:
        return filename

    stem = Path(filename).stem
    suffix = Path(filename).suffix
    digest = hashlib.sha256(filename.encode("utf-8")).hexdigest()[:8]
    max_stem = 30 - len(suffix) - len(digest) - 1

    return stem[:max_stem] + "_" + digest + suffix


def shorten(text, limit):
    text = " ".join(str(text).replace(",", " ").split())

    if len(text) <= limit:
        return text

    prefix = text[:limit + 1].rsplit(" ", 1)[0].rstrip(" -,.")

    return prefix if prefix else text[:limit].rstrip(" -,.")


def make_row(record, keywords, categories=None):
    review = record["review"]

    if len(keywords) < 7:
        return None, None, "fewer than 7 keywords"

    filename = destination_name(record["filename"])

    row = {
        "Filename": filename,
        "Title": shorten(review["title"].strip(), 70),
        "Keywords": ", ".join(keywords),
        "Category": "",
    }
    if not row["Title"]:
        return None, None, "Adobe Stock requires a title"
    return upgrade_csv_row(row, record["filename"], categories), filename, None


def upgrade_csv_row(row, original_filename, categories=None):
    """Keep uploaded filenames and reviewed text when migrating an active CSV."""
    categories = {} if categories is None else categories
    if not isinstance(categories, dict):
        raise ValueError("Adobe category overrides must map filenames to category numbers")
    category = str(row.get("Category") or categories.get(original_filename, DEFAULT_CATEGORY))
    if category not in {str(number) for number in range(1, 22)}:
        raise ValueError(f"Invalid Adobe category for {original_filename}: {category}")
    return {**{field: row[field] for field in COLUMNS[:3]},
            "Category": category, "Releases": row.get("Releases", "")}


def legacy_csv_row(row):
    return {**{field: row[field] for field in COLUMNS[:3]}, "Category": ""}


@lru_cache(maxsize=2048)
def _validate_video(path, size, mtime_ns, inode):
    _, _, duration = probe_video(path)
    return duration_issue(duration, MIN_CLIP_SECONDS, 60)


def publication_media_issues(paths):
    return media_issues(paths, _validate_video)
