"""Registry of independent stock-platform metadata adapters."""

from . import adobe, istock, pond5, shutterstock

ADAPTERS = {
    "pond5": pond5,
    "adobe": adobe,
    "shutterstock": shutterstock,
}

PLATFORMS = tuple(ADAPTERS)
PUBLISHING_ADAPTERS = {**ADAPTERS, "istock": istock}


def make_row(platform, record, overrides=None):
    if platform not in ADAPTERS:
        raise ValueError(f"Unknown platform: {platform}")

    from stock.records import clean_keywords

    keywords = clean_keywords(record["review"]["keywords"])
    adapter = ADAPTERS[platform]

    if platform == "shutterstock":
        return adapter.make_row(record, keywords, overrides or {})

    if platform == "adobe":
        return adapter.make_row(record, keywords, (overrides or {}).get("adobe"))

    return adapter.make_row(record, keywords)
