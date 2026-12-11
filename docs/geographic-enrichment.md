# Geographic metadata enrichment

Preview proposals from the review workspace with the standard library CLI:

```bash
python3 geographic_enrichment.py --dry-run --status all --limit 12
python3 geographic_enrichment.py --dry-run --status approved --limit 1 \
  --candidate 'SOURCE.MP4:auto_01'
```

The default is offline and read-only. Pending and Approved are eligible. Rejected clips are excluded. The report includes library counts, fields before and after, candidate evidence, skip reasons, map links, cache hits and request counts. Use `--cache /absolute/path/to/lookup.json` to reuse an isolated cache in a dry-run. Cache entries are successful Overpass `elements` lists, including empty lists, keyed by rounded latitude and longitude, subject and radius, such as `44.2224,15.5315:bridge:500`.

## Browse batches and build a cache

Use the same status filter and candidate selection for each page. The CLI reports `next_offset` for the next page. It counts every candidate in the current page, including completed candidates and cache misses. An empty page marks the end. Offset paging assumes the filtered queue is stable. If review decisions or the library change, repeat explicit `--candidate SOURCE:CLIP_ID` flags for a stable set instead.

The Phase 2 Overpass experiment's successful responses are available in CLI format at `~/workspace/DroneStock/experiments/geo-enrichment/phase-2.1-cli-cache.json` on the library workstation. This is the coordinate/type/radius cache, separate from the experiment's raw response log. It includes valid empty searches and excludes failed responses. Copy it to a writable cache outside the library before adding new results:

```bash
experiment_cache=~/workspace/DroneStock/experiments/geo-enrichment/phase-2.1-cli-cache.json
working_cache=~/workspace/DroneStock/experiments/geo-enrichment/working-cache.json
cp -n "$experiment_cache" "$working_cache"
python3 geographic_enrichment.py --dry-run --status all --offset 0 --limit 4 --cache "$working_cache"
python3 geographic_enrichment.py --dry-run --status all --offset 4 --limit 4 --cache "$working_cache"
```

With approval for network lookups, add `--live` to an individual dry-run page to fill missing keys. This makes up to four sequential requests with at least two seconds between them, stopping on the first failure. Successful results, including empty lists, are saved as each request completes. Transient failures and budget skips are reported and stay uncached. If the provider fails, wait until it recovers and manually rerun the same page. If the budget runs out, review the output and manually rerun that page with the same cache to finish unresolved keys. The CLI reuses completed keys on those reruns. Advance to `next_offset` once the page is reviewed. Avoid automating successive live pages or retries. Use ordinary offline dry-run and offline apply with the same cache and selection after cache building.

The public European Overpass instance receives drone coordinates and subject type only on live cache misses. Treat its coverage as Europe-only, and keep public endpoint use limited. [European instance policy](https://wiki.openstreetmap.org/wiki/Overpass_API#Instances_with_data_only_for_a_specific_region) · Geographic map data © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright).

For an explicitly authorized bulk lookup, pass `--bulk-from-report REPORT --cache CACHE --journal JOURNAL --request-budget TOTAL`. Use a saved offline report containing the desired misses and the existing paired cache and journal. The budget counts all HTTP attempts in that journal, including earlier single-key requests. Each sequential POST sends up to ten distinct uncached keys with separate subject and radius selectors and per-key result counts. The client waits at least five seconds after an attempt finishes before sending another. Use `--batch-size` to select a smaller pilot and run one bulk writer at a time.

The bulk command only writes the cache and journal. It saves results after validating a complete response, including successful empty groups. A failed or interrupted attempt stops further requests. Keep its journal entry and check which keys are already present in the cache before authorizing a retry. After the pilot, use the standard offline dry-run with the updated cache to inspect matches and discover any wider beach lookups. The old Issue #23 temporary report script expects single-key journal entries.

The 500 m search expands to 1 km only for an unresolved beach with swimming or shallow-water context after a valid empty result. The feature treats a named hit as a candidate. Scene text can corroborate an existing name or distinctive bridge tags. A stone arch bridge scene can also support a historic stone humpback bridge within 50 m when no other arch or humpback bridge is within that distance and no competing crossing is as close. For beaches with foreground swimming or shallow-water evidence, a single candidate must be within 50 m. When several beaches are mapped, the description must identify the beach or shoreline and omit pools, the nearest candidate must be within 20 m, and every competitor must be at least 100 m farther away. Explicit castle ruins, or a castle tower and walls within 100 m of the source pin, can support one mapped fortress when the only competing matches are farther palaces. A river mentioned in both title and description can support a single nearby named river after deduplication. When there is no supported object, the fallback adds only verified missing city, region, or country from the existing locality cache to untouched keywords. It leaves the title and description alone. The fallback also removes duplicate keywords from an automatically editable list. If there are no duplicates and no locality keywords can be added, it makes no proposal. The report counts named-object and locality-only proposals separately. A locality-only apply still allows a later named-object proposal. Generated metadata is the field-by-field baseline for recognizing untouched review values. Saved manual edits are preserved. The report is still worth checking against the footage before applying.

## Stock naming policy

The CLI uses one policy for the shared stock metadata that feeds all platform exports. Once the object is supported, the title uses its OSM `name:en` if available and otherwise uses its original name. The description includes the preferred name followed by the distinct local name in parentheses when it fits. The formatter uses the names as recorded and leaves text intact if the result cannot fit the field. Proposed titles stay within Pond5’s 80-character limit. Adobe’s existing export formatter still applies its 70-character limit.

Geographic enrichment appends new keywords in priority order, starting with the preferred object name, then the local name, verified OSM `alt_name` aliases, and cached locality. Before appending, it deduplicates automatically editable keyword lists using exact equality after trimming and case folding. It keeps the first occurrence, original casing, diacritics, and relative order. Synonyms, translations, and aliases stay distinct. `ENRICHED_KEYWORD_LIMIT` is 49. Enrichment counts unique terms before adding keywords and keeps every unique term even when the list is already over the limit. The initial AI keyword target is unchanged. Review and master sidecars and CSVs retain the full list. Publication adapters continue to handle submission limits. Aliases contribute search terms only after a match has been supported by other evidence. Saved manual edits take precedence in each field. Map links still use coordinates.

## Apply and recover

Close Review and any standalone export processes before applying so open widgets cannot save stale data. Inspect the dry-run, then reuse the same selection and cache:

```bash
python3 geographic_enrichment.py --apply --status approved --limit 1 \
  --candidate 'SOURCE.MP4:auto_01' --cache /tmp/stock-geo-lookups.json
```

Apply stores changes in candidate reviews and, for an existing matching approved export, synchronizes its metadata in the JSON sidecar and existing CSV. The regular exporter also refreshes matching legacy sidecars without a metadata field and updates the CSV when the MP4 can be reused. It compares export source identity and trim before writing. There is no video encoding. Originals, generated stock metadata, other reviews, and approval decisions are preserved. In Review, the ordinary map links below Keywords read existing GPS and detected object coordinates locally.

The CLI prints a timestamped backup directory under `reports/`. `recovery.json` lists the workspace-relative paths affected and whether each file existed. The backup mirrors the original paths for existing files. If interrupted before the review write, rerun using the same options and cache to finish synchronizing the affected clip. To roll back, first close Review and exports. For each file in `recovery.json`, restore its backup if it existed. For a newly created file, remove it only if it still contains solely the enrichment run's changes. If anyone edited a file after apply, reconcile the individual records instead of replacing that file wholesale.

## New candidates in the pipeline

`run_pipeline.py` applies the shared policy after validating stock metadata for a newly generated candidate. `run_batch.py` uses that same path for unfinished videos. The default reads validated source GPS and uses the workspace's `metadata/location_details_cache.json`, legacy locality string cache, and `metadata/geographic_lookup_cache.json`. Uncached geography never triggers a provider request by default. Local Ollama still generates ordinary stock metadata. If there is no GPS or cached locality, metadata generation can proceed with `Unknown`. An explicit `--location` still supplies the stock generation prompt.

With approval for live requests, use `python3 run_pipeline.py SOURCE.MP4 --geo-live` or `python3 run_batch.py --limit 4 --geo-live`. A single Overpass client shares the existing limit of four sequential requests across the entire invocation, including all videos in a batch. It stops on the first failure and reuses cached results. Run one live command at a time per workspace to avoid concurrent cache writers. Pipeline locality reads remain offline, and `--geo-live` sends coordinates only to the same Overpass endpoint used by the CLI.

Stock generator output stays in its original JSON. The pipeline stores the geographic fields as Pending review overrides with `geographic_origin: pipeline`. A named result includes the detected object coordinates for the existing map link. A locality-only result carries its keyword baseline so the CLI can later promote it to a named result without overwriting manual edits. Existing approved or rejected reviews and existing exports are unaffected. Already generated candidates, including any interrupted between generation and enrichment, remain eligible through the existing CLI. Rerunning the pipeline does not backfill them or change stock metadata merely because the locality cache has changed.
