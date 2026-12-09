from workspace_paths import REPO_ROOT, data_root, video_work_dir
import argparse
import json
import subprocess
import sys
from pathlib import Path

from candidate_reviews import atomic_json, get_review, key_for, review_lock, review_status
from geographic_enrichment import Overpass, enrich_metadata, review_with_enrichment, source_gps
from library_stats import load_json
from resolve_location import cached_location


def run(script, *arguments):
    command = [sys.executable, str(REPO_ROOT / script), *map(str, arguments)]
    print(f"\nRunning {script}", flush=True)
    subprocess.run(command, check=True)


def open_geo_lookup(root: Path, live: bool) -> Overpass | None:
    try:
        return Overpass(root / "metadata" / "geographic_lookup_cache.json", live)
    except (OSError, ValueError) as error:
        print(f"Geographic cache unavailable: {error}", flush=True)
        return None


def _read_record(path: Path) -> dict:
    try:
        record = load_json(path, {})
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def _current_stock(record: dict, clip: dict, explicit_location: str | None,
                   minimum_keywords: int = 1) -> bool:
    fields = record.get("metadata")
    if record.get("clip") != clip or not isinstance(fields, dict):
        return False
    words = fields.get("keywords")
    return (
        bool(fields.get("title")) and bool(fields.get("description"))
        and isinstance(words, (list, str)) and len(words) >= minimum_keywords
        and (explicit_location is None or record.get("location") == explicit_location)
    )


def _enrich_new_clip(path: Path, source: str, clip_id: str, generated: dict,
                     gps: tuple, lookup: Overpass, locality: dict) -> None:
    # Read again under the write lock before committing, since a reviewer can
    # approve or edit the candidate while an optional provider lookup runs.
    reviews = load_json(path, {})
    review = get_review(reviews, source, clip_id)
    if review_status(review) != "pending":
        return
    outcome = enrich_metadata(generated, review, gps, lookup, locality)
    if not outcome["proposal"]:
        return
    with review_lock(path):
        reviews = load_json(path, {})
        if get_review(reviews, source, clip_id) != review:
            print(f"{clip_id}: Geographic enrichment skipped (review changed)", flush=True)
            return
        reviews[key_for(source, clip_id)] = review_with_enrichment(review, outcome, "pipeline")
        atomic_json(path, reviews)
    print(f"{clip_id}: Geographic enrichment saved ({outcome['proposal']})", flush=True)


def process_video(video: Path, root: Path, location: str | None,
                  lookup: Overpass | None) -> None:
    video = video.resolve()
    if not video.is_file():
        raise FileNotFoundError(video)
    work = video_work_dir(video, root)
    work.mkdir(parents=True, exist_ok=True)

    motion = work / "camera_motion.json"
    composition = work / "composition_analysis.json"
    candidates = work / "clip_candidates.json"
    ai_dir = work / "ai"
    stock_dir = work / "stock_metadata"

    if not motion.exists():
        run("analyze_camera_motion_batch.py", video, motion)
    if not composition.exists():
        run("analyze_composition_batch.py", video, composition)
    if not candidates.exists():
        run("detect_scenes_v4_batch.py", composition, motion, candidates)

    data = json.loads(candidates.read_text())
    clips = data["clips"]
    if not clips:
        print("No suitable clips found")
        return

    explicit_location = location.strip() if location else None
    stock_paths = {clip["id"]: stock_dir / f"{clip['id']}.json" for clip in clips}
    new_ids = {clip_id for clip_id, path in stock_paths.items() if not path.exists()}
    # Match the metadata producer's completion gate before skipping generation.
    generate = any(not _current_stock(_read_record(stock_paths[clip["id"]]), clip,
                                      explicit_location, minimum_keywords=15)
                   for clip in clips)
    gps = None
    locality = {}
    if generate:
        try:
            gps = source_gps(video)
            locality, cached_label = cached_location(root, gps)
        except (OSError, ValueError, TypeError, AttributeError) as error:
            print(f"Cached GPS locality unavailable: {error}", flush=True)
            cached_label = None
        location = explicit_location or cached_label or "Unknown"
        print(f"Location: {location}", flush=True)

    for clip in clips:
        clip_id = clip["id"]
        ai_file = ai_dir / f"{clip_id}.json"
        ai_record = _read_record(ai_file)
        if (ai_record.get("clip") != clip or not ai_record.get("analysis")
                or ai_record.get("source") != data["source"]):
            run("analyze_auto_single_frame_batch.py", candidates, ai_dir, clip_id, "--video", video)
            ai_record = _read_record(ai_file)
        if ai_record.get("clip") != clip or not ai_record.get("analysis"):
            raise RuntimeError(f"Missing or outdated AI analysis: {clip_id}")

    if generate:
        options = [] if explicit_location else ["--keep-existing-location"]
        run("generate_stock_metadata_batch.py", candidates, ai_dir, stock_dir, "--location", location, *options)

    invalid = []
    for clip in clips:
        clip_id = clip["id"]
        record = _read_record(stock_paths[clip_id])
        if not _current_stock(record, clip, explicit_location):
            invalid.append(clip_id)
        elif clip_id in new_ids and gps and lookup is not None:
            try:
                _enrich_new_clip(work / "reviews.json", data["source"], clip_id,
                                 record["metadata"], gps, lookup, locality)
            except (OSError, ValueError, TypeError, AttributeError, KeyError) as error:
                print(f"{clip_id}: Geographic enrichment unavailable: {error}", flush=True)
    if invalid:
        raise RuntimeError(f"Invalid stock metadata: {', '.join(invalid)}")

    print(f"\nPipeline completed: {video.name}")
    print("MP4 export deferred until manual approval.")
    print(f"Metadata: {stock_dir}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("video", type=Path)
    parser.add_argument("--location", default=None)
    parser.add_argument("--geo-live", action="store_true", help="Allow up to four live Overpass requests.")
    args = parser.parse_args()
    root = data_root()
    process_video(args.video, root, args.location, open_geo_lookup(root, args.geo_live))


if __name__ == "__main__":
    main()
