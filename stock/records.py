"""Shared approved-clip discovery and metadata preparation.

Preserves the original exporter behavior.
No video conversion, AI analysis or metadata modification.
"""
from workspace_paths import relocated_source

import json
from functools import lru_cache
from pathlib import Path
from resolve_location import get_gps

def read_json(path, default=None):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default


def get_source_date(video):
    from datetime import datetime
    """Read recording date from original DJI MP4."""
    import subprocess

    if not video.is_file():
        return ''

    result = subprocess.run(
        ['exiftool', '-s3', '-CreateDate', str(video)],
        capture_output=True,
        text=True,
        check=True,
    )

    value = result.stdout.strip()
    try:
        return datetime.strptime(
            value, '%Y:%m:%d %H:%M:%S'
        ).strftime('%Y-%m-%d')
    except ValueError:
        return ''


@lru_cache(maxsize=1024)
def _source_gps(video, source_mtime, source_size, enrichment_mtime):
    return get_gps(video)


def load_records(root, *, include_created=True, selected=None):
    base = root / 'exports' / 'approved'
    location_cache = read_json(
        root / 'metadata' / 'location_details_cache.json', {}
    )
    if not isinstance(location_cache, dict):
        location_cache = {}
    locations = {}
    folders = base.iterdir() if base.exists() else []
    if selected is not None:
        folders = {path.parent for path in selected}
    for folder in sorted(folders):
        if not folder.is_dir():
            continue
        reviews = read_json(root / 'metadata' / 'videos' / folder.name / 'reviews.json', {})
        if not isinstance(reviews, dict):
            continue
        for filename, review in sorted(reviews.items()):
            if not isinstance(review, dict) or review.get('status') != 'approved':
                continue
            mp4 = folder / filename
            if selected is not None and mp4 not in selected:
                continue
            if not mp4.is_file() or mp4.stat().st_size == 0:
                print(f'SKIP missing MP4: {mp4}')
                continue
            manifest = read_json(folder / (filename + '.source.json'))
            if not isinstance(manifest, dict):
                print(f'SKIP missing source manifest: {mp4}')
                continue
            try:
                if any(abs(float(manifest[k]) - float(review[k])) > 0.02 for k in ('start', 'end')):
                    print(f'SKIP source time mismatch: {mp4}')
                    continue
            except (KeyError, TypeError, ValueError):
                print(f'SKIP invalid time values: {mp4}')
                continue
            # Active batches can repair descriptive metadata without losing media.
            if selected is None and not all(str(review.get(k, '')).strip() for k in ('title', 'description', 'keywords')):
                print(f'SKIP incomplete metadata: {mp4}')
                continue
            source_video = relocated_source(str(manifest.get('source', '')), root)
            if source_video not in locations and source_video.is_file():
                try:
                    stat = source_video.stat()
                    enrichment = root / 'metadata' / 'source_enrichment' / (source_video.stem + '.json')
                    gps = _source_gps(source_video, stat.st_mtime_ns, stat.st_size,
                                      enrichment.stat().st_mtime_ns if enrichment.is_file() else None)
                    if gps:
                        key = f'{gps[0]:.4f},{gps[1]:.4f}'
                        locations[source_video] = location_cache.get(key, {})
                except Exception as exc:
                    print(f'WARNING location lookup: {source_video.name}: {exc}')

            location = locations.get(source_video, {})
            yield {
                'path': mp4,
                'filename': filename,
                'review': review,
                'source': source_video,
                'created': get_source_date(source_video) if include_created else '',
                'location': location if isinstance(location, dict) else {},
            }


def clean_keywords(value):
    parts = value if isinstance(value, list) else str(value).split(',')
    out, seen = [], set()
    for part in parts:
        word = str(part).strip()
        if word and word.casefold() not in seen:
            out.append(word)
            seen.add(word.casefold())
    return out[:50]
