"""Two-decimal editor bounds that never exceed the actual source duration."""
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
import math

MIN_CLIP_SECONDS = 5.0
MIN_TRIM_SECONDS = MIN_CLIP_SECONDS + 0.1
MIN_CLIP_CENTISECONDS = round(MIN_CLIP_SECONDS * 100)


def editor_duration(duration):
    # Round inward: rounding 116.817 up to 116.82 would exceed the footage.
    return int(Decimal(str(duration)).scaleb(2).to_integral_value(rounding=ROUND_FLOOR)) / 100


def editor_start(start):
    return int(Decimal(str(start)).scaleb(2).to_integral_value(rounding=ROUND_CEILING)) / 100


def trim_minimum(start, end, unchanged_bounds=None):
    """Keep the original minimum only for unchanged legacy selections."""
    return MIN_CLIP_SECONDS if (start, end) == unchanged_bounds else MIN_TRIM_SECONDS


def trim_error(minimum):
    return f"Invalid trim: select at least {minimum:g} seconds within the source video."


def normalize_trim(start, end, duration, changed=None):
    limit = int(Decimal(str(duration)).scaleb(2).to_integral_value(rounding=ROUND_FLOOR))
    if limit < MIN_CLIP_CENTISECONDS:
        raise ValueError(f"Source video must be at least {MIN_CLIP_SECONDS:g} seconds long")
    a = int(Decimal(str(start)).scaleb(2).to_integral_value(rounding=ROUND_HALF_UP))
    b = int(Decimal(str(end)).scaleb(2).to_integral_value(rounding=ROUND_HALF_UP))
    a = max(0, min(a, limit - MIN_CLIP_CENTISECONDS))
    b = max(MIN_CLIP_CENTISECONDS, min(b, limit))
    if changed == "start":
        a = min(a, b - MIN_CLIP_CENTISECONDS)
    else:
        b = max(b, a + MIN_CLIP_CENTISECONDS)
    return a / 100, b / 100


def valid_trim(start, end, duration, *, minimum=MIN_CLIP_SECONDS):
    return (all(math.isfinite(v) for v in (start, end, duration))
            and 0 <= start and end <= duration
            and end - start >= minimum - 1e-9)


def adjust_trim_end(start, end, duration, delta, *, minimum=MIN_CLIP_SECONDS):
    """Move only End. A source too short at this Start requires a manual Start edit."""
    a, b = normalize_trim(start, end, duration)
    maximum = editor_duration(duration)
    return round(min(maximum, max(a + minimum, b + delta)), 2)
