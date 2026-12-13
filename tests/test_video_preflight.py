from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
VALIDATOR = ROOT / "skills/manage-video-production/scripts/validate_video_project.py"
PROJECT_STATE_CHECK = ROOT / "skills/seedance-20/scripts/project_state_check.py"
CONTINUITY_CHECK = ROOT / "skills/seedance-20/scripts/continuity_chain_check.py"
EXTRACT_LAST_FRAME = ROOT / "skills/seedance-20/scripts/extract_last_frame.py"
FFMPEG = shutil.which("ffmpeg")


class VideoPreflightTests(unittest.TestCase):
    def make_project(self, project_root: Path) -> dict:
        project_root.mkdir(parents=True, exist_ok=True)
        asset_specs = [
            ("bg-room", "background_master", "image", {"background_group": "room"}),
            ("identity-01", "character_turnaround", "image", {}),
            *[(f"kf-{index}", "keyframe", "image", {}) for index in range(1, 6)],
        ]
        assets = []
        for asset_id, role, media_type, extra in asset_specs:
            content = f"test asset: {asset_id}".encode("utf-8")
            path = project_root / "assets" / f"{asset_id}.bin"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            asset = {
                "asset_id": asset_id,
                "path": path.relative_to(project_root).as_posix(),
                "sha256": hashlib.sha256(content).hexdigest(),
                "media_type": media_type,
                "role": role,
                **extra,
            }
            if role == "background_master":
                asset["approved"] = True
            assets.append(asset)
        return {
            "assets": assets,
            "shots": [
                {
                    "shot_id": "shot-01",
                    "transition_mode": "reanchor",
                    "status": "accepted",
                    "background_group": "room",
                    "character_shot": True,
                    "character_turnaround_asset_id": "identity-01",
                },
                {
                    "shot_id": "shot-02",
                    "transition_mode": "continuous",
                    "status": "planned",
                    "predecessor_shot_id": "shot-01",
                    "background_group": "room",
                    "character_shot": True,
                    "character_turnaround_asset_id": "identity-01",
                    "keyframes": [f"kf-{index}" for index in range(1, 6)],
                },
            ],
        }

    def run_preflight(self, project_root: Path, manifest: dict | None = None) -> subprocess.CompletedProcess[str]:
        if manifest is not None:
            (project_root / "project-manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
            )
        return subprocess.run(
            [sys.executable, str(VALIDATOR), "--project-root", str(project_root)],
            cwd=ROOT,
            text=True,
            capture_output=True,
        )

    def test_valid_project_passes(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project_root = Path(temp) / "project"
            manifest = self.make_project(project_root)
            result = self.run_preflight(project_root, manifest)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            report = json.loads(result.stdout)
            self.assertTrue(report["ok"])
            self.assertEqual(report["summary"]["verified_asset_files"], 7)

    def test_wrong_sha256_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project_root = Path(temp) / "project"
            manifest = self.make_project(project_root)
            manifest["assets"][0]["sha256"] = "0" * 64
            result = self.run_preflight(project_root, manifest)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("SHA-256", json.loads(result.stdout)["errors"][0])

    def test_path_traversal_and_symlink_escape_fail(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            project_root = base / "project"
            manifest = self.make_project(project_root)
            manifest["assets"][0]["path"] = "../outside.bin"
            result = self.run_preflight(project_root, manifest)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertTrue(any("escapes project root" in e for e in json.loads(result.stdout)["errors"]))

            outside = base / "outside.bin"
            outside.write_bytes(b"outside project")
            link = project_root / "assets" / "linked.bin"
            link.symlink_to(outside)
            manifest = self.make_project(project_root)
            manifest["assets"][0]["path"] = "assets/linked.bin"
            manifest["assets"][0]["sha256"] = hashlib.sha256(outside.read_bytes()).hexdigest()
            result = self.run_preflight(project_root, manifest)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertTrue(any("escapes project root" in e for e in json.loads(result.stdout)["errors"]))

    def test_missing_background_master_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project_root = Path(temp) / "project"
            manifest = self.make_project(project_root)
            manifest["assets"][0].pop("background_group")
            result = self.run_preflight(project_root, manifest)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertTrue(any("background group room" in e and "no background_master" in e
                                for e in json.loads(result.stdout)["errors"]))

    def test_continuous_shot_requires_five_keyframes(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project_root = Path(temp) / "project"
            manifest = self.make_project(project_root)
            manifest["shots"][1]["keyframes"] = ["kf-1", "kf-2", "kf-3", "kf-4"]
            result = self.run_preflight(project_root, manifest)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertTrue(any("at least 5 temporal anchor keyframes" in e
                                for e in json.loads(result.stdout)["errors"]))

    def test_predecessor_cycle_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project_root = Path(temp) / "project"
            manifest = self.make_project(project_root)
            manifest["shots"][0]["predecessor_shot_id"] = "shot-02"
            result = self.run_preflight(project_root, manifest)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertTrue(any("predecessor cycle" in e for e in json.loads(result.stdout)["errors"]))

    def make_continuity_project(self, root: Path, allowance: object) -> None:
        example_dir = root / "examples"
        example_dir.mkdir(parents=True)
        data = {
            "clips": [
                {
                    "clip_id": "parent",
                    "parent_clip_id": None,
                    "status": "accepted",
                    "observed_end_state": {"wardrobe": "blue coat"},
                },
                {
                    "clip_id": "child",
                    "parent_clip_id": "parent",
                    "status": "ready",
                    "planned_start_state": {"wardrobe": "red coat"},
                    "allowed_changes": allowance,
                    "accepted_deviations": [],
                    "continuity_breaks": [],
                    "transition_in": "axis reset",
                },
            ]
        }
        (example_dir / "demo-project-state.json").write_text(json.dumps(data), encoding="utf-8")

    def run_continuity(self, root: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(CONTINUITY_CHECK), str(root)],
            cwd=ROOT,
            text=True,
            capture_output=True,
        )

    def test_axis_reset_does_not_allow_wardrobe_change(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.make_continuity_project(root, ["axis reset"])
            result = self.run_continuity(root)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("immutable wardrobe changes", result.stdout)

    def test_typed_wardrobe_allowance_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.make_continuity_project(root, {"wardrobe": {"reason": "approved wardrobe change"}})
            result = self.run_continuity(root)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_project_state_rejects_parent_cycle(self) -> None:
        source = ROOT / "skills/seedance-20/examples/sequence-airport-arrival/project-state.json"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            example_dir = root / "examples" / "demo"
            example_dir.mkdir(parents=True)
            data = json.loads(source.read_text(encoding="utf-8"))
            data["clips"][0]["parent_clip_id"] = "clip_02"
            data["clips"][1]["parent_clip_id"] = "clip_01"
            state_path = example_dir / "project-state.json"
            state_path.write_text(json.dumps(data), encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(PROJECT_STATE_CHECK), str(root)],
                cwd=ROOT,
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("predecessor/parent clip cycle detected", result.stdout)

    def test_project_state_verifies_declared_asset_path_and_digest(self) -> None:
        source = ROOT / "skills/seedance-20/examples/sequence-airport-arrival/project-state.json"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            example_dir = root / "examples" / "demo"
            example_dir.mkdir(parents=True)
            asset_path = root / "assets" / "reference.bin"
            asset_path.parent.mkdir(parents=True)
            content = b"project state asset"
            asset_path.write_bytes(content)
            data = json.loads(source.read_text(encoding="utf-8"))
            data["world_bible"]["test_asset"] = {
                "path": "assets/reference.bin",
                "sha256": hashlib.sha256(content).hexdigest(),
            }
            state_path = example_dir / "project-state.json"
            state_path.write_text(json.dumps(data), encoding="utf-8")

            command = [sys.executable, str(PROJECT_STATE_CHECK), str(root)]
            valid = subprocess.run(command, cwd=ROOT, text=True, capture_output=True)
            self.assertEqual(valid.returncode, 0, valid.stdout + valid.stderr)

            data["world_bible"]["test_asset"]["sha256"] = "0" * 64
            state_path.write_text(json.dumps(data), encoding="utf-8")
            bad_hash = subprocess.run(command, cwd=ROOT, text=True, capture_output=True)
            self.assertEqual(bad_hash.returncode, 1, bad_hash.stdout + bad_hash.stderr)
            self.assertIn("asset SHA-256 mismatch", bad_hash.stdout)

            data["world_bible"]["test_asset"]["path"] = "../reference.bin"
            state_path.write_text(json.dumps(data), encoding="utf-8")
            escaped = subprocess.run(command, cwd=ROOT, text=True, capture_output=True)
            self.assertEqual(escaped.returncode, 1, escaped.stdout + escaped.stderr)
            self.assertIn("asset path escapes project root", escaped.stdout)

    @unittest.skipUnless(FFMPEG, "ffmpeg is required for the changing-clip extraction test")
    def test_extract_last_frame_returns_final_blue_frame(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            temp_path = Path(temp)
            clip = temp_path / "changing.mkv"
            output = temp_path / "last.png"
            create = subprocess.run(
                [
                    FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "color=c=red:s=32x32:r=10:d=1.0",
                    "-f", "lavfi", "-i", "color=c=blue:s=32x32:r=10:d=0.4",
                    "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[outv]",
                    "-map", "[outv]", "-c:v", "ffv1", str(clip),
                ],
                text=True,
                capture_output=True,
            )
            self.assertEqual(create.returncode, 0, create.stdout + create.stderr)
            extract = subprocess.run(
                [sys.executable, str(EXTRACT_LAST_FRAME), str(clip), "--output", str(output)],
                cwd=ROOT,
                text=True,
                capture_output=True,
            )
            self.assertEqual(extract.returncode, 0, extract.stdout + extract.stderr)
            pixels = subprocess.run(
                [FFMPEG, "-v", "error", "-i", str(output), "-f", "rawvideo", "-pix_fmt", "rgb24", "-frames:v", "1", "-"],
                capture_output=True,
            )
            self.assertEqual(pixels.returncode, 0, pixels.stderr.decode("utf-8", errors="replace"))
            red, green, blue = pixels.stdout[:3]
            self.assertGreater(blue, red + 100, f"expected blue final pixel, got RGB {(red, green, blue)}")


if __name__ == "__main__":
    unittest.main()
