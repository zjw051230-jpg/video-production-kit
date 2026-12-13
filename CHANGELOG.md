# Changelog

## 2.3.0

- Renamed package identity to `video-production-kit` and made `media-production-env` the canonical environment dependency; `env4BC` remains supported for existing installs and package manifests.
- Restricted toolkit updates to a clean `main` checkout and `git pull --ff-only origin main`; update installs no longer request legacy migration.
- Added preflight checks for all legacy layout conflicts before any directory moves, plus a Windows offline smoke test for install, update, environment lookup, protected fixtures, and snapshot exclusions.
- Added snapshot exclusions for private directories, credential files, transient files, Python caches, and reparse points.
- Made the global task logger workspace-selectable through `--workspace-root` and `VIDEO_WORKSPACE_ROOT`.
- Expanded package validation and Ubuntu/Windows CI for runtime contracts, release tests, and Seedance skill checks.
- Documented the project pipeline from continuity preflight through generation, voice handoff, FFmpeg assembly, quality checks, and approval-gated delivery.

## 2.2.0

- Split the workspace into reusable tools and logs under `视频本体` and user projects and assets under `项目资源`.
- Added one-time legacy directory migration and hidden compatibility links.
- Updated project creation, snapshots, task logging, and workflow instructions to use canonical paths.

## 2.1.0

- Standardized toolkit updates on a registered Git checkout using fast-forward pulls from `main`.
- Restricted environment bundle installs to local packages with a verified SHA-256 and a valid safety manifest.
- Separated local environment configuration from video project tooling.

## 2.0.0

- Added a registered update source and explicit protected-data boundaries.
- Added environment readiness checks and documented the independent environment package.

## 1.0.0

- First public version with workspace installation, project creation, task logging, and Seedance workflow guidance.
