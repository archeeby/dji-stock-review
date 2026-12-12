"""Local publishing batches and manually confirmed marketplace state."""

import csv
from collections import Counter
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from candidate_reviews import review_lock
from export_stock_platforms import write_csv
from stock.managed import REGISTRY_NAME, file_identity, load_registry_v2, remove_verified_managed_file
from stock.platforms import ADAPTERS, make_row
from stock.records import clean_keywords, load_records
from stock.staging import apply_sync
from workspace_paths import same_export

STATUSES = ("uploaded", "submitted", "published", "returned", "rejected")
MODERATION = STATUSES[2:]
POND5_PILOT = {
    "265453_DJI_0203_auto_03.mp4": "353527336",
    "265360_DJI_0194_auto_01.mp4": "353527340",
    "265330_DJI_0167_auto_04.mp4": "353527341",
    "264875_DJI_0123_auto_10.mp4": "353527343",
    "264695_DJI_0093_auto_09.mp4": "353527348",
}


def _read(path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"Unsafe publication file: {path}")
    def unique_keys(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError(f"Duplicate JSON keys in {path.name}")
        return result

    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_keys) if path.exists() else {}


def _save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", prefix=f".{path.name}-",
                            suffix=".tmp", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(value, handle, indent=2, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _review_fingerprint(record):
    review = {key: record["review"][key] for key in ("title", "description", "keywords", "start", "end")}
    return hashlib.sha256(json.dumps(review, sort_keys=True).encode()).hexdigest()


def _filename(name):
    return isinstance(name, str) and Path(name).name == name and name.lower().endswith(".mp4")


def _identity(value):
    return (isinstance(value, dict) and set(value) == {"device", "inode"}
            and all(type(v) is int and v >= 0 for v in value.values()))


def _price(value, adapter):
    if not value:
        return None
    if not getattr(adapter, "PRICE_LABEL", None):
        raise ValueError("This platform has no configured price field")
    try:
        amount = Decimal(value.strip())
        if not amount.is_finite() or amount <= 0 or amount.adjusted() > 8 or amount.as_tuple().exponent < -2:
            raise ValueError
        return format(amount, ".2f")
    except (InvalidOperation, ValueError):
        raise ValueError("Enter a positive price with at most two decimal places") from None


class Publishing:
    def __init__(self, root: Path, platform: str):
        self.root = root.resolve()
        self.platform = platform
        self.adapter = ADAPTERS[platform]
        self.ledger = self.root / "metadata" / "publications.json"
        self.folder = self.root / "platforms" / platform / "publishing-batch"
        self.manifest = self.folder / "batch.json"
        self.csv = self.folder / f"{platform}.csv"
        for path in (self.ledger.parent, self.folder, self.folder.parent, self.folder.parent.parent):
            if path.resolve() != path or (path.exists() and not path.is_dir()):
                raise ValueError(f"Unsafe publishing directory: {path}")

    def state(self):
        state = _read(self.ledger)
        if not isinstance(state, dict) or any(
            not isinstance(records, dict) or any(
                not isinstance(entry, dict) or entry.get("status") not in STATUSES
                or not _filename(entry.get("filename")) or not key.endswith("/" + entry["filename"])
                or any(not isinstance(value, str) for value in entry.values())
                for key, entry in records.items())
            for records in state.values()
        ):
            raise ValueError("Malformed publications.json")
        return state

    def batch(self):
        batch = _read(self.manifest)
        if not self.manifest.exists():
            return None
        if (not isinstance(batch, dict) or not isinstance(batch.get("id"), str)
                or type(batch.get("cancelled")) is not bool or not isinstance(batch.get("entries"), dict)
                or not batch["entries"]):
            raise ValueError("Malformed publishing batch manifest")
        names = set()
        columns = None
        for key, entry in batch["entries"].items():
            if (not isinstance(entry, dict) or not _filename(entry.get("filename"))
                    or not _filename(entry.get("original_filename")) or not _identity(entry.get("identity"))
                    or not isinstance(entry.get("row"), dict) or not isinstance(entry.get("source"), str)
                    or not isinstance(entry.get("review"), str)):
                raise ValueError("Malformed publishing batch entry")
            path = Path(entry["source"])
            row = entry["row"]
            if (len(path.parts) != 4 or path.parts[:2] != ("exports", "approved") or ".." in path.parts
                    or path.name != entry["original_filename"] or not key.endswith("/" + path.name)
                    or not row or next(iter(row.values())) != entry["filename"]
                    or not all(isinstance(value, str) for value in row.values())
                    or (columns is not None and columns != list(row)) or entry["filename"].casefold() in names):
                raise ValueError("Malformed publishing batch entry")
            columns = list(row)
            names.add(entry["filename"].casefold())
        return batch

    def records(self):
        approved = self.root / "exports" / "approved"
        records = {}
        for record in load_records(self.root, include_created=False):
            path, source = record["path"], record["source"]
            if (not _filename(record["filename"]) or path.resolve() != path
                    or not path.is_relative_to(approved) or not source.is_file()
                    or not source.resolve().is_relative_to(self.root / "originals")):
                continue
            manifest = _read(path.with_name(path.name + ".source.json"))
            stat = source.stat()
            review = record["review"]
            if not same_export(manifest, dict(source=str(source.resolve()), source_size=stat.st_size,
                                              source_mtime_ns=stat.st_mtime_ns, start=float(review["start"]),
                                              end=float(review["end"])), self.root):
                continue
            key = f"{source.name}/{record['filename']}"
            if key in records:
                raise ValueError(f"Ambiguous approved export: {key}")
            records[key] = record
        return records

    def media_issues(self, paths):
        validate = getattr(self.adapter, "publication_media_issues", None)
        return validate(paths) if validate else {}

    def eligible(self, records, state, batch=None, *, country=None, retry=False, price=None, exclusions=None):
        platform_state = state.get(self.platform, {})
        overrides = _read(self.root / "metadata" / "platform_category_overrides.json")
        if not isinstance(overrides, dict):
            raise ValueError("Malformed platform category overrides")
        special = getattr(self.adapter, "publishing_row", None)
        candidates = []
        for key, record in sorted(records.items()):
            status = platform_state.get(key, {}).get("status")
            if status != ("returned" if retry else None) or (batch and key in batch["entries"]):
                continue
            if self.platform == "pond5" and status is None and record["filename"] in POND5_PILOT:
                continue
            if country and record["location"].get("country") != country:
                continue
            row, filename, error = (special(record, clean_keywords(record["review"]["keywords"]), price)
                                    if special else make_row(self.platform, record, overrides))
            if error and exclusions is not None and self.platform == "shutterstock":
                exclusions[record["path"]] = error
            if error or not _filename(filename):
                continue
            candidates.append((key, record, row, filename))
        issues = self.media_issues([record["path"] for _, record, _, _ in candidates])
        if exclusions is not None:
            exclusions.update(issues)
        found, names = {}, set()
        for key, record, row, filename in candidates:
            if record["path"] in issues or filename.casefold() in names:
                continue
            names.add(filename.casefold())
            found[key] = dict(filename=filename, original_filename=record["filename"], row=row,
                              source=str(record["path"].relative_to(self.root)),
                              identity=file_identity(record["path"]), review=_review_fingerprint(record))
        return found

    def counts(self, records, state, batch=None, country=None, *, exclusions=None):
        return dict(eligible=len(self.eligible(records, state, batch, country=country, exclusions=exclusions)),
                    **Counter(row["status"] for row in state.get(self.platform, {}).values()))

    def prepare(self, count, *, country=None, retry=False, price=None):
        if type(count) is not int or count < 1:
            raise ValueError("Batch size must be positive")
        price = _price(price, self.adapter)
        with review_lock(self.ledger):
            state = self.state()
            if self.batch():
                raise ValueError("Finish or cancel the current batch first")
            if self.folder.exists() and any(not self._ignored_artifact(path) for path in self.folder.iterdir()):
                raise ValueError("Publishing folder contains files without a batch manifest")
            entries = self.eligible(self.records(), state, country=country, retry=retry, price=price)
            if len(entries) < count:
                raise ValueError(f"Only {len(entries)} eligible clips for this selection")
            batch = dict(id=uuid4().hex, cancelled=False, entries=dict(list(entries.items())[:count]))
            _save(self.manifest, batch)
            self._sync(batch, state)
            return batch

    def remaining(self, batch, state):
        statuses = state.get(self.platform, {})
        return {key: entry for key, entry in batch["entries"].items()
                if not batch["cancelled"] and (
                    statuses.get(key, {}).get("batch") != batch["id"]
                    or statuses[key]["status"] == "uploaded")}

    def _check_artifacts(self, batch):
        all_entries = {entry["filename"]: entry for entry in batch["entries"].values()}
        registry_path = self.folder / REGISTRY_NAME
        if registry_path.is_symlink():
            raise ValueError("Unsafe publishing registry")
        for name, identity in load_registry_v2(self.folder).items():
            if name not in all_entries or all_entries[name]["identity"] != identity:
                raise ValueError("Unexpected publishing registry entry")
        if self.csv.is_symlink() or (self.csv.exists() and not self.csv.is_file()):
            raise ValueError("Unexpected publishing CSV")
        if self.csv.exists():
            with self.csv.open(encoding="utf-8", newline="") as stream:
                reader = csv.DictReader(stream)
                rows = list(reader)
            expected = [entry["row"] for entry in all_entries.values()]
            legacy = getattr(self.adapter, "legacy_csv_row", None)
            if legacy and reader.fieldnames != list(expected[0]):
                # The manifest is committed first. Accept exact previous CSV rows
                # so regeneration can resume after an interrupted CSV write.
                expected = [legacy(row) for row in expected]
            previous = batch.get("previous_csv_rows", []) if self.platform == "shutterstock" else []
            if (reader.fieldnames != list(expected[0]) or not rows
                    or (any(row not in expected for row in rows)
                        and (not isinstance(previous, list) or any(row not in previous for row in rows)))
                    or len({next(iter(row.values())) for row in rows}) != len(rows)):
                raise ValueError("Publishing CSV has unexpected content")

    def _ignored_artifact(self, path):
        names = (f".{self.csv.name}-", f".{self.manifest.name}-", f".{REGISTRY_NAME}-")
        return (path.is_file() and not path.is_symlink()
                and (path.name == ".DS_Store" or (path.name.endswith(".tmp") and path.name.startswith(names))))

    def unexpected_files(self, remaining):
        allowed = {self.manifest.name, self.csv.name, REGISTRY_NAME}
        allowed.update(entry["filename"] for entry in remaining.values())
        return sorted(path.name for path in self.folder.iterdir()
                      if path.name not in allowed and not self._ignored_artifact(path))

    def changed_reviews(self, remaining, records):
        return any(key not in records or _review_fingerprint(records[key]) != entry["review"]
                   for key, entry in remaining.items())

    def ready(self, batch, state, records):
        if batch["cancelled"] or not self.csv.is_file():
            return False
        self._check_artifacts(batch)
        entries = self.remaining(batch, state)
        if self.unexpected_files(entries):
            return False
        with self.csv.open(encoding="utf-8", newline="") as stream:
            if list(csv.DictReader(stream)) != [entry["row"] for entry in entries.values()]:
                return False
        columns = getattr(self.adapter, "COLUMNS", ())
        if hasattr(self.adapter, "upgrade_csv_row") and any(tuple(entry["row"]) != columns
                                                           for entry in entries.values()):
            return False
        validate = getattr(self.adapter, "valid_csv_row", None)
        if validate and not all(validate(entry["row"]) for entry in entries.values()):
            return False
        return (not self.changed_reviews(entries, records)
                and all(self._verified(entry) for entry in entries.values())
                and not self.media_issues([self.root / entry["source"] for entry in entries.values()]))

    def _write_csv(self, entries):
        write_csv(self.csv, [entry["row"] for entry in entries.values()],
                  lineterminator=getattr(self.adapter, "CSV_LINETERMINATOR", "\r\n"))

    def regenerate_csv(self, batch_id):
        """Upgrade active adapter rows and CSV without running staging or updating the ledger."""
        upgrade = getattr(self.adapter, "upgrade_csv_row", None)
        if upgrade is None:
            raise ValueError("This platform does not support in-place CSV regeneration")
        with review_lock(self.ledger):
            batch, state = self.batch(), self.state()
            if not batch or batch["id"] != batch_id or batch["cancelled"]:
                raise ValueError("The active batch changed")
            remaining = self.remaining(batch, state)
            if (not remaining or self.unexpected_files(remaining)
                    or not all(self._verified(entry) for entry in remaining.values())
                    or self.changed_reviews(remaining, self.records())):
                raise ValueError("Verify the current approved exports and staged links before regenerating")
            self._check_artifacts(batch)
            overrides = _read(self.root / "metadata" / "platform_category_overrides.json")
            if not isinstance(overrides, dict):
                raise ValueError("Malformed platform category overrides")
            if self.platform == "shutterstock":
                # Keep the exact pre-write rows until both files are consistent.
                # Shutterstock changes values without changing the CSV header.
                if self.csv.exists():
                    with self.csv.open(encoding="utf-8", newline="") as stream:
                        batch["previous_csv_rows"] = list(csv.DictReader(stream))
                for entry in remaining.values():
                    entry["row"] = upgrade(entry["row"], entry["original_filename"], overrides)
            else:
                for entry in batch["entries"].values():
                    entry["row"] = upgrade(entry["row"], entry["original_filename"], overrides.get(self.platform))
            _save(self.manifest, batch)
            self._write_csv(remaining)
            if self.platform == "shutterstock" and "previous_csv_rows" in batch:
                del batch["previous_csv_rows"]
                _save(self.manifest, batch)

    def _verified(self, entry):
        source = self.root / entry["source"]
        return (source.resolve() == source and source.is_file()
                and file_identity(source) == entry["identity"] and self.staged(entry))

    def staged(self, entry):
        staged = self.folder / entry["filename"]
        return staged.is_file() and not staged.is_symlink() and file_identity(staged) == entry["identity"]

    def _sync(self, batch, state):
        self._check_artifacts(batch)
        remaining = self.remaining(batch, state)
        for key, entry in batch["entries"].items():
            if key not in remaining:
                remove_verified_managed_file(self.folder, entry["filename"], entry["identity"])
        if remaining:
            expected = {}
            for entry in remaining.values():
                source = self.root / entry["source"]
                if source.resolve() != source or file_identity(source) != entry["identity"]:
                    raise ValueError(f"Approved export changed: {entry['original_filename']}")
                destination = self.folder / entry["filename"]
                if destination.is_symlink():
                    raise ValueError(f"Unexpected staging symlink: {destination.name}")
                expected[entry["filename"]] = source
            apply_sync(self.folder, expected)
            self._write_csv(remaining)
        else:
            self.csv.unlink(missing_ok=True)
            (self.folder / REGISTRY_NAME).unlink(missing_ok=True)
            self.manifest.unlink()

    def update_batch(self, batch_id, action, keys=()):
        with review_lock(self.ledger):
            state = self.state()
            batch = self.batch()
            if not batch or batch["id"] != batch_id:
                raise ValueError("The active batch changed")
            if action == "cancel":
                batch["cancelled"] = True
                _save(self.manifest, batch)
            elif action in ("uploaded", "submitted"):
                remaining = self.remaining(batch, state)
                if not keys or not set(keys) <= remaining.keys():
                    raise ValueError("Choose only successfully processed files from the active batch")
                platform_state = state.setdefault(self.platform, {})
                for key in keys:
                    entry = remaining[key]
                    if not self.staged(entry):
                        raise ValueError(f"Staged file changed: {entry['filename']}")
                    previous = platform_state.get(key, {})
                    if previous.get("status") not in (None, "returned", "uploaded"):
                        raise ValueError("Publication status changed")
                    platform_state[key] = dict(previous, status=action, batch=batch_id,
                                               filename=entry["original_filename"])
                _save(self.ledger, state)
            elif action != "resume":
                raise ValueError("Unknown batch action")
            self._sync(batch, state)

    def moderate(self, key, status):
        if status not in MODERATION:
            raise ValueError("Unknown moderation status")
        with review_lock(self.ledger):
            state = self.state()
            entry = state.get(self.platform, {}).get(key)
            batch = self.batch()
            if (not entry or entry["status"] not in ("submitted", *MODERATION)
                    or (batch and key in self.remaining(batch, state))):
                raise ValueError("Only confirmed submissions outside the remaining batch can be moderated")
            entry["status"] = status
            _save(self.ledger, state)

    def submit_uploaded(self, keys):
        """Record later submission of uploads retained after batch cancellation."""
        with review_lock(self.ledger):
            state = self.state()
            entries = state.get(self.platform, {})
            batch = self.batch()
            remaining = self.remaining(batch, state) if batch else {}
            if not keys or any(key in remaining or entries.get(key, {}).get("status") != "uploaded"
                               for key in keys):
                raise ValueError("Choose recorded uploads outside the active batch")
            for key in keys:
                entries[key]["status"] = "submitted"
            _save(self.ledger, state)

    def register_pond5_pilot(self):
        if self.platform != "pond5":
            raise ValueError("The pilot belongs to Pond5")
        with review_lock(self.ledger):
            state = self.state()
            records = self.records()
            batch = self.batch()
            platform_state = state.setdefault(self.platform, {})
            for filename, item_id in POND5_PILOT.items():
                matches = [key for key, record in records.items() if record["filename"] == filename]
                if len(matches) != 1 or (batch and matches[0] in batch["entries"]):
                    raise ValueError(f"Pilot file must match one approved export outside the active batch: {filename}")
                key, = matches
                previous = platform_state.get(key)
                if previous:
                    if previous.get("item_id") != item_id:
                        raise ValueError(f"Conflicting publication record: {filename}")
                    continue
                platform_state[key] = dict(filename=filename, status="submitted", item_id=item_id)
            _save(self.ledger, state)
