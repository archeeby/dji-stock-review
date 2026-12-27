# DJI Stock Review

Local-first pipeline for turning DJI drone footage into stock-footage candidates with AI-assisted metadata and human approval.

## What it does

1. Read GPS metadata from source video and optionally reverse-geocode coordinates using OpenStreetMap Nominatim.
2. Analyze camera motion and visual composition with OpenCV and NumPy.
3. Propose clip boundaries using motion/composition heuristics.
4. Analyze a middle frame of each candidate with Ollama `qwen3-vl:4b`.
5. Generate stock titles, descriptions, and keywords with Ollama `qwen3:4b`.
6. Review candidates in Streamlit, adjust trims/metadata, approve or reject.
7. Export approved clips and prepare stock-platform metadata.

**Original footage stays local.** AI output is advisory; approval is manual.

## Documentation

- [Architecture and dependency audit](docs/architecture.md)
- [Setup for macOS and Ubuntu](docs/setup.md)
- [Agent working instructions](AGENTS.md)

## Quick start

See [setup](docs/setup.md) for prerequisites, Ollama models, and verified vs. unverified platform support.

```bash
./scripts/start-review.sh
```

The application uses `~/workspace/DroneStock` as its data workspace and `~/workspace/DroneStock/dji-stock-review` as its Git repository. The default data root is the repository’s parent directory; set `DJI_STOCK_ROOT` to an absolute path for a separate workspace. Script execution is relative to the repository, independent of the current working directory.

## Publishing

Open **Publishing** in Streamlit and choose a platform, optional country, and batch size. Each platform has one active batch under `platforms/<platform>/publishing-batch/`. For Adobe, Pond5 and Shutterstock, the CSV maps to hard links to the current Approved exports. Existing platform upload folders stay separate. Open the batch folder in Finder on macOS and use the marketplace's manual upload workflow.

Select only the files that succeeded. **Mark as uploaded** records receipt and keeps the files staged. **Mark as submitted & clean** records submission for review and removes only those staged links. Unconfirmed files remain in the batch. **Cancel batch** clears the managed staging and preserves all confirmed statuses, including uploads that can be marked submitted later. Use **Update moderation status** to record outcomes and the explicit retry option to prepare returned clips. The ledger lives in `metadata/publications.json`.

Older workspaces can recover the five Pond5 pilot records through the legacy registration action, which verifies filenames and records the known IDs. The optional Pond5 price uses the CSV's USD field. The submission limit shown is advisory. Pond5 recommends preserving native resolution, aspect ratio, and frame rate, and lists non-native MP4 as unsupported. Pond5 has approved clips from our existing H.264 MP4 export workflows. Local preflight checks do not guarantee marketplace acceptance. [Pond5 CSV guidance](https://contributor.pond5.com/getting-started/preparing-your-files/) · [Pond5 footage requirements](https://contributor.pond5.com/getting-started/preparing-your-files-2/footage/)

Adobe batches use the official five-column UTF-8 CSV template. The default category is Travel (21). To set a different numeric category for a specific clip, add its original export filename and category number under the `adobe` object in `metadata/platform_category_overrides.json` before preparing the batch. Set the Contributor Portal metadata language to match your titles and keywords. **Regenerate CSV** upgrades a previously prepared Adobe batch in place and preserves category numbers already saved in its manifest. [Adobe CSV requirements](https://helpx.adobe.com/stock/contributor/manage-your-portfolio/csv-requirements-content.html)

Shutterstock **Regenerate CSV** repairs saved category rows in place and preserves batch membership and publication status.

Adobe and Pond5 Publishing check the exported video stream for the full 5–60-second duration range. Publishing shows measured exclusions and flags short clips in an existing batch while preserving its membership and recorded outcomes. A new Approved export that falls short is retried using the original frame timestamps inside its approved interval. If the interval has too few frames, adjust the trim in Review. Existing matching exports are reused and need a separate approved repair if their actual durations are too short.

New automatic candidates and new or edited Review trims require at least 5.1 seconds to allow for frame-boundary rounding. Existing approved trims of at least 5.0 seconds keep their saved boundaries when left unchanged. Exports still require at least 5.0 seconds of measured video.

iStock Full HD prepares media and an ESP metadata CSV. Compatible Full HD
exports stage by hard link. Other eligible clips render from the verified original
into a batch-owned rendition. A historical export with unverified frame selection is
blocked. Confirm the current Getty Creative Video profile and metadata policy before
publishing. Use **Regenerate CSV** for an existing media-ready batch or after
editing approved descriptions. Review and disambiguate keywords in ESP. Uploads
and submission remain manual.

## Platform status

- macOS Apple Silicon: primary development environment; no automated clean-machine verification yet.
- Ubuntu Linux x86_64: Python 3.12 fixture and real-media regressions run in hosted CI. Full production operation and a clean local installation remain separate checks.

No original videos, generated metadata, exports, or model weights are included in this repository.

## Local workspace layout

The Git repository is located inside the DroneStock workspace:

    ~/workspace/DroneStock/
      dji-stock-review/   Git repository and application
      originals/          Original DJI footage
      metadata/           Analysis and manual reviews
      exports/            Approved clips and stock metadata
      previews/           Generated previews
      covers/             Generated covers
      platforms/          Platform-specific data
      experiments/        Experimental exports
      reports/            Analysis reports
      logs/               Processing logs
      backups/            Local backups
      archive/            Archived files

Python environments (.venv and .venv312) currently live
in the workspace root.

Original videos, metadata, exports, and backups are not
stored in Git.
