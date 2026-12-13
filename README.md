# Video Production Kit

`video-production-kit` 2.3.0 is a Windows-first toolkit for planning, generating, assembling, and reviewing multi-shot video projects. The repository contains reusable code, contracts, blank templates, and operating guidance; project media, credentials, and delivery files stay in the user's workspace.

Official source: [zjw051230-jpg/video-production-kit](https://github.com/zjw051230-jpg/video-production-kit). The runtime dependency is [media-production-env](https://github.com/zjw051230-jpg/media-production-env); existing `env4BC` installations and package manifests remain supported.

## Production flow

```mermaid
flowchart LR
  A[立绘 / 故事大意] --> B[资产与连续性预检]
  B --> C[Seedance 生成编排]
  C --> D[Voice Handoff 导入]
  D --> E[FFmpeg 自动剪辑与技术质检]
  E --> F[人工复核门禁与交付]
```

The pipeline records project manifests, asset digests, shot batches, provider attempts, voice handoffs, edit plans, render provenance, quality reports, and approval gates. Generation and delivery are separate stages, with human review before prompt submission and final publication.

## Install

Install `media-production-env` first, then run the toolkit installer from a clean clone:

```powershell
Set-ExecutionPolicy -Scope Process Bypass
& ".\install.ps1" -WorkspaceRoot "D:\视频生成" -ProjectName "项目1"
```

The default workspace separates reusable tools and logs under `视频本体` from projects, media, API configuration, snapshots, and submissions under `项目资源`. Update through the registered checkout on `main`; the updater requires a clean tree and fast-forward pull. `-UpdateOnly` updates toolkit files without starting legacy migration.

## Synthetic offline walkthrough

This demo reads local workflow state only. It creates an empty project directory and prints an empty batch state without contacting a provider:

```bash
python -B -c "from pathlib import Path; Path('demo-project').mkdir(exist_ok=True)"
python -B skills/manage-video-production/scripts/run_video.py \
  --project-root demo-project status
```

For an actual project, preflight its manifest and referenced assets before planning a batch:

```bash
python -B skills/manage-video-production/scripts/validate_video_project.py \
  --project-root /path/to/project
python -B skills/manage-video-production/scripts/run_video.py \
  --project-root /path/to/project plan --batch-id demo-batch
```

Submitting jobs requires an approved plan and a local provider configuration. The included fixture profile supports deterministic local adapter tests; it is not a live service endpoint. Rendering requires FFmpeg. Delivery publication stays blocked until technical QC passes and a reviewer approves the delivery gate.

## Components

- `install.ps1` and `scripts/`: Windows installation, safe layout setup, environment resolution, package validation, and fast-forward updates.
- `skills/manage-video-production/`: project workflow, resumable video orchestration, voice handoff, FFmpeg assembly, delivery QC, and snapshots.
- `skills/maintain-task-log/`: append-only task logging with CLI and environment-based workspace selection.
- `skills/seedance-20/`: Seedance prompting and behavior contracts.
- `tests/` and `.github/workflows/validate.yml`: offline acceptance tests on Ubuntu and Windows.

## Security and compatibility

- Keep provider keys and private API configuration in the local workspace; never commit them or include them in prompts, task logs, snapshots, or submissions.
- Snapshot creation skips `.codex`, `.git`, API directories, credential files, environment files, transient files, Python caches, and reparse points.
- `media-production-env` is the canonical environment dependency. The legacy `env4BC` install directory and package name are accepted for migration compatibility.
- Windows PowerShell manages installation and workspace layout. The Python workflow tools are portable across Windows, macOS, and Linux when given a workspace path.

See [first install and use](docs/首次安装与使用.md), [release boundaries](docs/发布边界.md), and [security policy](SECURITY.md).
