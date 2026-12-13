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
SCRIPTS = ROOT / "skills" / "manage-video-production" / "scripts"
CONTRACTS = ROOT / "skills" / "manage-video-production" / "contracts"
sys.path.insert(0, str(SCRIPTS))

import import_voice_handoff
import run_video
from assemble_video import assemble_video
from delivery_qc import run_delivery_qc
from workflow_state import load_json


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


class VoiceHandoffTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not ffmpeg_available():
            raise unittest.SkipTest("FFmpeg and FFprobe are required for voice handoff media tests")

    def media(self, directory: Path, filename: str, source: str, output_args: list[str]) -> Path:
        target = directory / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", source, *output_args, str(target)]
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        self.assertGreater(target.stat().st_size, 0)
        return target

    def make_bundle(
        self,
        directory: Path,
        *,
        include_captions: bool = False,
        missing: bool = False,
        run_id: str = "run_demo_01",
    ) -> tuple[Path, dict]:
        bundle = directory / f"voice-bundle-{run_id}"
        audio_dir = bundle / "audio"
        audio_dir.mkdir(parents=True)
        manifest = json.loads((CONTRACTS / "voice-handoff.v1.example.json").read_text(encoding="utf-8"))
        manifest["run_id"] = run_id
        manifest["include_captions"] = include_captions
        manifest["tracks"][0].pop("caption_text", None)
        if missing:
            manifest["missing_line_ids"] = list(manifest["required_line_ids"])
            manifest["tracks"] = []
        else:
            audio = self.media(
                audio_dir,
                "line_001_v01.mp3",
                "sine=frequency=440:duration=2.4:sample_rate=48000",
                ["-codec:a", "libmp3lame", "-q:a", "5"],
            )
            manifest["tracks"][0]["sha256"] = sha256(audio)
            if include_captions:
                manifest["tracks"][0]["caption_text"] = "你好，世界。"
        manifest["track_count"] = len(manifest["tracks"])
        (bundle / "voice-handoff.v1.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        return bundle, manifest

    def test_golden_contract_structure_with_synthetic_audio(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            bundle, manifest = self.make_bundle(Path(temporary))
            schema = json.loads((CONTRACTS / "voice-handoff.v1.schema.json").read_text(encoding="utf-8"))
            self.assertEqual(set(manifest), set(schema["required"]))
            self.assertEqual(set(manifest["tracks"][0]), set(schema["$defs"]["track"]["required"]))
            validated = import_voice_handoff.validate_handoff_bundle(bundle)
            self.assertEqual(validated["contract"], "media-production-voice-handoff.v1")
            self.assertEqual(validated["track_count"], 1)

    def test_relocated_bundle_imports_using_only_relative_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            temporary_root = Path(temporary)
            bundle, _ = self.make_bundle(temporary_root)
            relocated = temporary_root / "relocated" / "portable-bundle"
            relocated.parent.mkdir()
            shutil.move(str(bundle), str(relocated))
            project = temporary_root / "project"
            project.mkdir()

            result = import_voice_handoff.import_voice_bundle(project, relocated)

            self.assertTrue(result["ok"])
            self.assertEqual(result["imported_count"], 1)
            imported_audio = Path(result["tracks"][0]["audio_path"])
            self.assertTrue(imported_audio.is_file())
            self.assertEqual(imported_audio.relative_to(project.resolve()).as_posix(), "data/imported-voice/run_demo_01/audio/line_001_v01.mp3")
            self.assertEqual(sha256(imported_audio), result["tracks"][0]["sha256"])

    def test_sha256_drift_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            bundle, _ = self.make_bundle(Path(temporary))
            audio = bundle / "audio" / "line_001_v01.mp3"
            audio.write_bytes(audio.read_bytes() + b"drift")
            with self.assertRaisesRegex(ValueError, "SHA-256 checksum mismatch"):
                import_voice_handoff.validate_handoff_bundle(bundle)

    def test_parent_traversal_and_symlink_escape_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            bundle, manifest = self.make_bundle(base)
            manifest["tracks"][0]["audio_relpath"] = "../outside.mp3"
            (bundle / "voice-handoff.v1.json").write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "strictly relative|traversal"):
                import_voice_handoff.validate_handoff_bundle(bundle)

        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            bundle, manifest = self.make_bundle(base)
            outside = base / "outside.mp3"
            shutil.copyfile(bundle / "audio" / "line_001_v01.mp3", outside)
            linked = bundle / "audio" / "escaped.mp3"
            linked.symlink_to(outside)
            manifest["tracks"][0]["audio_relpath"] = "audio/escaped.mp3"
            manifest["tracks"][0]["sha256"] = sha256(outside)
            (bundle / "voice-handoff.v1.json").write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "outside the bundle directory"):
                import_voice_handoff.validate_handoff_bundle(bundle)

    def test_duplicate_line_id_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            bundle, manifest = self.make_bundle(Path(temporary))
            manifest["tracks"].append(dict(manifest["tracks"][0]))
            manifest["track_count"] = 2
            (bundle / "voice-handoff.v1.json").write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Duplicate line_id"):
                import_voice_handoff.validate_handoff_bundle(bundle)

    def test_missing_required_line_needs_explicit_partial_import_opt_in(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            bundle, _ = self.make_bundle(base, missing=True, run_id="run_partial")
            project = base / "project"
            project.mkdir()
            with self.assertRaisesRegex(ValueError, "allow-missing"):
                import_voice_handoff.import_voice_bundle(project, bundle)

            command = [
                sys.executable,
                str(SCRIPTS / "run_video.py"),
                "--project-root",
                str(project),
                "import-voice",
                "--bundle-dir",
                str(bundle),
                "--allow-missing",
            ]
            result = subprocess.run(command, cwd=ROOT, text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(
                set(payload),
                {"ok", "run_id", "imported_count", "missing_line_ids", "import_manifest_path", "tracks"},
            )
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["missing_line_ids"], ["line_001"])
            self.assertEqual(payload["imported_count"], 0)

    def test_caption_omission_and_opt_in_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            project = base / "project"
            project.mkdir()
            omitted_bundle, _ = self.make_bundle(base, run_id="run_no_caption")
            included_bundle, _ = self.make_bundle(base, include_captions=True, run_id="run_with_caption")

            omitted = import_voice_handoff.import_voice_bundle(project, omitted_bundle)
            included = import_voice_handoff.import_voice_bundle(project, included_bundle)
            omitted_track = omitted["tracks"][0]
            included_track = included["tracks"][0]
            self.assertNotIn("caption_text", omitted_track)
            self.assertEqual(included_track["caption_text"], "你好，世界。")
            self.assertNotIn("caption_text", import_voice_handoff.build_voice_cues(
                {"tracks": [omitted_track]}, [{"line_id": "line_001", "start_sec": 0.5}]
            )[0])
            self.assertEqual(import_voice_handoff.build_voice_cues(
                {"tracks": [included_track]}, [{"line_id": "line_001", "start_sec": 0.5}]
            )[0]["caption_text"], "你好，世界。")

    def test_repeat_import_is_idempotent_for_matching_run_and_digests(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            bundle, _ = self.make_bundle(base)
            project = base / "project"
            project.mkdir()
            first = import_voice_handoff.import_voice_bundle(project, bundle)
            before = Path(first["tracks"][0]["audio_path"]).read_bytes()
            second = import_voice_handoff.import_voice_bundle(project, bundle)
            self.assertEqual(first["import_manifest_path"], second["import_manifest_path"])
            self.assertEqual(first["tracks"], second["tracks"])
            self.assertEqual(Path(second["tracks"][0]["audio_path"]).read_bytes(), before)
            state = load_json(run_video.state_path(project))
            self.assertEqual(list(state["imported_voice_runs"]), ["run_demo_01"])

    def test_imported_voice_bundle_assembles_and_passes_delivery_qc(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            bundle, _ = self.make_bundle(base, include_captions=True, run_id="run_e2e")
            project = base / "project"
            assets = project / "assets"
            assets.mkdir(parents=True)
            clip = self.media(
                assets,
                "portrait.mp4",
                "color=c=navy:s=640x360:r=30:d=3",
                ["-an", "-c:v", "libx264", "-pix_fmt", "yuv420p"],
            )
            imported = import_voice_handoff.import_voice_bundle(project, bundle)
            cues = import_voice_handoff.build_voice_cues(
                {"tracks": imported["tracks"]}, [{"line_id": "line_001", "start_sec": 0.2}]
            )
            plan = {
                "schema_version": 1,
                "edit_plan_id": "voice-handoff-e2e",
                "batch_id": "voice-handoff-test",
                "output_profile": {
                    "width": 1080,
                    "height": 1920,
                    "fps": 30,
                    "fit_mode": "pad",
                    "mute_source_audio": True,
                    "audio_sample_rate": 48000,
                },
                "clips": [{"shot_id": "shot-01", "take_path": str(clip), "in_sec": 0, "out_sec": 3}],
                "voice_cues": cues,
                "captions": {"emit_srt": True, "burn_in": False},
            }
            plan_path = project / "edit-plan.json"
            plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

            assembled = assemble_video(project, plan_path)
            qc = run_delivery_qc(project, plan_path, assembled["media_path"])

            self.assertTrue(qc["qc_passed"], qc["checks"])
            self.assertTrue(Path(assembled["media_path"]).is_file())
            srt = Path(assembled["srt_path"]).read_text(encoding="utf-8")
            self.assertIn("你好，世界。", srt)
            self.assertIn("00:00:00,200", srt)
            self.assertIn("00:00:02,600", srt)
            probed = subprocess.run(
                ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", assembled["media_path"]],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=True,
            )
            metadata = json.loads(probed.stdout)
            video = next(stream for stream in metadata["streams"] if stream["codec_type"] == "video")
            audio = next(stream for stream in metadata["streams"] if stream["codec_type"] == "audio")
            self.assertEqual((video["width"], video["height"], video["codec_name"]), (1080, 1920, "h264"))
            self.assertEqual(audio["codec_name"], "aac")
            self.assertAlmostEqual(float(video["avg_frame_rate"].split("/")[0]) / float(video["avg_frame_rate"].split("/")[1]), 30, delta=0.1)


if __name__ == "__main__":
    unittest.main()
