"""Shutterstock CSV adapter. Categories are validated against the footage taxonomy."""

import re

PLATFORM = "shutterstock"
PUBLISHING_NOTE = "Verify suggested categories and editorial, mature content, and illustration flags before submission."

COLUMNS = (
    "Filename", "Description", "Keywords", "Categories",
    "Illustration", "Mature Content", "Editorial",
)

# https://submit.shutterstock.com/help/en/articles/10617427-content-publishing-standards-contextual-metadata
VIDEO_CATEGORIES = {
    "Animals/Wildlife", "Arts", "Backgrounds/Textures", "Buildings/Landmarks",
    "Business/Finance", "Education", "Food and Drink", "Healthcare/Medical",
    "Holidays", "Industrial", "Nature", "Objects", "People", "Religion",
    "Science", "Signs/Symbols", "Sports/Recreation", "Technology", "Transportation",
}

CATEGORY_RULES = (
    ("Nature", ("nature", "forest", "mountain", "waterfall", "river",
                "landscape", "sea", "ocean", "beach", "coast",
                "sunset", "lake", "island", "sky")),
    ("Buildings/Landmarks", ("building", "architecture", "town",
                             "city", "village", "harbor", "harbour",
                             "street", "castle", "bridge")),
    ("Transportation", ("boat", "ship", "road", "car",
                        "vehicle", "traffic", "port")),
)


def _validate_categories(values: list[str]) -> None:
    if not 1 <= len(values) <= 2 or any(not value for value in values):
        raise ValueError("Select one or two Shutterstock video categories")
    unsupported = [value for value in values if value not in VIDEO_CATEGORIES]
    if unsupported:
        raise ValueError(f"Unsupported Shutterstock video category: {', '.join(unsupported)}")
    if len(set(values)) != len(values):
        raise ValueError("Shutterstock video categories must be unique")


def _manual_categories(value: str | list[str]) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError("Invalid Shutterstock category override: use a name or a list of names")
    categories = [item.strip() for item in value]
    _validate_categories(categories)
    return categories


def suggest_categories(record, overrides):
    name = record["filename"]
    if name in overrides:
        try:
            return _manual_categories(overrides[name]), None
        except ValueError as error:
            return [], str(error)

    review = record["review"]
    text = " ".join([
        str(review["title"]),
        str(review["description"]),
        str(review["keywords"]),
    ]).casefold()

    ranked = []

    for category, terms in CATEGORY_RULES:
        hits = sum(
            bool(re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", text))
            for term in terms
        )

        if hits:
            ranked.append((hits, category))

    ranked.sort(key=lambda item: (-item[0], item[1]))

    categories = [category for _, category in ranked if category in VIDEO_CATEGORIES][:2]
    return categories, None


def valid_csv_row(row: dict[str, str]) -> bool:
    try:
        _validate_categories([value.strip() for value in row.get("Categories", "").split(",")])
    except ValueError:
        return False
    return True


def upgrade_csv_row(row: dict[str, str], original_filename: str, overrides: dict) -> dict[str, str]:
    if original_filename in overrides:
        categories = _manual_categories(overrides[original_filename])
    else:
        saved = (value.strip() for value in row.get("Categories", "").split(","))
        categories = list(dict.fromkeys(value for value in saved if value in VIDEO_CATEGORIES))
        if not categories:
            raise ValueError(f"No supported Shutterstock video category for {original_filename}; add a manual override")
        _validate_categories(categories)
    return dict(row, Categories=", ".join(categories))


def make_row(record, keywords, overrides):
    review = record["review"]

    if len(keywords) < 7:
        return None, None, "fewer than 7 keywords"

    categories, reason = suggest_categories(record, overrides)

    if reason:
        return None, None, reason

    if not categories:
        return None, None, "no category suggestion; add manual override"

    filename = record["filename"]

    return {
        "Filename": filename,
        "Description": str(review["description"]).strip(),
        "Keywords": ", ".join(keywords),
        "Categories": ", ".join(categories),
        "Illustration": "No",
        "Mature Content": "No",
        "Editorial": "No",
    }, filename, None
