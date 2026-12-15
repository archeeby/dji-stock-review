"""Provisional iStock technical preparation. Metadata is entered manually in ESP."""

from stock.renditions import Encoding, VideoProfile

LABEL = "iStock"
PUBLISHING_NOTE = (
    "Technical preparation only. Confirm the current Creative Video requirements before use. "
    "Enter contributor-authored metadata manually in ESP."
)
FULL_HD = VideoProfile(
    "Full HD", 1, 1920, 1080,
    (Encoding("h264", "libx264", "High", 30_000_000, "avc1", passes=2),
     Encoding("hevc", "libx265", "Main", 12_000_000, "hvc1")),
)
PROFILES = {"full-hd": FULL_HD}
