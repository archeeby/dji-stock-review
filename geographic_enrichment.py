"""Conservative, opt-in geographic enrichment for existing stock candidates."""

import argparse
import csv
import json
import re
import shutil
import subprocess
import sys
import time
from collections import defaultdict
from datetime import datetime
from http.client import HTTPException
from itertools import islice
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from candidate_reviews import atomic_json, get_review, key_for, review_lock, review_status
from library_stats import get_library_stats, load_json
from resolve_location import _key, get_gps, valid_gps
from workspace_paths import data_root, same_export

ENDPOINT = "https://ovp.dresel.systems/api/interpreter"
USER_AGENT = "DroneStockLocal/1.1 (+https://github.com/archeeby/dji-stock-review)"
MAX_REQUESTS = 4
BULK_BATCH_SIZE = 10
BULK_PAUSE_SECONDS = 5
QUERY_SETTINGS = "[out:json][timeout:15][maxsize:16777216];"
ENRICHED_KEYWORD_LIMIT = 49
FIELDS = ("title", "description", "keywords")
SUBJECTS = {
    "beach": (r"beach(?:es)?", ('["natural"="beach"]["name"]',)),
    "bridge": (r"bridges?", ('["man_made"="bridge"]["name"]',
                             '["bridge"]["bridge"!="no"]["bridge:name"]',
                             '["bridge"]["bridge"!="no"]["name"]')),
    "river": (r"rivers?", ('["waterway"="river"]["name"]',)),
    "lake": (r"lakes?", ('["natural"="water"]["water"="lake"]["name"]',)),
    "island": (r"islands?", ('["place"="island"]["name"]',)),
    "mountain": (r"mountains?|peaks?", ('["natural"="peak"]["name"]',)),
    "castle": (r"castles?|fortresses?|forts?|fortifications?", ('["historic"="castle"]["name"]',)),
    "church": (r"church(?:es)?|cathedrals?|chapels?", ('["building"~"^(church|cathedral|chapel)$"]["name"]',
               '["amenity"="place_of_worship"]["religion"="christian"]["name"]')),
    "harbor": (r"harbou?rs?|marinas?", ('["leisure"="marina"]["name"]',
                                       '["harbour"="yes"]["name"]')),
}
LANDMARKS = {"bridge", "castle", "church"}
GENERIC = re.compile(r"\b(city(?:scape)?|urban|town(?:scape)?)\b", re.I)


def keywords(value: str | list) -> list[str]:
    parts = value.split(",") if isinstance(value, str) else value
    if not isinstance(parts, list):
        return []
    return [word.strip() for word in parts if isinstance(word, str) and word.strip()]


def effective_metadata(generated: dict, review: dict) -> dict:
    return {field: review.get(field, generated.get(field, "")) for field in FIELDS}


def map_url(gps) -> str | None:
    if isinstance(gps, (list, tuple)) and len(gps) == 2 and valid_gps(*gps):
        return f"https://www.google.com/maps/search/?api=1&query={gps[0]},{gps[1]}"
    return None


def source_gps(source: Path) -> tuple | None:
    try:
        return get_gps(source)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def subject(metadata: dict) -> str | None:
    title, description = (str(metadata[field]) for field in FIELDS[:2])
    background = r"\b(?:distant|background)\s+(?:mountain(?:s| ranges?)?|peaks?)\b"
    title = re.sub(background, "", title, flags=re.I)
    description = re.sub(background, "", description, flags=re.I)

    def matches(text):
        return {kind for kind, (pattern, _) in SUBJECTS.items()
                if re.search(rf"\b(?:{pattern})\b", text, re.I)}

    primary = matches(title)
    secondary = matches(description)
    if GENERIC.search(title):
        primary &= LANDMARKS
        secondary &= LANDMARKS
    if primary & LANDMARKS:
        primary &= LANDMARKS
    if primary == {"mountain", "river"} and re.search(r"\bmountain(?:ous)? valley\b", title, re.I):
        primary = {"river"}
    if len(primary) == 1:
        return next(iter(primary))
    if primary:
        corroborated = primary & secondary
        return next(iter(corroborated)) if len(corroborated) == 1 else None
    if len(secondary) == 1:
        return next(iter(secondary))
    if secondary or GENERIC.search(title):
        return None
    last = matches(" ".join(keywords(metadata["keywords"])))
    return next(iter(last)) if len(last) == 1 else None


def _distance(gps, point) -> float:
    from math import cos, hypot, radians
    lat, lon = gps
    return 111195 * hypot(lat - point[0], (lon - point[1]) * cos(radians(lat)))


def _geometry(element: dict):
    if "lat" in element and "lon" in element:
        yield [element]
    if element.get("geometry"):
        yield element["geometry"]
    for member in element.get("members", []):
        yield from _geometry(member)


def nearest_point(gps, element: dict) -> tuple | None:
    """Return a point on the feature rather than a river's remote center."""
    from math import cos, radians

    lat, lon = gps
    scale = cos(radians(lat))
    choices = []
    for line in _geometry(element):
        previous = None
        for node in line:
            if not isinstance(node, dict) or not valid_gps(node.get("lat"), node.get("lon")):
                previous = None
                continue
            y, x = node["lat"] - lat, (node["lon"] - lon) * scale
            choices.append((node["lat"], node["lon"]))
            if previous is not None and scale:
                py, px = previous
                dy, dx = y - py, x - px
                length = dx * dx + dy * dy
                if length:
                    fraction = max(0, min(1, -(px * dx + py * dy) / length))
                    choices.append((lat + py + fraction * dy, lon + (px + fraction * dx) / scale))
            previous = (y, x)
    return min(choices, key=lambda point: _distance(gps, point), default=None)


def _name_pattern(phrase: str) -> str:
    return rf"(?<!\w){re.escape(phrase)}(?!\w)"


def _contains(text: str, phrase: str) -> bool:
    return bool(phrase and re.search(_name_pattern(phrase), text, re.I))


def _named_objects(elements: list, kind: str, gps, radius: int) -> list:
    """Group adjacent representations of one name and retain a map pin."""
    groups = []
    seen = set()
    for element in elements:
        tags = element.get("tags", {})
        name = (tags.get("bridge:name") if kind == "bridge" else None) or tags.get("name")
        item_id = (element.get("type"), element.get("id"))
        if not isinstance(name, str) or not name.strip() or item_id in seen:
            continue
        seen.add(item_id)
        point = nearest_point(gps, element)
        if point is None:
            continue
        distance = _distance(gps, point)
        name = name.strip()
        if distance > radius:
            continue
        group = next((g for g in groups if g["name"].casefold() == name.casefold()
                      and _distance(g["gps"], point) <= 150), None)
        tags = {key: tags[key] for key in ("bridge:structure", "colour", "material",
                                          "historic", "castle_type", "alt_name", "name:en") if tags.get(key)}
        if group is None:
            groups.append(dict(name=name, gps=point, distance_m=round(distance),
                               osm=[item_id], tags=tags, map_url=map_url(point)))
        else:
            group["osm"].append(item_id)
            group["tags"].update(tags)
            if distance < group["distance_m"]:
                group.update(gps=point, distance_m=round(distance), map_url=map_url(point))
    return groups


def _supported(objects: list, kind: str, metadata: dict, locality: dict) -> dict | None:
    title, description = (str(metadata[field]) for field in FIELDS[:2])
    scene = f"{title} {description}"
    text = " ".join((scene, *keywords(metadata["keywords"])))
    place_names = {str(locality.get(field, "")).casefold() for field in
                   ("location", "city", "region", "country")}
    named = [obj for obj in objects if any(
        name.casefold() not in place_names and _contains(scene, name)
        for name in (obj["name"], obj["tags"].get("name:en", "").strip()))]
    if named:
        return named[0] if len(named) == 1 else None

    distinctive = []
    for obj in objects:
        tags = obj["tags"]
        if kind == "bridge" and _contains(scene, tags.get("bridge:structure", "")):
            if any(_contains(text, tags.get(key, "")) for key in ("colour", "material")):
                distinctive.append(obj)
    if distinctive:
        return distinctive[0] if len(distinctive) == 1 else None

    if kind == "bridge" and _contains(scene, "stone arch bridge"):
        nearby_arches = [obj for obj in objects if obj["distance_m"] <= 50
                         and obj["tags"].get("bridge:structure") in {"arch", "humpback"}]
        if len(nearby_arches) == 1:
            bridge = nearby_arches[0]
            tags = bridge["tags"]
            if (tags.get("bridge:structure") == "humpback" and tags.get("historic") == "yes"
                    and tags.get("material") in {"stone", "limestone", "sandstone", "granite"}
                    and all(obj is bridge or obj["distance_m"] > bridge["distance_m"]
                            for obj in objects)):
                return bridge

    if kind == "castle":
        structure = r"(?:castle|fortress|fort|fortification)"
        ruins = rf"\b(?:{structure} ruins?|ruins? of (?:a |the )?{structure})\b"
        fortresses = [obj for obj in objects if obj["tags"].get("castle_type") == "fortress"]
        if len(fortresses) == 1:
            fortress = fortresses[0]
            ruins_visible = any(re.search(ruins, field, re.I) for field in (title, description))
            walls_and_tower = (fortress["distance_m"] <= 100
                               and re.search(rf"\b{structure} (?:towers? and walls?|walls? and towers?)\b",
                                             description, re.I))
            if (ruins_visible or walls_and_tower) and all(
                obj is fortress or (obj["tags"].get("castle_type") == "palace"
                                    and obj["distance_m"] > fortress["distance_m"])
                for obj in objects
            ):
                return fortress

    if kind == "river" and len(objects) == 1:
        if all(re.search(r"\brivers?\b", field, re.I) for field in (title, description)):
            return objects[0]

    if (kind == "beach" and _contains(title, "beach")
            and re.search(r"\b(shallow water|swim\w*|beachgoers)\b", description, re.I)):
        if len(objects) == 1 and objects[0]["distance_m"] <= 50:
            return objects[0]
        if (len(objects) > 1 and re.search(r"\b(?:beach(?:es)?|shore(?:line)?s?)\b", description, re.I)
                and not re.search(r"\bpools?\b", description, re.I)):
            closest = min(objects, key=lambda obj: obj["distance_m"])
            distance = closest["distance_m"]
            if distance <= 20 and all(obj is closest or obj["distance_m"] - distance >= 100
                                      for obj in objects):
                return closest
    return None


def _named_field(original: str, primary: str, local: str, field: str,
                 include_local: bool = True) -> str:
    distinct = primary.casefold() != local.casefold()
    combined = f"{primary} ({local})" if distinct else primary
    name = combined if field == "description" and include_local else primary
    if distinct:
        for first, second in ((primary, local), (local, primary)):
            head, tail = re.escape(first), re.escape(second)
            pair = rf"(?<!\w){head}(?:\s*\(\s*{tail}\s*\)|\s*[/–—]\s*{tail}(?!\w))"
            if re.search(pair, original, re.I):
                return re.sub(pair, lambda _: name, original, count=1, flags=re.I)
    for existing in sorted((primary, local), key=len, reverse=True):
        if _contains(original, existing):
            return re.sub(_name_pattern(existing), lambda _: name, original, count=1, flags=re.I)
    if field == "title":
        return f"{name} — {original}"
    if original.split()[0].casefold() in {"a", "an", "the", "people", "panoramic",
                                          "aerial", "sunny", "boats", "green"}:
        original = original[0].lower() + original[1:]
    return f"At {name}, {original}"


def _has_locality_keywords(review: dict) -> bool:
    previous = review.get("geographic_locality_keywords")
    return isinstance(previous, str) and bool(previous) and (
        keywords(review.get("keywords")) == keywords(previous)
    )


def _editable_keywords(generated: dict, review: dict) -> bool:
    current = keywords(review.get("keywords", generated.get("keywords", [])))
    return current == keywords(generated.get("keywords", [])) or _has_locality_keywords(review)


def _with_geographic_keywords(current: str | list, geographic: list) -> str | list:
    """Keep the first spelling of each existing term and append within capacity."""
    words = keywords(current)
    if not words:
        return current

    unique = {}
    for word in words:
        unique.setdefault(word.casefold(), word)
    duplicates = len(unique) != len(words)
    remaining = ENRICHED_KEYWORD_LIMIT - len(unique)
    if remaining <= 0:
        return ", ".join(unique.values()) if duplicates else current

    additions = []
    for term in geographic:
        if not isinstance(term, str):
            continue
        term = term.strip()
        key = term.casefold()
        if (0 < len(term) <= 35 and len(term.split()) <= 4 and "," not in term and ":" not in term
                and key not in {"unknown", "n/a", "none"} and key not in unique):
            additions.append(term)
            unique[key] = term
            if len(additions) == remaining:
                break
    if duplicates:
        return ", ".join(unique.values())
    if not additions:
        return current
    prefix = current if isinstance(current, str) else ", ".join(words)
    separator = " " if prefix.rstrip().endswith(",") else ", "
    return prefix + separator + ", ".join(additions)


def _locality_fallback(result: dict, generated: dict, review: dict, reason: str) -> dict:
    before = result["before"]
    after = before
    if _editable_keywords(generated, review):
        place = result["locality"]
        words = _with_geographic_keywords(
            before["keywords"], [place.get(key) for key in ("city", "region", "country")],
        )
        if words != before["keywords"]:
            after = dict(before, keywords=words)
    return dict(result, reason=reason, after=after,
                proposal="locality-only" if after != before else None)


def _propose(generated: dict, review: dict, obj: dict, locality: dict) -> dict:
    before = effective_metadata(generated, review)
    after = before.copy()
    local = obj["name"]
    primary = obj["tags"].get("name:en", "").strip() or local
    # Pond5 rejects titles above 80 characters. Leave longer existing titles alone.
    for field, limit in (("title", 80), ("description", 350)):
        original = before[field]
        if not isinstance(original, str) or not original.strip() or original != generated.get(field):
            continue
        proposal = _named_field(original.strip(), primary, local, field)
        if field == "description" and len(proposal) > limit:
            proposal = _named_field(original.strip(), primary, local, field, include_local=False)
        if len(proposal) <= limit:
            after[field] = proposal

    if _editable_keywords(generated, review):
        aliases = obj["tags"].get("alt_name", "").split(";")
        geographic = [primary, local, *aliases, locality.get("city"), locality.get("country")]
        after["keywords"] = _with_geographic_keywords(before["keywords"], geographic)
    return after


def _overpass_selectors(gps, kind, radius: int) -> str:
    lat, lon = gps
    return "".join(f"nwr(around:{radius},{lat},{lon}){tag};" for tag in SUBJECTS[kind][1])


def _valid_bulk_geometry(element: dict) -> bool:
    kind = element.get("type")
    if kind == "node":
        return valid_gps(element.get("lat"), element.get("lon"))
    if kind == "way":
        geometry = element.get("geometry")
        return isinstance(geometry, list) and bool(geometry) and all(
            isinstance(point, dict) and valid_gps(point.get("lat"), point.get("lon"))
            for point in geometry)
    if kind == "relation":
        members = element.get("members")
        # Overpass does not expand geometry for relation references within a relation.
        return isinstance(members, list) and all(
            isinstance(member, dict) and (member.get("type") == "relation" or _valid_bulk_geometry(member))
            for member in members)
    return False


def _bulk_results(data: dict, keys: list[str]) -> dict[str, list]:
    if not isinstance(data, dict) or data.get("remark") or not isinstance(data.get("elements"), list):
        raise ValueError("Incomplete Overpass response")
    results = {}
    group = []
    for element in data["elements"]:
        if not isinstance(element, dict):
            raise ValueError("Invalid Overpass element")
        kind = element.get("type")
        tags = element.get("tags")
        if kind == "count":
            if (len(results) == len(keys) or not isinstance(tags, dict)
                    or str(tags.get("total")) != str(len(group))):
                raise ValueError("Invalid Overpass batch count")
            results[keys[len(results)]] = group
            group = []
        elif (type(element.get("id")) is int and isinstance(tags, dict)
              and all(isinstance(value, str) for value in tags.values())
              and _valid_bulk_geometry(element)):
            group.append(element)
        else:
            raise ValueError("Invalid Overpass element")
    if group or len(results) != len(keys):
        raise ValueError("Incomplete Overpass batch")
    return results


class Overpass:
    """Bounded sequential lookups. Store successful empty results as lists."""

    def __init__(self, path: Path, live: bool = False):
        self.path = path
        self.entries = load_json(path, {})
        if not isinstance(self.entries, dict):
            raise ValueError(f"Expected a JSON object in lookup cache {path}")
        self.live = live
        self.hits = 0
        self.requests = 0
        self.blocked = False

    @staticmethod
    def key(gps, kind, radius) -> str:
        return f"{_key(*gps)}:{kind}:{radius}"

    def search(self, gps, kind: str, radius: int) -> tuple[list | None, str]:
        key = self.key(gps, kind, radius)
        if isinstance(self.entries.get(key), list):
            self.hits += 1
            return self.entries[key], "cache hit"
        if not self.live:
            return None, "cache miss (offline)"
        if self.blocked or self.requests >= MAX_REQUESTS:
            return None, "live lookup budget unavailable"
        if self.requests:
            time.sleep(2)
        query = f"{QUERY_SETTINGS}({_overpass_selectors(gps, kind, radius)});out geom;"
        request = Request(ENDPOINT + "?" + urlencode({"data": query}),
                          headers={"User-Agent": USER_AGENT})
        self.requests += 1
        try:
            with urlopen(request, timeout=25) as response:
                data = json.load(response)
            if not isinstance(data, dict) or data.get("remark") or not isinstance(data.get("elements"), list):
                raise ValueError("Incomplete Overpass response")
            updated = dict(self.entries)
            updated[key] = data["elements"]
            atomic_json(self.path, updated)
        except (URLError, OSError, ValueError) as error:
            self.blocked = True
            return None, f"Overpass failure: {error}"
        self.entries = updated
        return self.entries[key], "live lookup"

    def bulk_lookup(self, report: dict, journal: Path, request_budget: int,
                    batch_size: int = BULK_BATCH_SIZE) -> list:
        """Fill offline misses with an explicit total HTTP budget, including prior attempts."""
        if not self.live or request_budget < 1 or not 1 <= batch_size <= BULK_BATCH_SIZE:
            raise ValueError("Bulk lookup requires live mode, a positive budget and batches of 1–10")
        if self.path.resolve() == journal.resolve():
            raise ValueError("Bulk cache and journal must be separate files")
        history = load_json(journal) if journal.exists() else []
        if not isinstance(history, list):
            raise ValueError("Invalid lookup journal")
        if any(entry["state"] != "success" for entry in history):
            raise ValueError("Lookup journal contains a failed or interrupted attempt")
        for entry in history:
            keys = entry["keys"] if "keys" in entry else [entry["key"]]
            if any(not isinstance(self.entries.get(key), list) for key in keys):
                raise ValueError("Lookup journal has successful keys missing from the cache")

        pending = {}
        for row in report["clips"]:
            for lookup in row.get("lookups", []):
                if lookup["status"] != "cache miss (offline)":
                    continue
                gps, kind, radius = row["gps"], row["subject"], lookup["radius_m"]
                if not valid_gps(*gps) or type(radius) is not int or radius < 1:
                    raise ValueError("Invalid bulk lookup coordinates or radius")
                key = self.key(gps, kind, radius)
                if not isinstance(self.entries.get(key), list):
                    pending.setdefault(key, _overpass_selectors(gps, kind, radius))

        batches = iter(pending)
        while not self.blocked and len(history) < request_budget:
            keys = list(islice(batches, batch_size))
            if not keys:
                break
            query = QUERY_SETTINGS + "".join(
                f"({pending[key]})->.k{i};.k{i} out geom;.k{i} out count;"
                for i, key in enumerate(keys))
            request = Request(ENDPOINT, data=urlencode({"data": query}).encode(),
                              headers={"User-Agent": USER_AGENT})
            if history:
                time.sleep(max(0, BULK_PAUSE_SECONDS - (time.time() - history[-1]["finished"])))
            entry = {"keys": keys, "state": "in-flight"}
            history.append(entry)
            atomic_json(journal, history)
            self.requests += 1
            try:
                with urlopen(request, timeout=25) as response:
                    results = _bulk_results(json.load(response), keys)
                updated = {**self.entries, **results}
                atomic_json(self.path, updated)
            except (HTTPException, OSError, ValueError) as error:
                self.blocked = True
                entry.update(state="failed", error=str(error))
            else:
                self.entries = updated
                entry.update(state="success", elements={key: len(results[key]) for key in keys})
            entry["finished"] = time.time()
            atomic_json(journal, history)
        return history


def enrich_metadata(generated: dict, review: dict, gps, lookup, locality: dict) -> dict:
    """Shared evaluation used after metadata generation or by the review CLI."""
    before = effective_metadata(generated, review)
    result = dict(before=before, after=before, gps=gps, drone_map=map_url(gps),
                  locality=locality, object=None, candidates=[], lookups=[], proposal=None)
    if not result["drone_map"]:
        return dict(result, reason="invalid or unavailable GPS")
    if review_status(review) == "rejected":
        return dict(result, reason="rejected")
    previous = review.get("geographic_object")
    if isinstance(previous, dict) and map_url(previous.get("gps")):
        return dict(result, reason="already enriched", object=previous)
    if not _editable_keywords(generated, review) and all(
        before[field] != generated.get(field) for field in FIELDS[:2]
    ):
        return dict(result, reason="manual or unknown field provenance")
    evidence = (dict(before, keywords=generated.get("keywords", []))
                if _has_locality_keywords(review) else before)
    kind = subject(evidence)
    if kind is None:
        return _locality_fallback(result, generated, review, "generic or ambiguous subject")
    result["subject"] = kind
    elements, status = lookup.search(gps, kind, 500)
    result["lookups"].append({"radius_m": 500, "status": status})
    if elements == [] and kind == "beach":
        description = str(before["description"])
        if re.search(r"\b(swim\w*|shallow water)\b", description, re.I):
            wider, status = lookup.search(gps, kind, 1000)
            result["lookups"].append({"radius_m": 1000, "status": status})
            if wider is not None:
                elements = wider
    if elements is None:
        return _locality_fallback(result, generated, review, "lookup unavailable")
    radius = result["lookups"][-1]["radius_m"]
    if len(result["lookups"]) > 1 and elements == [] and status not in ("cache hit", "live lookup"):
        return _locality_fallback(result, generated, review, "no named object at 500 m; wider lookup unavailable")
    objects = _named_objects(elements, kind, gps, radius)
    result["candidates"] = objects
    found = _supported(objects, kind, evidence, locality)
    if found is None:
        reason = "ambiguous or insufficient corroboration" if objects else "no named match"
        return _locality_fallback(result, generated, review, reason)
    found = dict(found, subject=kind)
    after = _propose(generated, review, found, locality)
    return dict(result, after=after, object=found, proposal="named-object",
                reason="supported" if after != before else "supported; metadata unchanged")


def review_with_enrichment(review: dict, outcome: dict, origin: str) -> dict:
    """Store an enrichment as review overrides without changing its decision."""
    updated = dict(review, geographic_origin=origin)
    if outcome["object"]:
        updated["geographic_object"] = outcome["object"]
        updated.pop("geographic_locality_keywords", None)
    else:
        updated["geographic_locality_keywords"] = outcome["after"]["keywords"]
    for field in FIELDS:
        if outcome["after"][field] != outcome["before"][field]:
            updated[field] = outcome["after"][field]
    return updated


def _sync_export(root: Path, folder: Path, source: Path, clip: dict, review: dict,
                 metadata: dict) -> tuple:
    name = key_for(source.name, clip["id"])
    directory = root / "exports" / "approved" / folder.name
    target = directory / name
    manifest = directory / (name + ".source.json")
    csv_path = directory / "approved_metadata.csv"
    if not target.exists() and not manifest.exists():
        return ()
    spec = load_json(manifest)
    stat = source.stat()
    expected = dict(source=str(source.resolve()), source_size=stat.st_size,
                    source_mtime_ns=stat.st_mtime_ns,
                    start=float(review.get("start", clip["start"])),
                    end=float(review.get("end", clip["end"])))
    if not target.is_file() or not same_export(spec, expected, root):
        raise ValueError(f"Existing export identity does not match {name}")
    words = metadata["keywords"]
    words = ", ".join(words) if isinstance(words, list) else words
    row = {"Filename": name, "Title": metadata["title"].strip(),
           "Description": metadata["description"].strip(), "Keywords": words.strip()}
    updates = [(manifest, dict(spec, metadata={field.title(): row[field.title()] for field in FIELDS}))]
    if csv_path.is_file():
        with csv_path.open(newline="", encoding="utf-8") as file:
            reader = csv.DictReader(file)
            columns = reader.fieldnames or []
            rows = list(reader)
        matches = [item for item in rows if item.get("Filename") == name]
        if len(matches) != 1 or not set(row).issubset(columns):
            raise ValueError(f"Cannot safely update export CSV for {name}")
        matches[0].update(row)
        updates.append((csv_path, (columns, rows)))
    return tuple(updates)


def _write_updates(root: Path, backup: Path, updates: list) -> None:
    index_path = backup / "recovery.json"
    index = load_json(index_path, {})
    for path, _ in updates:
        relative = path.relative_to(root)
        if str(relative) in index:
            continue
        index[str(relative)] = path.is_file()
        if path.is_file():
            saved = backup / relative
            saved.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, saved)
    atomic_json(index_path, index)
    for path, value in updates:
        if path.suffix != ".csv":
            atomic_json(path, value)
            continue
        temporary = path.with_suffix(".csv.tmp")
        columns, rows = value
        with temporary.open("w", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(file, fieldnames=columns)
            writer.writeheader()
            writer.writerows(rows)
        temporary.replace(path)


def _selection(root: Path, videos: list, statuses: set, wanted: set):
    for video in videos:
        folder = root / "metadata" / "videos" / video["folder"]
        source_name = video["source"]
        reviews = load_json(folder / "reviews.json", {})
        data = load_json(folder / "clip_candidates.json")
        for clip in data["clips"]:
            clip_id = clip["id"]
            review = get_review(reviews, source_name, clip_id)
            if review_status(review) not in statuses:
                continue
            if wanted and (source_name, clip_id) not in wanted:
                continue
            yield folder, source_name, clip, review


def run(root: Path, lookup: Overpass, videos: list, statuses: set, wanted: set,
        limit: int, backup: Path | None = None, offset: int = 0) -> list:
    localities = load_json(root / "metadata" / "location_details_cache.json", {})
    selection = list(islice(_selection(root, videos, statuses, wanted), offset, offset + limit))
    source_names = {item[1] for item in selection}
    originals = defaultdict(list)
    for source in (root / "originals").rglob("*"):
        if (source.name in source_names and source.is_file()
                and source.resolve().is_relative_to((root / "originals").resolve())):
            originals[source.name].append(source)
    gps_by_source = {}
    report = []
    for folder, source_name, clip, review in selection:
        clip_id = clip["id"]
        status = review_status(review)
        row = dict(source=source_name, clip=clip_id, status=status, applied=False)
        report.append(row)
        record = load_json(folder / "stock_metadata" / (clip_id + ".json"), {})
        generated = record.get("metadata")
        if not isinstance(generated, dict):
            row.update(reason="stock metadata missing")
            continue
        matches = originals[source_name]
        if len(matches) != 1:
            row.update(reason="missing or ambiguous original", before=effective_metadata(generated, review))
            continue
        source = matches[0]
        if source not in gps_by_source:
            gps_by_source[source] = source_gps(source)
        gps = gps_by_source[source]
        locality = localities.get(_key(*gps), {}) if gps else {}
        outcome = enrich_metadata(generated, review, gps, lookup, locality)
        row.update(outcome)
        if not outcome["proposal"]:
            continue
        after = outcome["after"]
        try:
            export_updates = (_sync_export(root, folder, source, clip, review, after)
                              if status == "approved" and after != outcome["before"] else ())
        except (OSError, ValueError, TypeError) as error:
            row.update(reason=f"approved export cannot be synchronized: {error}")
            continue
        row["export_updates"] = [str(path.relative_to(root)) for path, _ in export_updates]
        if backup is None:
            continue
        path = folder / "reviews.json"
        with review_lock(path):
            reviews = load_json(path, {})
            if get_review(reviews, source_name, clip_id) != review:
                row.update(reason="review changed during enrichment")
                continue
            reviews[key_for(source_name, clip_id)] = review_with_enrichment(review, outcome, "cli")
            # Review is the commit marker. If interrupted earlier, a repeat run
            # computes the same proposal and can finish the export synchronization.
            _write_updates(root, backup, [*export_updates, (path, reviews)])
            row["applied"] = True
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--dry-run", action="store_true", help="Preview without library writes (default).")
    modes.add_argument("--apply", action="store_true", help="Save eligible review metadata and export sidecars.")
    modes.add_argument("--bulk-from-report", type=Path, metavar="REPORT",
                       help="Explicitly fetch uncached keys from a saved offline report.")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--offset", type=int, default=0, help="Skip this many candidates in the filtered queue.")
    parser.add_argument("--status", choices=("pending", "approved", "all"), default="all")
    parser.add_argument("--candidate", action="append", default=[], metavar="SOURCE:CLIP_ID")
    parser.add_argument("--cache", type=Path, help="Override the Overpass JSON cache path.")
    parser.add_argument("--live", action="store_true", help="Permit up to four live Overpass requests.")
    parser.add_argument("--journal", type=Path, help="Bulk lookup journal path.")
    parser.add_argument("--request-budget", type=int, help="Total bulk HTTP attempts, including journal history.")
    parser.add_argument("--batch-size", type=int, help="Bulk keys per HTTP request (default 10).")
    args = parser.parse_args()
    root = data_root()
    protected = ("originals", "metadata", "exports", "previews", "covers", "platforms")
    if args.bulk_from_report:
        if args.live or not args.cache or not args.journal or args.request_budget is None:
            parser.error("Bulk lookup requires --cache, --journal and --request-budget, without --live.")
        paths = {args.bulk_from_report.resolve(), args.cache.resolve(), args.journal.resolve()}
        if len(paths) != 3 or any(
            path.is_relative_to((root / part).resolve())
            for path in (args.cache.resolve(), args.journal.resolve()) for part in protected
        ):
            parser.error("Bulk report, cache and journal must be distinct, with outputs outside library data.")
        try:
            lookup = Overpass(args.cache, live=True)
            history = lookup.bulk_lookup(
                load_json(args.bulk_from_report), args.journal, args.request_budget,
                BULK_BATCH_SIZE if args.batch_size is None else args.batch_size)
        except (OSError, ValueError, KeyError, TypeError) as error:
            parser.error(str(error))
        print(json.dumps(dict(requests=lookup.requests, total_attempts=len(history),
                              cache_keys=len(lookup.entries), blocked=lookup.blocked)))
        if lookup.blocked:
            parser.exit(1, f"Bulk lookup stopped: {history[-1]['error']}\n")
        return
    if any(value is not None for value in (args.journal, args.request_budget, args.batch_size)):
        parser.error("--journal, --request-budget and --batch-size require --bulk-from-report.")
    if args.limit < 1:
        parser.error("--limit must be positive")
    if args.offset < 0:
        parser.error("--offset must be nonnegative")
    if args.live and not (args.apply or args.cache):
        parser.error("Live dry-run requires a separate --cache path outside the library.")
    if args.live:
        default_cache = root / "metadata" / "geographic_lookup_cache.json"
        cache_path = (args.cache or default_cache).resolve()
        if any(cache_path.is_relative_to((root / part).resolve()) for part in protected):
            if not (args.apply and cache_path == default_cache):
                parser.error("Live lookups require a separate cache or the dedicated apply cache.")
    if any(":" not in candidate for candidate in args.candidate):
        parser.error("--candidate expects SOURCE:CLIP_ID")
    selected = {tuple(candidate.rsplit(":", 1)) for candidate in args.candidate}
    statuses = {"pending", "approved"} if args.status == "all" else {args.status}
    totals, videos = get_library_stats()
    lookup = Overpass(args.cache or root / "metadata" / "geographic_lookup_cache.json", args.live)
    backup = (root / "reports" / f"geo-enrichment-backup-{datetime.now():%Y%m%d-%H%M%S-%f}"
              if args.apply else None)
    if args.apply:
        import fcntl

        print(f"Apply backup directory: {backup}", file=sys.stderr)

        with (root / "metadata" / "export.lock").open("a+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                parser.error("An export or enrichment is already running.")
            rows = run(root, lookup, videos, statuses, selected, args.limit, backup, offset=args.offset)
    else:
        rows = run(root, lookup, videos, statuses, selected, args.limit, offset=args.offset)
    proposals = {kind: sum(row.get("proposal") == kind for row in rows)
                 for kind in ("named-object", "locality-only")}
    print(json.dumps(dict(mode="apply" if args.apply else "dry-run", totals=totals,
                          offset=args.offset, next_offset=args.offset + len(rows), proposals=proposals,
                          cache_hits=lookup.hits, requests=lookup.requests,
                          backup=str(backup) if backup and backup.exists() else None,
                          clips=rows), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
