"""Candidate-scoped review identity, status, and reversible JSON updates."""
import copy
from contextlib import contextmanager
import fcntl
import json
from pathlib import Path

from trim_bounds import trim_error, trim_minimum, valid_trim


def key_for(source, clip_id):
    return f"{Path(source).stem}_{clip_id}.mp4"


def get_review(reviews, source, clip_id):
    # Legacy bare candidate IDs are local to this source folder.
    return reviews.get(key_for(source, clip_id), reviews.get(clip_id, {}))


def review_status(review):
    status = review.get("status", "pending")
    return status if status in ("approved", "rejected") else "pending"


def status_label(status):
    return {"approved": "✅ Approved", "rejected": "❌ Rejected"}.get(status, "Pending")


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, indent=2, ensure_ascii=False))
    temp.replace(path)


@contextmanager
def review_lock(path):
    """Serialize review updates with CLI enrichment without locking readers."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield lock.fileno()


def save_review(path, source, clip_id, value):
    with review_lock(path):
        reviews = json.loads(path.read_text()) if path.is_file() else {}
        key = key_for(source, clip_id)
        previous = get_review(reviews, source, clip_id)
        trim_changed = any(field in value and value[field] != previous.get(field) for field in ("start", "end"))
        value = {**{field: previous[field] for field in ("start", "end") if field in previous}, **value}
        if review_status(value) == "approved" or trim_changed:
            _validate_saved_trim(path, source, clip_id, previous, value)
        # Snapshot the exact stored key, not a fallback record. Undo then restores
        # legacy data by removing the override, preserving the original JSON shape.
        action = {"key": key, "existed": key in reviews,
                  "previous_status": review_status(previous),
                  "previous": copy.deepcopy(reviews.get(key))}
        reviews[key] = copy.deepcopy(value)
        atomic_json(path, reviews)
        return action


def _validate_saved_trim(path, source, clip_id, previous, value):
    candidate_path = path.with_name("clip_candidates.json")
    candidate = {}
    duration = None
    if candidate_path.is_file():
        data = json.loads(candidate_path.read_text())
        if data["source"] != source:
            raise ValueError("Review source does not match the candidate list")
        candidate = next((clip for clip in data["clips"] if clip["id"] == clip_id), None)
        if candidate is None:
            raise ValueError(f"Unknown candidate: {clip_id}")
        duration = float(data["duration"])

    def bounds(review):
        return tuple(float(review.get(field, candidate.get(field))) for field in ("start", "end"))

    try:
        start, end = bounds(value)
    except (TypeError, ValueError) as error:
        raise ValueError("Both trim boundaries are required") from error
    preserve_previous = review_status(previous) == "approved" or (
        review_status(value) != "approved"
        and (review_status(previous) == "rejected" or {"start", "end"} <= previous.keys())
    )
    unchanged = None
    if preserve_previous:
        try:
            unchanged = bounds(previous)
        except (TypeError, ValueError):
            pass  # A malformed saved selection cannot exempt a new trim.
    minimum = trim_minimum(start, end, unchanged)
    # Standalone explicit trims can be checked for length even without source metadata.
    if not valid_trim(start, end, end if duration is None else duration, minimum=minimum):
        raise ValueError(trim_error(minimum))


def undo_review(path, action, preserve_edits=False):
    with review_lock(path):
        reviews = json.loads(path.read_text()) if path.is_file() else {}
        if preserve_edits:
            # Undo the decision while retaining the latest candidate edits, including
            # edits saved after the decision. Other candidate keys remain untouched.
            restored = copy.deepcopy(reviews.get(action["key"], {}))
            restored["status"] = action.get("previous_status", review_status(action["previous"] or {}))
            reviews[action["key"]] = restored
        elif action["existed"]:
            reviews[action["key"]] = action["previous"]
        else:
            reviews.pop(action["key"], None)
        atomic_json(path, reviews)
        return reviews.get(action["key"], {})
