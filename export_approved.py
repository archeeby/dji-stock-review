from workspace_paths import data_root, same_export
import csv
from fractions import Fraction
from functools import lru_cache
import hashlib
from tempfile import TemporaryDirectory
import json
import subprocess
import sys
from pathlib import Path
from candidate_reviews import atomic_json, key_for, get_review, review_status
from stock.media import file_digest, probe_video
from trim_bounds import MIN_CLIP_SECONDS, valid_trim

ROOT = data_root()
WORK = ROOT / "metadata" / "videos"
ORIGINALS = ROOT / "originals"
DEST = ROOT / "exports" / "approved"

RENDER_REVISION = 1
OUTPUT_TRIM = "output"
PTS_TRIM = "source-pts"
TRIM_MODES = (OUTPUT_TRIM, PTS_TRIM)


def render_command(source, start, end, mode, output_args, *, video_filter=None):
    """Use the same original stream and frame selection for both export paths."""
    ffmpeg = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
    if mode == OUTPUT_TRIM:
        inputs = ["-i", str(source), "-ss", str(start), "-t", str(end - start)]
        filters = []
    elif mode == PTS_TRIM:
        inputs = ["-copyts", "-start_at_zero", "-ss", str(start), "-i", str(source)]
        filters = [f"trim=start={start}:end={end}", "setpts=PTS-STARTPTS"]
    else:
        raise ValueError(f"Unknown approved trim mode: {mode}")
    if video_filter:
        filters.append(video_filter)
    return [*ffmpeg, *inputs, *(["-vf", ",".join(filters)] if filters else []),
            "-map", "0:v:0", "-an", "-fps_mode", "passthrough", *output_args]


@lru_cache(maxsize=1)
def frame_stats_supported():
    with subprocess.Popen(["ffmpeg", "-hide_banner", "-h", "full"],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        return b"-stats_enc_pre_fmt" in process.communicate()[0]


def frame_stats_args(path):
    return ["-stats_enc_pre", str(path), "-stats_enc_pre_fmt", "{ptsi} {tbi}"]


def frame_signature(path):
    try:
        pairs = (line.split() for line in path.read_text().splitlines())
        timestamps = [int(pts) * Fraction(base) for pts, base in pairs]
        if not timestamps or any(a >= b for a, b in zip(timestamps, timestamps[1:])):
            return None
        return hashlib.sha256("\n".join(map(str, timestamps)).encode()).hexdigest()
    except (OSError, ValueError, ZeroDivisionError):
        return None


def approved_output_args(target: Path) -> list[str]:
    return ["-c:v", "libx264", "-preset", "fast", "-crf", "17",
            "-pix_fmt", "yuv420p", str(target)]


def render_approved(source, start, end, target, filename, stats):
    output_args = approved_output_args(target)
    for mode in TRIM_MODES:
        subprocess.run(render_command(source, start, end, mode,
                                      [*(frame_stats_args(stats) if stats else []), *output_args]), check=True)
        _, _, duration = probe_video(target)
        if duration >= MIN_CLIP_SECONDS:
            return mode
        # The output-side cutoff can omit an in-range frame. Retry in source PTS space.
    raise ValueError(f"{filename} would export at {float(duration):.6f} s. "
                     f"Adjust the approved trim to provide at least {MIN_CLIP_SECONDS:g} seconds.")


def export(folder):
    work = WORK / folder
    candidates = json.loads((work / "clip_candidates.json").read_text())
    reviews_path = work / "reviews.json"
    reviews = json.loads(reviews_path.read_text()) if reviews_path.exists() else {}

    source_name = candidates["source"]
    matches = list(ORIGINALS.rglob(source_name))
    if len(matches) != 1:
        raise RuntimeError(f"Expected one original for {source_name}, found {len(matches)}")
    source = matches[0]
    source_stat = source.stat()
    source_digest = None

    output = DEST / folder
    output.mkdir(parents=True, exist_ok=True)

    rows = []
    total_clips = len(candidates["clips"])
    completed_clips = 0

    def report_progress(clip_id):
        nonlocal completed_clips
        completed_clips += 1
        print(
            f"PROGRESS|{completed_clips}|{total_clips}|{clip_id}",
            flush=True,
        )

    for clip in candidates["clips"]:
        clip_id = clip["id"]
        key = key_for(source_name, clip_id)
        review = get_review(reviews, source_name, clip_id)
        if review_status(review) != "approved":
            for path in (
                output / key,
                output / (key + ".source.json"),
            ):
                if path.is_file():
                    path.unlink()
                    print(f"REMOVED inactive export: {path.name}")
            report_progress(clip_id)
            continue

        start = float(review.get("start", clip["start"]))
        end = float(review.get("end", clip["end"]))
        if not valid_trim(start, end, float(candidates["duration"])):
            raise ValueError(f"Invalid boundaries for {clip_id}: {start}–{end}")

        metadata_file = work / "stock_metadata" / f"{clip_id}.json"
        record = json.loads(metadata_file.read_text())
        metadata = record["metadata"]

        title = review.get("title", metadata.get("title", "")).strip()
        description = review.get("description", metadata.get("description", "")).strip()
        keywords = review.get("keywords", ", ".join(metadata.get("keywords", [])))
        if isinstance(keywords, list):
            keywords = ", ".join(keywords)
        keywords = keywords.strip()

        if not title or not description or not keywords:
            raise ValueError(f"Missing metadata for {clip_id}")

        filename = key
        target = output / filename
        manifest = output / (filename + ".source.json")
        spec = {
            "source": str(source.resolve()),
            "source_size": source_stat.st_size,
            "source_mtime_ns": source_stat.st_mtime_ns,
            "start": start,
            "end": end,
        }

        current = {"Title": title, "Description": description, "Keywords": keywords}
        existing = json.loads(manifest.read_text()) if manifest.exists() else None
        if target.exists() and same_export(existing, spec, ORIGINALS.parent):
            if existing.get("metadata") != current:
                atomic_json(manifest, dict(existing, metadata=current))
            print(f"SKIP unchanged: {filename}", flush=True)
        else:
            if target.exists() and existing is None:
                raise RuntimeError(f"Existing MP4 without manifest: {target}")

            temporary = output / (filename + ".partial.mp4")
            temporary.unlink(missing_ok=True)
            try:
                with TemporaryDirectory() as workdir:
                    stats = Path(workdir) / "frames" if frame_stats_supported() else None
                    mode = render_approved(source, start, end, temporary, filename, stats)
                    signature = frame_signature(stats) if stats else None
                if source_digest is None:
                    source_digest = file_digest(source)
                current_stat = source.stat()
                if (source_stat.st_dev, source_stat.st_ino, source_stat.st_size,
                    source_stat.st_mtime_ns, source_stat.st_ctime_ns) != (
                    current_stat.st_dev, current_stat.st_ino, current_stat.st_size,
                    current_stat.st_mtime_ns, current_stat.st_ctime_ns):
                    raise ValueError(f"Original changed while exporting: {source.name}")
                rendering = dict(revision=RENDER_REVISION, mode=mode,
                                 original_sha256=source_digest, video_sha256=file_digest(temporary),
                                 frame_signature=signature)
                temporary.replace(target)
                atomic_json(manifest, dict(spec, metadata=current, rendering=rendering))
            finally:
                temporary.unlink(missing_ok=True)
            print(f"EXPORTED: {filename}", flush=True)

        report_progress(clip_id)

        rows.append({"Filename": filename, **current})

    csv_file = output / "approved_metadata.csv"
    temporary_csv = output / "approved_metadata.csv.tmp"
    with temporary_csv.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f, fieldnames=["Filename", "Title", "Description", "Keywords"]
        )
        writer.writeheader()
        writer.writerows(rows)
    temporary_csv.replace(csv_file)

    print(f"Approved clips: {len(rows)}")
    print(f"Output: {output}")

if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python export_approved.py <video_folder>")
    export(sys.argv[1])
