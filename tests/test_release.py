from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TEXT_SUFFIXES = {".md", ".txt", ".json", ".py", ".ps1", ".yaml", ".yml", ".js", ".html"}
FORBIDDEN_TEXT = (
    "q1" + ".com",
    "Glacier" + "BaaS",
    "zjw051230-jpg/" + "word2video4BC",
)


class ReleaseAcceptanceTests(unittest.TestCase):
    def test_package_validator_accepts_repository(self) -> None:
        result = subprocess.run(
            [sys.executable, "-B", "scripts/validate_package.py", "--package-root", "."],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_no_forbidden_domains_or_stale_repository_url(self) -> None:
        matches: list[str] = []
        for path in ROOT.rglob("*"):
            relative = path.relative_to(ROOT)
            if any(part in {".git", ".anti-codex-state", "__pycache__"} for part in relative.parts):
                continue
            if not path.is_file() or path.suffix.lower() not in TEXT_SUFFIXES:
                continue
            try:
                content = path.read_text(encoding="utf-8-sig")
            except UnicodeDecodeError as exc:
                self.fail(f"Non-UTF-8 text file {relative}: {exc}")
            for forbidden in FORBIDDEN_TEXT:
                if forbidden.casefold() in content.casefold():
                    matches.append(f"{relative}: {forbidden}")
        self.assertEqual(matches, [], "Forbidden text remains:\n" + "\n".join(matches))

    def test_task_log_append_and_read_round_trip_with_workspace_root(self) -> None:
        logger = ROOT / "skills/maintain-task-log/scripts/task_log.py"
        with tempfile.TemporaryDirectory(prefix="video-task-log-") as temp_dir:
            workspace = Path(temp_dir) / "workspace"
            base = [sys.executable, "-B", str(logger)]
            append = subprocess.run(
                base
                + [
                    "append",
                    "--workspace-root",
                    str(workspace),
                    "--task-id",
                    "T20261214-010203",
                    "--phase",
                    "开始",
                    "--project",
                    "Release Test",
                    "--summary",
                    "portable log",
                    "--did",
                    "append and read a temporary workspace log",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(append.returncode, 0, append.stdout + append.stderr)

            read = subprocess.run(
                base + ["read", "--workspace-root", str(workspace), "--task-id", "T20261214-010203"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(read.returncode, 0, read.stdout + read.stderr)
            records = json.loads(read.stdout)
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["任务ID"], "T20261214-010203")
            self.assertEqual(records[0]["项目"], "Release Test")
            log_path = workspace / "视频本体/03_运行日志/task-log.jsonl"
            self.assertTrue(log_path.is_file())

    def test_manifest_and_windows_safety_contracts(self) -> None:
        manifest = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8-sig"))
        self.assertEqual(manifest["name"], "video-production-kit")
        self.assertEqual(manifest["version"], "2.3.0")
        self.assertEqual(manifest["environment_dependency"], "media-production-env")
        self.assertEqual(manifest["workspace_schema"], 2)
        self.assertEqual(manifest["skills"], ["maintain-task-log", "manage-video-production", "seedance-20"])

        installer = (ROOT / "install.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("& $layoutScript @layoutArguments", installer)
        self.assertIn("if (-not $UpdateOnly -or $MigrateLegacy)", installer)
        self.assertIn("$layoutArguments['MigrateLegacy'] = $true", installer)

        snapshot = (ROOT / "skills/manage-video-production/scripts/snapshot-project.ps1").read_text(
            encoding="utf-8-sig"
        )
        for excluded in (".codex", ".git", "credentials.json", "doubao_api_config.json", "ReparsePoint"):
            self.assertIn(excluded, snapshot)


if __name__ == "__main__":
    unittest.main()
