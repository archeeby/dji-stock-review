# Architecture and dependency audit

This document describes behavior observed in source code, not a claim that all stages have been end-to-end tested.

## Processing flow

```text
originals/*.MP4
  ├─ ExifTool GPS / telemetry → metadata/source_enrichment/
  ├─ GPS → Nominatim reverse geocoding → location cache
  └─ run_pipeline.py
       ├─ analyze_camera_motion_batch.py → camera_motion.json
       ├─ analyze_composition_batch.py → composition_analysis.json
       ├─ detect_scenes_v4_batch.py → clip_candidates.json
       ├─ analyze_auto_single_frame_batch.py → ai/<clip_id>.json
       ├─ generate_stock_metadata_batch.py → stock_metadata/<clip_id>.json
       └─ geographic enrichment for new candidates → pending review overrides
                ↓
         review_app.py (manual approve/reject, trim, metadata)
                ↓
         export_approved.py / export_stock_platforms.py
```

`run_batch.py` discovers videos under `originals/`, skips completed processing, and runs `run_pipeline.py` for each remaining video. Exports are deferred until manual approval.

## Marketplace batch media

Publishing reads current Approved exports and their source manifests. Adobe, Pond5 and
Shutterstock continue to stage hard links from Approved exports and use their existing
metadata and publication workflows. The legacy `export_stock_platforms.py` CLI
writes separate `upload/` folders and bypasses Publishing's publication ledger and media
preflight. Pond5 legacy exports use the `name` and `Created` columns and a seven-keyword
minimum. Publishing uses `Title`, optional `Price`, and a ten-keyword minimum. These
are local workflow contracts. Uploaded records stay staged until a confirmed submission
or cancellation. The ledger records local statuses, and reconciliation artifacts can
retain marketplace IDs and reasons. Quotas shown in Publishing describe submission
policy. The marketplace dashboard supplies current slot availability.

iStock Full HD is an optional, versioned technical profile used only in Prepare Batch
and its explicit retry operation. A compatible Approved MP4 is staged directly. An
incompatible clip is rendered from the verified original with the shared Approved-export
frame selector and the profile's output settings. Each validated rendition lives under
`platforms/istock/.renditions/<batch-id>/` and is staged by hard link into
`platforms/istock/publishing-batch/`. This stores one physical rendition, separate from
the Approved export. No persistent cross-batch cache or upscale profile is implemented.

New Approved exports record the successful selection mode and renderer revision and
bind them to source and output SHA-256 digests and the exact pre-encode frame timestamps. Historical sidecars remain readable.
A historical clip that requires rendering must provide a uniquely matching decoded
frame sequence under the supported selection paths. Many historical lossy exports
cannot meet that check and require explicit review before preparation.

The profiled batch manifest records media inputs and output identities independently of
descriptive metadata. A verified receipt is written before a rendition is staged.
Retries reuse validated files when the profile, approval and source are unchanged.
Partial confirmation and cancellation preserve the publication ledger and remove only
identity-verified staging files and batch renditions. Retries and cleanup recover tracked scratch directories and leave unknown files for inspection.
Direct rendering requires FFmpeg with pre-encode frame statistics support (6.1 or newer).

New candidate and edit intervals use a 5.1-second minimum. The existing Approved
interval and the actual video stream use the 5.0-second floor. The local profile is provisional pending signed-in contributor verification.

### iStock ESP metadata

After staging, Prepare and Retry write `istock.csv` beside the MP4s using the
shared atomic writer. The adapter preserves the exact staged names and approved
text, including keyword order. Country comes from the cached GPS location.
ExifTool and ffprobe must agree on the original recording date. The adapter
recognizes DJI Normal and QuickShot with normal quality and checks the staged
frame count, frame rate and duration against the original rate and approved
trim before assigning Real Time. Unknown evidence blocks CSV generation.
Review metadata and resolve the Getty vocabulary in ESP. Upload, submission
and confirmation remain manual.

The manifest keeps filename-only rows and trim-based media validation. A separate
CSV receipt binds file identity and SHA-256 to the ordered remaining names,
reviewed metadata and country. A missing or stale receipt leaves the media
available for **Regenerate CSV**, including batches prepared before CSV support.
Regeneration reads the selected records without restaging, encoding or writing
the ledger. The manifest records both old and pending file identities before
atomic replacement so a retry can recognize either after interruption. A
foreign file or symlink blocks replacement and cleanup. Confirmation saves
the ledger first. Uploaded clips remain in the CSV until submission or
cancellation. Final cleanup removes the verified batch CSV.

## AI models (confirmed in code)

| Purpose | Model | Runtime | Source |
| --- | --- | --- | --- |
| Visual scene understanding of a candidate's middle frame | `qwen3-vl:4b` | Ollama local HTTP `/api/chat` | `analyze_auto_single_frame_batch.py` |
| Stock title, description, keywords | `qwen3:4b` | Ollama local HTTP `/api/chat` | `generate_stock_metadata_batch.py` |

Both currently use `http://localhost:11434/api/chat` hardcoded. The vision model receives a JPEG frame extracted using OpenCV. Metadata generation uses structured JSON responses and includes a location context. Exact model digests are **not pinned** in the repository.

**Not AI models:** `analyze_camera_motion_batch.py` uses optical flow, feature tracking, affine transforms and jerk estimates with OpenCV/NumPy. `analyze_composition_batch.py` uses histogram and grayscale changes. `detect_scenes_v4_batch.py` uses deterministic heuristics to identify usable segments and candidate boundaries (5.1–30 seconds; target 22 seconds).

## Location and data integrity

`resolve_location.py` extracts GPS via ExifTool or cached source enrichment and queries the public OpenStreetMap Nominatim reverse-geocoding endpoint. A missing location becomes `Unknown`; the metadata prompt forbids invented geographic names when location is unknown. The normal pipeline reads the locality and Overpass caches for newly generated candidates. It can opt in to bounded live Overpass requests with `--geo-live`. Standalone uncached Nominatim reverse geocoding still requires network access. [Geographic enrichment workflow](geographic-enrichment.md)

`metadata_enrichment.py` uses ExifTool to read DJI embedded telemetry and caches results. Review and export code must never delete or modify source videos or source AI analyses.

Runtime data lives in `~/workspace/DroneStock/originals`, `metadata`, and `exports`; these directories are excluded from Git. Intermediate outputs are cached and processing skips existing results under code-specific checks. Do not force regeneration of historical AI analyses without explicit permission.

## Dependencies observed

- Python: `streamlit`, `cv2` (OpenCV), `numpy`; all tracked Python imports were audited; the project declares these in `pyproject.toml` (version ranges, not a lockfile).
- CLI: `ffmpeg`, `exiftool`.
- Local service: Ollama with `qwen3-vl:4b` and `qwen3:4b`.
- External service: OpenStreetMap Nominatim for uncached location resolution.

## Current portability and reproducibility gaps

1. Workspace paths use `workspace_paths.py`: checkout parent by default, absolute `DJI_STOCK_ROOT` override for separate data and isolated tests. Historical metadata folders are reused by source name; ambiguous matches stop processing. Export manifests are resolved in memory after relocation without rewriting historical metadata.
2. `run_batch.py` uses macOS-specific `sysctl kern.thermal_pressure` and `memory_pressure` checks. Their failures are handled, but Ubuntu has no equivalent monitoring and logs may misleadingly imply a health check occurred.
3. A `pyproject.toml` now declares the three external Python dependencies, but versions are not locked and model digests are not pinned. Installation still needs validation.
4. The Ollama endpoint and model tags are hardcoded.
5. The full pipeline requires real or representative video, sufficient RAM/storage, and local Ollama models. Automated real-media integration tests and a separate opt-in Ollama test cover selected stages.
6. Ubuntu Python 3.12 fixture tests run in hosted CI. macOS remains the primary development and local acceptance environment.

## Cross-platform implementation plan

- Centralize project/data root and Ollama endpoint in configuration; preserve existing defaults.
- Validate and lock Python dependencies and the new installable development setup.
- Separate optional health monitoring from batch processing, with macOS and Linux implementations or explicit opt-out.
- Maintain fixture-based checks on Ubuntu CI and local macOS. Keep heavyweight model checks opt-in.
- Add opt-in end-to-end smoke tests using a small permitted sample clip and locally installed Ollama models.
- Verify clean Ubuntu x86_64 and macOS ARM64 installs, then update support status.
