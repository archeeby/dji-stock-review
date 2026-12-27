"""Local publishing batches and manually confirmed marketplace state."""

import csv
from collections import Counter
from contextlib import nullcontext
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import stat
from uuid import uuid4

from candidate_reviews import review_lock
from export_stock_platforms import write_csv
from stock.managed import REGISTRY_NAME, file_identity, load_registry_v2, remove_verified_managed_file
from stock.media import file_digest
from stock.platforms import PUBLISHING_ADAPTERS, make_row
from stock import renditions
from stock.records import clean_keywords, load_records
from stock.staging import apply_sync
from workspace_paths import relocated_source, same_export
from trim_bounds import valid_trim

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


def _review_fingerprint(record, *, trim_only=False):
    keys = ("start", "end") if trim_only else ("title", "description", "keywords", "start", "end")
    review = {key: record["review"][key] for key in keys}
    return hashlib.sha256(json.dumps(review, sort_keys=True).encode()).hexdigest()


def _filename(name):
    return isinstance(name, str) and Path(name).name == name and name.lower().endswith(".mp4")


def _identity(value):
    return (isinstance(value, dict) and set(value) == {"device", "inode"}
            and all(type(v) is int and v >= 0 for v in value.values()))


def _batch_token(value):
    return isinstance(value, str) and len(value) == 32 and all(c in "0123456789abcdef" for c in value)


def _file_stamp(path):
    stat = path.stat()
    # Hard linking changes ctime; it does not change the video input or output.
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]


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


class UnmanagedCSVError(ValueError):
    """The staged CSV cannot safely be replaced or removed."""


class Publishing:
    def __init__(self, root: Path, platform: str):
        self.root = root.resolve()
        self.platform = platform
        self.adapter = PUBLISHING_ADAPTERS[platform]
        self.profiles = getattr(self.adapter, "PROFILES", {})
        self.prepared_csv = getattr(self.adapter, "prepared_csv_rows", None)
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
        if self.profiles and (not _batch_token(batch["id"]) or not isinstance(batch.get("profile"), str)
                              or not isinstance(batch.get("profile_fingerprint"), str)):
            raise ValueError("Malformed profiled batch manifest")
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
            if self.profiles:
                if not isinstance(entry.get("input"), list):
                    raise ValueError("Malformed profiled batch input record")
                media = entry.get("media")
                if media is not None and (not isinstance(media, dict)
                        or media.get("kind") not in ("passthrough", "rendered")
                        or not _identity(media.get("identity"))
                        or not isinstance(media.get("output"), list)
                        or ("pending" in media and media["pending"] is not True)):
                    raise ValueError("Malformed profiled batch media record")
                work = entry.get("work")
                if work is not None and (not isinstance(work, dict) or not _batch_token(work.get("name"))
                                         or not _identity(work.get("identity"))):
                    raise ValueError("Malformed profiled batch work record")
            columns = list(row)
            names.add(entry["filename"].casefold())
        return batch

    def records(self, entries=None):
        approved = self.root / "exports" / "approved"
        records = {}
        selected = None if entries is None else {self.root / e["source"] for e in entries.values()}
        for record in load_records(self.root, include_created=False, selected=selected):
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
            if self.profiles:
                filename = record["filename"]
                row, error = {"Filename": filename}, None
            else:
                row, filename, error = (special(record, clean_keywords(record["review"]["keywords"]), price)
                                        if special else make_row(self.platform, record, overrides))
            if error or not _filename(filename):
                if exclusions is not None:
                    exclusions[record["path"]] = error or "Invalid staging filename"
                continue
            candidates.append((key, record, row, filename))
        issues = self.media_issues([record["path"] for _, record, _, _ in candidates])
        if exclusions is not None:
            exclusions.update(issues)
        found, names = {}, set()
        for key, record, row, filename in candidates:
            if record["path"] in issues:
                continue
            if filename.casefold() in names:
                if exclusions is not None:
                    exclusions[record["path"]] = f"Duplicate staging filename: {filename}"
                continue
            names.add(filename.casefold())
            found[key] = dict(filename=filename, original_filename=record["filename"], row=row,
                              source=str(record["path"].relative_to(self.root)),
                              identity=file_identity(record["path"]), review=_review_fingerprint(record, trim_only=bool(self.profiles)))
        return found

    def counts(self, records, state, batch=None, country=None, *, exclusions=None):
        return dict(eligible=len(self.eligible(records, state, batch, country=country, exclusions=exclusions)),
                    **Counter(row["status"] for row in state.get(self.platform, {}).values()))

    def _profile_lock(self):
        return review_lock(self.folder.parent / "preparation.json") if self.profiles else nullcontext()

    def prepare(self, count, *, country=None, retry=False, price=None, profile=None, progress=None):
        if type(count) is not int or count < 1:
            raise ValueError("Batch size must be positive")
        if self.profiles and profile not in self.profiles:
            raise ValueError("Select an available marketplace video profile")
        price = _price(price, self.adapter)
        with self._profile_lock() as lock_fd:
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
                if self.profiles:
                    batch.update(profile=profile, profile_fingerprint=self.profiles[profile].fingerprint())
                    for entry in batch["entries"].values():
                        entry["input"] = self._inputs(entry)[3]
                _save(self.manifest, batch)
                if not self.profiles:
                    self._sync(batch, state)
            if self.profiles:
                self._prepare_media(batch, state, progress, lock_fd)
            return batch

    def retry_preparation(self, batch_id, progress=None):
        if not self.profiles:
            raise ValueError("This platform does not render batch media")
        with self._profile_lock() as lock_fd:
            batch = self.batch()
            if not batch or batch["id"] != batch_id or batch["cancelled"]:
                raise ValueError("The active batch changed")
            self._prepare_media(batch, self.state(), progress, lock_fd)
            return batch

    def _rendition_folder(self, batch):
        folder = self.folder.parent / ".renditions" / batch["id"]
        if not _batch_token(batch["id"]) or any(p.is_symlink() for p in (folder.parent, folder)):
            raise ValueError("Unsafe batch rendition directory")
        return folder

    def _profile(self, batch):
        profile = self.profiles.get(batch["profile"])
        if profile is None or profile.fingerprint() != batch["profile_fingerprint"]:
            raise ValueError("Marketplace profile changed; cancel and prepare a new batch")
        return profile

    def _inputs(self, entry):
        approved = self.root / entry["source"]
        spec = _read(approved.with_name(approved.name + ".source.json"))
        original = relocated_source(spec.get("source", ""), self.root).resolve()
        if not original.is_file() or not original.is_relative_to(self.root / "originals"):
            raise ValueError(f"Original is missing or outside originals/: {entry['original_filename']}")
        stat = original.stat()
        start, end = spec.get("start"), spec.get("end")
        if (type(start) not in (int, float) or type(end) not in (int, float)
                or not valid_trim(start, end, end)
                or not same_export(spec, dict(source=str(original), source_size=stat.st_size,
                                              source_mtime_ns=stat.st_mtime_ns, start=start, end=end), self.root)):
            raise ValueError(f"Original or approved trim specification changed: {approved.name}")
        if approved.resolve() != approved or file_identity(approved) != entry["identity"]:
            raise ValueError(f"Approved export changed: {approved.name}")
        # Ignore descriptive metadata; include approved rendering provenance.
        media_spec = {key: value for key, value in spec.items() if key != "metadata"}
        digest = hashlib.sha256(json.dumps(media_spec, sort_keys=True).encode()).hexdigest()
        return original, approved, spec, [
            str(original), [*_file_stamp(original), stat.st_ctime_ns], _file_stamp(approved), digest,
        ]

    def _media_source(self, batch, entry):
        if entry["media"]["kind"] == "passthrough":
            return self.root / entry["source"]
        return self._rendition_folder(batch) / entry["filename"]

    def _media_current(self, batch, entry):
        media = entry.get("media")
        if not media or "pending" in media:
            return False
        path = self._media_source(batch, entry)
        return (path.is_file() and not path.is_symlink() and file_identity(path) == media["identity"]
                and _file_stamp(path) == media["output"] and self._inputs(entry)[3] == entry["input"])

    def _prepare_media(self, batch, state, progress, lock_fd):
        profile = self._profile(batch)
        self._check_artifacts(batch)
        remaining = self.remaining(batch, state)
        if self.unexpected_files(remaining):
            raise ValueError("Publishing folder contains unmanaged files")
        records = self.records(remaining)
        if self.changed_reviews(remaining, records):
            raise ValueError("Verify the current approvals and original footage before preparing media")
        digests = {}

        def original_digest(path):
            key = path, tuple(_file_stamp(path))
            if key not in digests:
                digests[key] = file_digest(path)
            return digests[key]

        for index, entry in enumerate(remaining.values(), 1):
            def report(stage: str) -> None:
                if progress:
                    progress(index - 1, len(remaining), f"{entry['filename']} · {stage}")

            report("Checking inputs")
            original, approved, spec, stamp = self._inputs(entry)
            if entry["input"] != stamp:
                raise ValueError(f"Media inputs changed; cancel and prepare again: {approved.name}")
            media = entry.get("media")
            if media:
                if "pending" in media:
                    self._finish_rendition(batch, entry)
                if entry.get("media"):
                    if self._media_current(batch, entry):
                        report("Reusing prepared media")
                        continue
                    raise ValueError(f"Prepared media changed; cancel and prepare again: {approved.name}")
            self._clean_work(batch, entry)
            try:
                renditions.validate(approved, profile)
            except ValueError:
                self._render_entry(batch, entry, original, approved, spec, stamp, profile, original_digest, lock_fd, report)
            else:
                if self._inputs(entry)[3] != stamp:
                    raise ValueError(f"Approved export changed during preparation: {approved.name}")
                report("Using compatible approved export")
                entry["media"] = dict(kind="passthrough", identity=file_identity(approved),
                                      output=_file_stamp(approved))
                _save(self.manifest, batch)
        with review_lock(self.ledger):
            if self.changed_reviews(remaining, self.records(remaining)):
                raise ValueError("Approvals changed during preparation")
            if not all(self._media_current(batch, entry) for entry in remaining.values()):
                raise ValueError("Media changed before staging; cancel and prepare again")
            if progress and self.prepared_csv:
                progress(len(remaining), len(remaining), "Verifying metadata and writing CSV")
            self._sync(batch, self.state())
        if progress:
            progress(len(remaining), len(remaining), "Media prepared")

    def _work_path(self, batch, entry):
        info = entry["work"]
        path = self._rendition_folder(batch) / info["name"]
        try:
            details = path.lstat()
        except FileNotFoundError:
            return path
        if not stat.S_ISDIR(details.st_mode) or info["identity"] != {
            "device": details.st_dev, "inode": details.st_ino,
        }:
            raise ValueError(f"Marketplace work directory was replaced: {path.name}")
        return path

    def _clean_work(self, batch, entry):
        if not entry.get("work"):
            return
        work = self._work_path(batch, entry)
        if work.exists():
            names = {"render.mp4", "pass-0.log", "pass-0.log.temp",
                     "pass-0.log.mbtree", "pass-0.log.mbtree.temp",
                     "render.pts", "legacy.mp4", "legacy-0.pts", "legacy-1.pts"}
            files = list(work.iterdir())
            if any(path.name not in names or not stat.S_ISREG(path.lstat().st_mode) for path in files):
                raise ValueError(f"Marketplace work directory contains unmanaged files: {work}")
            for path in files:
                path.unlink()
            work.rmdir()
        del entry["work"]

    def _render_entry(self, batch, entry, original, approved, spec, stamp, profile, original_digest, lock_fd, report):
        folder = self._rendition_folder(batch)
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / entry["filename"]
        if target.exists() or target.is_symlink():
            raise ValueError(f"Unmanaged rendition already exists: {target.name}")
        work = folder / uuid4().hex
        work.mkdir(mode=0o700)
        work_stat = work.stat()
        entry["work"] = dict(name=work.name, identity=dict(device=work_stat.st_dev, inode=work_stat.st_ino))
        _save(self.manifest, batch)
        output = work / "render.mp4"
        try:
            renditions.render(original, approved, spec, profile, output, original_digest,
                              lock_fd=lock_fd, progress=report)
            if self._inputs(entry)[3] != stamp:
                raise ValueError(f"Original or approval changed during rendering: {approved.name}")
        except Exception:
            self._clean_work(batch, entry)
            _save(self.manifest, batch)
            raise
        entry["media"] = dict(kind="rendered", identity=file_identity(output),
                              output=_file_stamp(output), pending=True)
        _save(self.manifest, batch)
        self._finish_rendition(batch, entry)

    def _finish_rendition(self, batch, entry):
        media = entry["media"]
        target = self._rendition_folder(batch) / entry["filename"]
        if not target.exists() and not target.is_symlink():
            output = self._work_path(batch, entry) / "render.mp4"
            if file_identity(output) != media["identity"] or _file_stamp(output) != media["output"]:
                raise ValueError(f"Pending rendition was replaced: {target.name}")
            os.link(output, target)
        if target.is_symlink() or file_identity(target) != media["identity"] or _file_stamp(target) != media["output"]:
            raise ValueError(f"Rendition was replaced: {target.name}")
        self._clean_work(batch, entry)
        del media["pending"]
        _save(self.manifest, batch)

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
            if name not in all_entries or self._staged_identity(all_entries[name]) != identity:
                raise ValueError("Unexpected publishing registry entry")
        if self.prepared_csv:
            return self._managed_csv(batch)
        if self.csv.is_symlink() or (self.csv.exists() and not self.csv.is_file()):
            raise ValueError("Unexpected publishing CSV")
        if self.csv.exists():
            if self.profiles:
                raise ValueError("Unexpected marketplace CSV for manual metadata workflow")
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
        return any(key not in records or _review_fingerprint(records[key], trim_only=bool(self.profiles)) != entry["review"]
                   for key, entry in remaining.items())

    def media_ready(self, batch, state, records):
        """Check profiled media independently of descriptive metadata changes."""
        entries = self.remaining(batch, state)
        try:
            self._profile(batch)
            return bool(entries and not self.unexpected_files(entries)
                        and not self.changed_reviews(entries, records)
                        and all(self._media_current(batch, entry) and self.staged(entry)
                                for entry in entries.values()))
        except (OSError, ValueError):
            return False

    @staticmethod
    def _csv_identity(path: Path) -> dict:
        return dict(stamp=_file_stamp(path), sha256=file_digest(path))

    def _managed_csv(self, batch: dict) -> dict | None:
        if self.csv.is_symlink() or (self.csv.exists() and not self.csv.is_file()):
            raise UnmanagedCSVError("Unsafe CSV path. Move it out of the batch folder before retrying.")
        if not self.csv.exists():
            return None
        current = self._csv_identity(self.csv)
        if current not in (batch.get("csv_file"), batch.get("previous_csv_file")):
            raise UnmanagedCSVError("Unmanaged or changed CSV. Move it out of the batch folder before retrying.")
        return current

    @staticmethod
    def _csv_inputs(entries: dict, records: dict) -> str:
        # Dates and speed are bound to the verified original and media stamps.
        values = [(key, entry["filename"], records[key]["location"].get("country"),
                   [records[key]["review"].get(field) for field in ("description", "title", "keywords")])
                  for key, entry in entries.items()]
        return hashlib.sha256(json.dumps(values).encode()).hexdigest()

    def _publish_prepared_csv(self, batch, state):
        entries = self.remaining(batch, state)
        records = self.records(entries)
        if not self.media_ready(batch, state, records):
            raise ValueError("Verify staged media, approvals and required title, description and keywords "
                             "before regenerating the CSV")
        rows = self.prepared_csv(self.folder, entries, records)
        inputs = self._csv_inputs(entries, records)

        def remember(temporary: Path) -> None:
            # Commit both identities before the atomic rename. Either version
            # can be present after interruption, but only the new one is ready.
            current = self.records(entries)
            if not self.media_ready(batch, state, current) or inputs != self._csv_inputs(entries, current):
                raise ValueError("Media or metadata changed during CSV creation. Regenerate CSV.")
            previous = self._check_artifacts(batch)
            if previous:
                batch["previous_csv_file"] = previous
            else:
                batch.pop("previous_csv_file", None)
            batch["csv_file"] = self._csv_identity(temporary)
            batch["csv_inputs"] = inputs
            _save(self.manifest, batch)
            if self._managed_csv(batch) != previous:
                raise UnmanagedCSVError("CSV changed during regeneration. Check the batch folder.")

        write_csv(self.csv, rows, before_replace=remember)
        if batch.pop("previous_csv_file", None) is not None:
            _save(self.manifest, batch)

    def ready(self, batch, state, records):
        if self.profiles:
            receipt = self._check_artifacts(batch)
            if not self.media_ready(batch, state, records):
                return False
            return not self.prepared_csv or (
                receipt is not None and receipt == batch.get("csv_file")
                and self._csv_inputs(self.remaining(batch, state), records) == batch.get("csv_inputs"))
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
        if self.prepared_csv:
            with self._profile_lock(), review_lock(self.ledger):
                batch = self.batch()
                if not batch or batch["id"] != batch_id or batch["cancelled"]:
                    raise ValueError("The active batch changed")
                self._check_artifacts(batch)
                self._publish_prepared_csv(batch, self.state())
            return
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

    def _staged_identity(self, entry):
        if self.profiles:
            return (entry.get("media") or {}).get("identity")
        return entry["identity"]

    def staged(self, entry):
        staged = self.folder / entry["filename"]
        if not staged.is_file() or staged.is_symlink() or file_identity(staged) != self._staged_identity(entry):
            return False
        return not self.profiles or ("pending" not in entry["media"] and _file_stamp(staged) == entry["media"]["output"])

    def _sync(self, batch, state):
        self._check_artifacts(batch)
        remaining = self.remaining(batch, state)
        for key, entry in batch["entries"].items():
            if key not in remaining:
                identity = self._staged_identity(entry)
                if identity is not None:
                    remove_verified_managed_file(self.folder, entry["filename"], identity)
                if self.profiles and (media := entry.get("media")) and media["kind"] == "rendered":
                    folder = self._rendition_folder(batch)
                    remove_verified_managed_file(folder, entry["filename"], identity)
                if self.profiles:
                    self._clean_work(batch, entry)
        if remaining:
            expected = {}
            for entry in remaining.values():
                if self.profiles:
                    if not entry.get("media") or "pending" in entry["media"]:
                        continue
                    source = self._media_source(batch, entry)
                    if ((self.folder / entry["filename"]).is_symlink()
                            or source.is_symlink() or file_identity(source) != self._staged_identity(entry)):
                        raise ValueError(f"Prepared media changed: {entry['filename']}")
                    expected[entry["filename"]] = source
                    continue
                source = self.root / entry["source"]
                if source.resolve() != source or file_identity(source) != entry["identity"]:
                    raise ValueError(f"Approved export changed: {entry['original_filename']}")
                destination = self.folder / entry["filename"]
                if destination.is_symlink():
                    raise ValueError(f"Unexpected staging symlink: {destination.name}")
                expected[entry["filename"]] = source
            apply_sync(self.folder, expected)
            if self.prepared_csv and len(expected) == len(remaining):
                self._publish_prepared_csv(batch, state)
            elif not self.profiles:
                self._write_csv(remaining)
        else:
            if self.prepared_csv:
                self._check_artifacts(batch)
            self.csv.unlink(missing_ok=True)
            (self.folder / REGISTRY_NAME).unlink(missing_ok=True)
            if self.profiles:
                folder = self._rendition_folder(batch)
                if folder.is_dir() and not any(folder.iterdir()):
                    folder.rmdir()
            self.manifest.unlink()

    def update_batch(self, batch_id, action, keys=()):
        with self._profile_lock(), review_lock(self.ledger):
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
