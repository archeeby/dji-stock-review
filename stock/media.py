"""Read-only video duration checks shared by export and publishing."""

from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
import hashlib
import json
import subprocess


def file_digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def probe_video(path):
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=codec_name,avg_frame_rate,duration,duration_ts,time_base,nb_frames:"
         "format=format_name,duration:format_tags=major_brand,comment,creation_time",
         "-of", "json", str(path)],
        capture_output=True, check=True, timeout=15,
    )
    try:
        info = json.loads(result.stdout)
        video, = info["streams"]
        duration = (Fraction(video["duration_ts"]) * Fraction(video["time_base"])
                    if "duration_ts" in video else Fraction(video["duration"]))
        if duration <= 0:
            raise ValueError
        return video, info["format"], duration
    except (ValueError, KeyError, TypeError, ZeroDivisionError, OverflowError) as error:
        raise ValueError(f"Unable to verify video duration for {path.name}") from error


def duration_issue(duration, minimum, maximum):
    if not minimum <= duration <= maximum:
        measured = f"{float(duration):.9f}".rstrip("0").rstrip(".")
        return f"Video duration is {measured} s. Required range is {minimum:g}–{maximum:g} s."
    return None


def media_issues(paths, validate):
    def check(path):
        try:
            stat = path.stat()
            return validate(path, stat.st_size, stat.st_mtime_ns, stat.st_ino)
        except (OSError, ValueError, subprocess.SubprocessError):
            return "Unable to verify video duration with ffprobe"

    with ThreadPoolExecutor(max_workers=6) as pool:
        return {path: reason for path, reason in zip(paths, pool.map(check, paths)) if reason}
