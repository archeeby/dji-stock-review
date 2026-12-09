# Geographic metadata enrichment

Preview proposals from the review workspace with the standard library CLI:

```bash
python3 geographic_enrichment.py --dry-run --status all --limit 12
python3 geographic_enrichment.py --dry-run --status approved --limit 1 \
  --candidate 'SOURCE.MP4:auto_01'
```

The default is offline and read-only. Pending and Approved are eligible. Rejected clips are excluded. The report includes library counts, fields before and after, candidate evidence, skip reasons, map links, cache hits and request counts. Use `--cache /absolute/path/to/lookup.json` to reuse an isolated cache in a dry-run. Cache entries are successful Overpass `elements` lists, including empty lists, keyed by rounded latitude and longitude, subject and radius, such as `44.2224,15.5315:bridge:500`.

For a deliberate limited lookup, add `--live --cache /tmp/stock-geo-lookups.json` to a dry-run. It writes only the separate cache, with at most four sequential requests, a pause of two seconds between requests, and a stop on the first failure. The code queries a public European Overpass instance with a project-identifying User-Agent and small search circles. Treat its coverage as Europe-only. A missing match elsewhere is not evidence that the object lacks a name. Live cache misses send the drone coordinates and subject type to the endpoint. [European instance policy](https://wiki.openstreetmap.org/wiki/Overpass_API#Instances_with_data_only_for_a_specific_region) · Geographic map data © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright).

The 500 m search expands to 1 km only for an unresolved beach with swimming or shallow-water context after a valid empty result. The feature treats a named hit as a candidate. It needs the name already corroborated in scene text, distinctive matching bridge tags, or an explicit beach foreground with a unique very close mapped beach. Explicit castle ruins can support one mapped fortress when the only competing matches are farther palaces. A river mentioned in both title and description can support a single nearby named river after deduplication. Competing plausible objects, generic cityscapes, and distant skylines keep their current metadata. The locality cache remains the fallback context in the report. Generated metadata is the field-by-field baseline for recognizing untouched review values. A saved value differing from that baseline is preserved. The report is still worth checking against the footage before applying.

## Stock naming policy

The CLI uses one policy for the shared stock metadata that feeds all platform exports. Once the object is supported, the title uses its OSM `name:en` if available and otherwise uses its original name. The description includes the preferred name followed by the distinct local name in parentheses when it fits. The formatter uses the names as recorded and leaves text intact if the result cannot fit the field. Proposed titles stay within Pond5’s 80-character limit. Adobe’s existing export formatter still applies its 70-character limit.

Keywords prioritize the preferred and local names, the cached city and country, and distinct OSM `alt_name` aliases before scene terms. Matching ignores case and retains diacritics in the output. At the existing limit, geographic terms take priority over the last scene terms. Aliases contribute search terms only after a match has been supported by other evidence. Saved manual edits take precedence in each field. Map links still use coordinates.

## Apply and recover

Close Review and any standalone export processes before applying so open widgets cannot save stale data. Inspect the dry-run, then reuse the same selection and cache:

```bash
python3 geographic_enrichment.py --apply --status approved --limit 1 \
  --candidate 'SOURCE.MP4:auto_01' --cache /tmp/stock-geo-lookups.json
```

Apply stores changes in candidate reviews and, for an existing matching approved export, synchronizes its metadata in the JSON sidecar and existing CSV. It compares export source identity and trim before writing. There is no video encoding. Originals, generated stock metadata, other reviews, and approval decisions are preserved. In Review, the ordinary map links below Keywords read existing GPS and detected object coordinates locally.

The CLI prints a timestamped backup directory under `reports/`. `recovery.json` lists the workspace-relative paths affected and whether each file existed. The backup mirrors the original paths for existing files. If interrupted before the review write, rerun using the same options and cache to finish synchronizing the affected clip. To roll back, first close Review and exports. For each file in `recovery.json`, restore its backup if it existed. For a newly created file, remove it only if it still contains solely the enrichment run's changes. If anyone edited a file after apply, reconcile the individual records instead of replacing that file wholesale.

## Future pipeline integration

After `generate_stock_metadata_batch.py` has saved and validated a candidate, the pipeline can call `geographic_enrichment.enrich_metadata()` with the generated fields, any effective saved review, validated GPS, a lookup cache and the cached Nominatim locality. The function returns proposals and evidence. The pipeline does not call it automatically, and Review navigation makes no provider requests.
