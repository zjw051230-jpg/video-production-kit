#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path


REQUIRED = (
    "manifest.json",
    "install.ps1",
    "New-VideoProject.ps1",
    "scripts/Initialize-BodyResourceLayout.ps1",
    "scripts/Resolve-Env4BC.ps1",
    "scripts/Update-Toolkit.ps1",
    "scripts/test_install.ps1",
    "scripts/validate_package.py",
    ".github/workflows/validate.yml",
    "README.md",
    "SECURITY.md",
    "CHANGELOG.md",
    "docs/首次安装与使用.md",
    "docs/发布边界.md",
    "skills/maintain-task-log/SKILL.md",
    "skills/maintain-task-log/scripts/task_log.py",
    "skills/manage-video-production/SKILL.md",
    "skills/manage-video-production/references/chat-workflow.md",
    "skills/manage-video-production/scripts/manage_chat_workflow.py",
    "skills/manage-video-production/scripts/init_video_chat_workflow.py",
    "skills/manage-video-production/scripts/workflow_state.py",
    "skills/manage-video-production/scripts/validate_video_project.py",
    "skills/manage-video-production/scripts/video_provider.py",
    "skills/manage-video-production/scripts/run_video.py",
    "skills/manage-video-production/scripts/import_voice_handoff.py",
    "skills/manage-video-production/scripts/assemble_video.py",
    "skills/manage-video-production/scripts/delivery_qc.py",
    "skills/manage-video-production/scripts/snapshot-project.ps1",
    "skills/manage-video-production/contracts/seedance-rest.fixture.json",
    "skills/manage-video-production/contracts/voice-handoff.v1.schema.json",
    "skills/manage-video-production/contracts/voice-handoff.v1.example.json",
    "skills/manage-video-production/contracts/edit-plan.v1.schema.json",
    "skills/seedance-20/SKILL.md",
    "tests/test_release.py",
)
FORBIDDEN_NAMES = {
    "credentials.json",
    "doubao_api_config.json",
    "task-log.jsonl",
    "Configure-SeedanceApi.ps1",
    "Configure-SeedanceApi-GUI.pyw",
    "VideoToolkitSetup.pyw",
    "Seedance API配置工具.exe",
    "cc-switch.exe",
}
FORBIDDEN_SUFFIXES = {
    ".db", ".sqlite", ".sqlite3", ".mp4", ".mov", ".mkv", ".avi", ".mp3", ".wav"
}
TEXT_SUFFIXES = {
    ".md", ".txt", ".json", ".py", ".ps1", ".yaml", ".yml", ".js", ".html"
}
SECRET_PATTERNS = (
    re.compile(r"\bgh[opsu]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r'"api_key"\s*:\s*"(?!YOUR_API_KEY|你的API_KEY|<[^>]+>|\*+|\s*")[^"]{12,}"', re.I),
)
FORBIDDEN_DOMAIN_PARTS = (("q1", ".com"), ("Glacier", "BaaS"))
EXPECTED_REPOSITORY = "https://github.com/zjw051230-jpg/video-production-kit"


def should_skip_tree_path(relative: Path) -> bool:
    return any(part in {".git", ".anti-codex-state"} for part in relative.parts)


def validate_package(root: Path) -> list[str]:
    errors: list[str] = []
    for relative in REQUIRED:
        if not (root / relative).is_file():
            errors.append(f"missing required file: {relative}")

    forbidden_domains = tuple("".join(parts).casefold() for parts in FORBIDDEN_DOMAIN_PARTS)
    for path in root.rglob("*"):
        relative = path.relative_to(root)
        if should_skip_tree_path(relative):
            continue
        parts = set(relative.parts)
        if "__pycache__" in parts or path.suffix.lower() == ".pyc":
            errors.append(f"cache file is not publishable: {relative}")
        if path.is_file() and path.name.lower() in FORBIDDEN_NAMES:
            errors.append(f"runtime/private file is not publishable: {relative}")
        if path.is_file() and path.suffix.lower() in FORBIDDEN_SUFFIXES:
            errors.append(f"media/database file is not publishable: {relative}")
        if path.is_file() and path.suffix.lower() in TEXT_SUFFIXES:
            try:
                content = path.read_text(encoding="utf-8-sig")
            except UnicodeDecodeError:
                errors.append(f"text file is not UTF-8: {relative}")
                continue
            if any(pattern.search(content) for pattern in SECRET_PATTERNS):
                errors.append(f"possible secret in: {relative}")
            lowered = content.casefold()
            for forbidden_domain in forbidden_domains:
                if forbidden_domain in lowered:
                    errors.append(f"forbidden internal domain in: {relative}")
                    break

    try:
        manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8-sig"))
        expected = {
            "name": "video-production-kit",
            "version": "2.3.0",
            "environment_dependency": "media-production-env",
            "workspace_schema": 2,
        }
        for key, value in expected.items():
            if manifest.get(key) != value:
                errors.append(f"manifest {key} must be {value}")
        if manifest.get("skills") != ["maintain-task-log", "manage-video-production", "seedance-20"]:
            errors.append("manifest skills must retain the three supported skills")
    except (OSError, json.JSONDecodeError) as exc:
        errors.append(f"invalid manifest: {exc}")

    resolver_path = root / "scripts/Resolve-Env4BC.ps1"
    updater_path = root / "scripts/Update-Toolkit.ps1"
    try:
        resolver = resolver_path.read_text(encoding="utf-8-sig")
        updater = updater_path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        errors.append(f"cannot read update contract: {exc}")
    else:
        if "SHA-256" not in resolver or "联系维护人员" not in resolver:
            errors.append("media environment local trust/stop contract is incomplete")
        if (
            EXPECTED_REPOSITORY not in updater
            or "pull --ff-only origin main" not in updater
            or "-UpdateOnly" not in updater
        ):
            errors.append("direct Git update contract is incomplete")

    return errors


def validate_install(workspace: Path, codex_home: Path) -> list[str]:
    errors: list[str] = []
    canonical = (
        "视频本体/01_程序与工具/3.skills/global",
        "视频本体/02_任务索引",
        "视频本体/03_运行日志/task-log.jsonl",
        "视频本体/04_模板与规范",
        "项目资源/1.projects",
        "项目资源/2.submission",
        "项目资源/3.skills",
        "项目资源/4.apis/seedance",
        "项目资源/5.summary",
        "项目资源/6.snapshot",
        "项目资源/00_本机缓存与测试",
    )
    for relative in canonical:
        if not (workspace / relative).is_dir():
            if not (relative.endswith("task-log.jsonl") and (workspace / relative).is_file()):
                errors.append(f"installed canonical path missing: {workspace / relative}")
    for relative in (
        "1.projects", "2.submission", "3.skills/global", "4.apis/seedance",
        "5.summary/global", "6.snapshot", "task-log.jsonl", "New-VideoProject.ps1",
    ):
        if not (workspace / relative).exists():
            errors.append(f"legacy compatibility path missing: {workspace / relative}")
    for skill in ("maintain-task-log", "manage-video-production", "seedance-20"):
        if not (codex_home / "skills" / skill / "SKILL.md").is_file():
            errors.append(f"installed Codex skill missing: {skill}")
    task_script = codex_home / "skills" / "maintain-task-log" / "scripts" / "task_log.py"
    if task_script.is_file():
        content = task_script.read_text(encoding="utf-8-sig")
        if "--workspace-root" not in content or "VIDEO_WORKSPACE_ROOT" not in content:
            errors.append("installed task logger lacks portable workspace selection")
        if str(workspace) not in content:
            errors.append("installed task logger was not mapped to the selected workspace")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--package-root", required=True)
    parser.add_argument("--workspace-root")
    parser.add_argument("--codex-home")
    args = parser.parse_args()
    root = Path(args.package_root).resolve()
    errors = validate_package(root)
    if args.workspace_root and args.codex_home:
        errors.extend(validate_install(Path(args.workspace_root).resolve(), Path(args.codex_home).resolve()))
    if errors:
        print("VALIDATION FAILED")
        for error in errors:
            print(f"- {error}")
        return 1
    print("VALIDATION PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
