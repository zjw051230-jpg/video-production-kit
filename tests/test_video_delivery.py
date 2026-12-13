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
sys.path.insert(0, str(SCRIPTS))

import run_video
from assemble_video import validate_edit_plan
from workflow_state import load_json, mutate_json


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


class VideoDeliveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not ffmpeg_available():
            raise unittest.SkipTest("FFmpeg and FFprobe are required for synthetic delivery tests")

    def media(self, directory: Path, filename: str, source: str, output_args: list[str]) -> Path:
        target = directory / filename
        command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", source, *output_args, str(target)]
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        self.assertGreater(target.stat().st_size, 0)
        return target

    def make_project(self, root: Path) -> tuple[Path, Path]:
        project = root / "project"
        assets = project / "assets"
        assets.mkdir(parents=True)
        self.media(assets, "red-landscape.mp4", "color=c=red:s=640x360:r=24:d=2", ["-an", "-c:v", "libx264", "-pix_fmt", "yuv420p"])
        self.media(assets, "blue-portrait.mp4", "color=c=blue:s=720x1280:r=25:d=2", ["-an", "-c:v", "libx264", "-pix_fmt", "yuv420p"])
        self.media(assets, "voice.wav", "sine=frequency=440:duration=1.1:sample_rate=48000", ["-c:a", "pcm_s16le"])
        self.media(assets, "silence.wav", "anullsrc=r=48000:cl=mono:d=1.1", ["-t", "1.1", "-c:a", "pcm_s16le"])
        plan_path = project / "edit-plan.json"
        plan = {
            "schema_version": 1,
            "edit_plan_id": "synthetic-delivery",
            "batch_id": "synthetic-batch",
            "output_profile": {
                "width": 1080,
                "height": 1920,
                "fps": 30,
                "fit_mode": "pad",
                "mute_source_audio": True,
                "audio_sample_rate": 48000,
            },
            "clips": [
                {"shot_id": "shot-red", "take_path": "assets/red-landscape.mp4", "in_sec": 0.1, "out_sec": 1.1},
                {"shot_id": "shot-blue", "take_path": "assets/blue-portrait.mp4", "in_sec": 0.2, "out_sec": 1.2},
            ],
            "voice_cues": [
                {
                    "cue_id": "voice-01",
                    "audio_path": "assets/voice.wav",
                    "start_sec": 0.4,
                    "duration_sec": 0.8,
                    "gain_db": 0,
                    "caption_text": "A synthetic voice cue.",
                },
            ],
            "captions": {"emit_srt": True, "burn_in": False},
        }
        plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return project, plan_path

    def cli(self, *args: str) -> tuple[subprocess.CompletedProcess[str], dict]:
        result = subprocess.run(
            [sys.executable, str(SCRIPTS / "run_video.py"), *args],
            cwd=ROOT,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError:
            self.fail(f"run_video.py returned non-JSON output: {result.stdout}\n{result.stderr}")
        return result, payload

    def approve_delivery(self, project: Path, edit_plan_id: str) -> None:
        gate_id = f"delivery_signoff:{edit_plan_id}"
        state_path = run_video.state_path(project)

        def approve(state: dict) -> None:
            state["approval_gates"][gate_id]["status"] = "approved"
            state["approval_gates"][gate_id]["reviewer"] = "synthetic-reviewer"

        mutate_json(state_path, approve)
        chat_path = run_video.chat_state_path(project)
        if chat_path.is_file():
            def approve_chat(state: dict) -> None:
                state["approval_gates"][gate_id]["status"] = "approved"
                state["approval_gates"][gate_id]["reviewer"] = "synthetic-reviewer"

            mutate_json(chat_path, approve_chat)

    def test_assemble_qc_approval_and_atomic_publish(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            project, plan_path = self.make_project(Path(temporary))
            plan_arg = str(plan_path)
            project_arg = str(project)
            staged = project / ".codex" / "staging" / "synthetic-delivery"
            submission = Path(temporary) / "submission" / "synthetic-delivery"

            assembled, result = self.cli("--project-root", project_arg, "assemble", "--edit-plan", plan_arg)
            self.assertEqual(assembled.returncode, 0, result)
            self.assertTrue(result["qc"]["qc_passed"], result["qc"])
            first_media_digest = result["delivery"]["media_sha256"]
            repeated, repeated_result = self.cli("--project-root", project_arg, "assemble", "--edit-plan", plan_arg)
            self.assertEqual(repeated.returncode, 0, repeated_result)
            self.assertEqual(repeated_result["delivery"]["media_sha256"], first_media_digest)
            result = repeated_result
            qc_report = load_json(staged / "delivery-qc-report.json")
            self.assertTrue(qc_report["qc_passed"])
            self.assertEqual(qc_report["edit_plan_digest"], result["delivery"]["edit_plan_digest"])
            self.assertEqual(qc_report["media_sha256"], result["delivery"]["media_sha256"])

            metadata = subprocess.run(
                ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(staged / "delivery.mp4")],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=True,
            )
            probed = json.loads(metadata.stdout)
            video = next(stream for stream in probed["streams"] if stream["codec_type"] == "video")
            audio = next(stream for stream in probed["streams"] if stream["codec_type"] == "audio")
            self.assertEqual((video["width"], video["height"]), (1080, 1920))
            self.assertEqual(video["codec_name"], "h264")
            self.assertEqual(video["pix_fmt"], "yuv420p")
            self.assertAlmostEqual(float(video["avg_frame_rate"].split("/")[0]) / float(video["avg_frame_rate"].split("/")[1]), 30, delta=0.1)
            self.assertEqual(audio["codec_name"], "aac")
            self.assertAlmostEqual(float(probed["format"]["duration"]), 2.0, delta=1 / 30)

            srt = (staged / "delivery.srt").read_text(encoding="utf-8")
            self.assertIn("00:00:00,400 --> 00:00:01,200", srt)
            self.assertIn("A synthetic voice cue.", srt)

            blocked, blocked_result = self.cli(
                "--project-root", project_arg, "publish", "--edit-plan-id", "synthetic-delivery",
                "--submission-dir", str(submission),
            )
            self.assertNotEqual(blocked.returncode, 0)
            self.assertIn("not approved", blocked_result["error"])
            self.assertFalse(submission.exists())

            self.approve_delivery(project, "synthetic-delivery")
            published, published_result = self.cli(
                "--project-root", project_arg, "publish", "--edit-plan-id", "synthetic-delivery",
                "--submission-dir", str(submission),
            )
            self.assertEqual(published.returncode, 0, published_result)
            self.assertEqual(set(published_result["files"]), {"delivery.mp4", "delivery.srt", "render-provenance.json", "delivery-qc-report.json"})
            before = {path.relative_to(submission).as_posix(): sha256(path) for path in submission.rglob("*") if path.is_file()}
            overwrite, overwrite_result = self.cli(
                "--project-root", project_arg, "publish", "--edit-plan-id", "synthetic-delivery",
                "--submission-dir", str(submission),
            )
            self.assertNotEqual(overwrite.returncode, 0)
            self.assertIn("Refusing to overwrite", overwrite_result["error"])
            self.assertEqual({path.relative_to(submission).as_posix(): sha256(path) for path in submission.rglob("*") if path.is_file()}, before)

            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            plan["voice_cues"][0]["audio_path"] = "assets/silence.wav"
            plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            failed, failed_result = self.cli("--project-root", project_arg, "assemble", "--edit-plan", plan_arg)
            self.assertEqual(failed.returncode, 1, failed_result)
            self.assertFalse(failed_result["qc"]["qc_passed"])
            failed_checks = {check["name"]: check["passed"] for check in failed_result["qc"]["checks"]}
            self.assertFalse(failed_checks["voice_audio_non_silent"])
            after = {path.relative_to(submission).as_posix(): sha256(path) for path in submission.rglob("*") if path.is_file()}
            self.assertEqual(after, before)

            blocked_after_failure, blocked_after_result = self.cli(
                "--project-root", project_arg, "publish", "--edit-plan-id", "synthetic-delivery",
                "--submission-dir", str(submission),
            )
            self.assertNotEqual(blocked_after_failure.returncode, 0)
            self.assertIn("QC has not passed", blocked_after_result["error"])
            self.assertEqual({path.relative_to(submission).as_posix(): sha256(path) for path in submission.rglob("*") if path.is_file()}, before)

    def test_rejects_traversal_and_cue_outside_timeline(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary) / "project"
            project.mkdir()
            base = {
                "schema_version": 1,
                "edit_plan_id": "unsafe-check",
                "batch_id": "batch",
                "output_profile": {"width": 1080, "height": 1920, "fps": 30, "fit_mode": "pad", "mute_source_audio": True, "audio_sample_rate": 48000},
                "clips": [{"shot_id": "shot", "take_path": "../outside.mp4", "in_sec": 0, "out_sec": 1}],
                "voice_cues": [],
                "captions": {"emit_srt": False, "burn_in": False},
            }
            with self.assertRaisesRegex(ValueError, "path traversal"):
                validate_edit_plan(base, project)
            outside = Path(temporary) / "outside.mp4"
            outside.write_bytes(b"synthetic")
            (project / "linked.mp4").symlink_to(outside)
            base["clips"][0]["take_path"] = "linked.mp4"
            with self.assertRaisesRegex(ValueError, "outside the allowed project/workspace roots"):
                validate_edit_plan(base, project)


if __name__ == "__main__":
    unittest.main()
