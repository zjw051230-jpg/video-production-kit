from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "manage-video-production" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import run_video
from video_provider import SeedanceVideoProvider, VideoProviderError
from workflow_state import load_json, mutate_json


class FakeProvider:
    def __init__(self, *, profile: dict | None = None, responses: list[object] | None = None):
        self.profile = profile or {
            "profile_name": "fake-fixture",
            "mode": "fixture",
            "verified_for_live_image_jobs": False,
        }
        self.config = {"route_alias": "test-route"}
        self.route_alias = "test-route"
        self.responses = list(responses or [])
        self.upload_calls: list[tuple[str, str]] = []
        self.submit_calls: list[dict] = []
        self.poll_calls: list[str] = []
        self.download_calls: list[str] = []

    def upload_asset(self, path: Path, media_type: str) -> dict:
        self.upload_calls.append((str(path), media_type))
        return {"filename": f"uploaded-{Path(path).name}"}

    def submit_video(self, payload: dict) -> dict:
        self.submit_calls.append(payload)
        if self.responses:
            item = self.responses.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
        return {"remote_id": f"remote-{len(self.submit_calls)}", "status": "queued"}

    def poll(self, remote_id: str) -> dict:
        self.poll_calls.append(remote_id)
        return {"status": "completed"}

    def download(self, remote_id: str) -> bytes:
        self.download_calls.append(remote_id)
        return f"video bytes for {remote_id}".encode()


class VideoGenerationTests(unittest.TestCase):
    def make_project(self, root: Path) -> Path:
        project = root / "project"
        project.mkdir()
        assets = []
        for asset_id in ("ref-1", "ref-2"):
            content = f"image {asset_id}".encode()
            path = project / "assets" / f"{asset_id}.bin"
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(content)
            assets.append({
                "asset_id": asset_id,
                "path": path.relative_to(project).as_posix(),
                "sha256": hashlib.sha256(content).hexdigest(),
                "media_type": "image",
                "role": "action_ref",
            })
        manifest = {
            "assets": assets,
            "shots": [
                {
                    "shot_id": "shot-01",
                    "transition_mode": "reanchor",
                    "prompt": "A person enters the room.",
                    "seconds": 5,
                    "aspect_ratio": "16:9",
                    "reference_images": ["ref-1"],
                },
                {
                    "shot_id": "shot-02",
                    "transition_mode": "editorial_cut",
                    "predecessor_shot_id": "shot-01",
                    "prompt": "The person sits down.",
                    "reference_images": ["ref-2"],
                },
            ],
        }
        (project / "project-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        return project

    def plan(self, project: Path, batch_id: str = "batch-test") -> dict:
        return run_video.plan_project(project, batch_id=batch_id)

    def approve(self, project: Path, batch_id: str, *, revision: str | None = None, limit: int | None = None) -> None:
        checkpoint = run_video.state_path(project)

        def action(state: dict) -> None:
            batch = state["batches"][batch_id]
            gate = state["approval_gates"][batch["approval_gate_id"]]
            gate["status"] = "approved"
            gate["batch_revision"] = revision if revision is not None else batch["batch_revision"]
            gate["batch_limit"] = limit if limit is not None else batch["batch_limit"]

        mutate_json(checkpoint, action)
        chat_checkpoint = run_video.chat_state_path(project)
        if chat_checkpoint.exists():
            def approve_chat(state: dict) -> None:
                batch = load_json(checkpoint)["batches"][batch_id]
                gate = state["approval_gates"][batch["approval_gate_id"]]
                gate["status"] = "approved"
                gate["batch_revision"] = revision if revision is not None else batch["batch_revision"]
                gate["input_revision"] = gate["batch_revision"]
                gate["batch_limit"] = limit if limit is not None else batch["batch_limit"]

            mutate_json(chat_checkpoint, approve_chat)

    def batch(self, project: Path, batch_id: str = "batch-test") -> dict:
        return load_json(run_video.state_path(project))["batches"][batch_id]

    def test_missing_and_wrong_revision_approval_block_submit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            project = self.make_project(Path(temporary))
            plan = self.plan(project)
            provider = FakeProvider()
            with self.assertRaisesRegex(ValueError, "not approved"):
                run_video.submit_batch(project, plan["batch_id"], provider)
            self.assertEqual(provider.submit_calls, [])

            self.approve(project, plan["batch_id"], revision="wrong-revision")
            with self.assertRaisesRegex(ValueError, "does not match"):
                run_video.submit_batch(project, plan["batch_id"], provider)
            self.assertEqual(provider.submit_calls, [])

    def test_unverified_live_image_profile_blocks_before_paid_post(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            project = self.make_project(Path(temporary))
            plan = self.plan(project)
            self.approve(project, plan["batch_id"])
            provider = FakeProvider(profile={"mode": "live", "verified_for_live_image_jobs": False})
            with self.assertRaisesRegex(ValueError, "not verified"):
                run_video.submit_batch(project, plan["batch_id"], provider)
            self.assertEqual(provider.submit_calls, [])
            self.assertEqual(provider.upload_calls, [])

    def test_dropped_paid_response_requires_reconciliation_before_retry(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            project = self.make_project(Path(temporary))
            plan = run_video.plan_project(project, batch_id="batch-test", shot_ids=["shot-01"])
            self.approve(project, plan["batch_id"])
            provider = FakeProvider(responses=[SystemExit("process stopped after paid POST")])
            with self.assertRaises(SystemExit):
                run_video.submit_batch(project, plan["batch_id"], provider)
            batch = self.batch(project)
            first_attempt = batch["shots"]["shot-01"]["attempts"][0]
            self.assertEqual(first_attempt["status"], "submitting")
            self.assertEqual(len(provider.submit_calls), 1)

            restarted_provider = FakeProvider(responses=[{"remote_id": "remote-retry", "status": "queued"}])
            with self.assertRaisesRegex(ValueError, "unresolved paid submit intent"):
                run_video.submit_batch(project, plan["batch_id"], restarted_provider)
            self.assertEqual(restarted_provider.submit_calls, [])
            batch = self.batch(project)
            first_attempt = batch["shots"]["shot-01"]["attempts"][0]
            self.assertEqual(first_attempt["status"], "needs_reconciliation")

            run_video.reconcile_attempt(
                project, batch_id=plan["batch_id"], attempt_id=first_attempt["attempt_id"], mark_not_created=True
            )
            retried = run_video.submit_batch(project, plan["batch_id"], restarted_provider)
            self.assertEqual(len(restarted_provider.submit_calls), 1)
            self.assertTrue(any(item.get("remote_id") == "remote-retry" for item in retried["submissions"]))

    def test_submit_outcome_journal_recovers_if_checkpoint_commit_was_interrupted(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            project = self.make_project(Path(temporary))
            plan = run_video.plan_project(project, batch_id="batch-test", shot_ids=["shot-01"])
            self.approve(project, plan["batch_id"])
            provider = FakeProvider(responses=[{"remote_id": "remote-durable", "status": "queued"}])
            first = run_video.submit_batch(project, plan["batch_id"], provider)
            attempt_id = first["submissions"][0]["attempt_id"]

            def interrupt_checkpoint(state: dict) -> None:
                attempt = state["batches"][plan["batch_id"]]["shots"]["shot-01"]["attempts"][0]
                attempt.update(status="submitting", remote_id=None, remote_status=None)

            mutate_json(run_video.state_path(project), interrupt_checkpoint)
            recovered = run_video.submit_batch(project, plan["batch_id"], FakeProvider())
            self.assertEqual(recovered["submissions"][0]["attempt_id"], attempt_id)
            self.assertTrue(recovered["submissions"][0]["skipped"])
            attempt = self.batch(project)["shots"]["shot-01"]["attempts"][0]
            self.assertEqual(attempt["remote_id"], "remote-durable")
            self.assertTrue(attempt["recovered_from_submit_journal"])

    def test_partial_failure_reaches_terminal_and_pullback_is_atomic(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            project = self.make_project(Path(temporary))
            plan = self.plan(project)
            self.approve(project, plan["batch_id"])
            provider = FakeProvider(responses=[
                {"remote_id": "remote-ok", "status": "completed"},
                VideoProviderError("Provider returned HTTP 422", response_received=True, status_code=422),
            ])
            submitted = run_video.submit_batch(project, plan["batch_id"], provider)
            self.assertEqual(submitted["terminal_summary"], {
                "total": 2, "success": 1, "failed": 1, "running": 0, "terminal": True,
            })
            pulled = run_video.pullback_batch(project, plan["batch_id"], provider)
            self.assertEqual(pulled["terminal_summary"]["terminal"], True)
            output = project / "6.生成结果" / plan["batch_id"] / "shot-01_v1.mp4"
            self.assertEqual(output.read_bytes(), b"video bytes for remote-ok")
            self.assertFalse(list(output.parent.glob("*.part")))
            batch = self.batch(project)
            failed = batch["shots"]["shot-02"]["attempts"][0]
            self.assertEqual(failed["status"], "submit_failed")
            self.assertEqual(failed["pullback_status"], "not_downloaded_failed")
            self.assertFalse(any(item.get("download_path") for item in batch["shots"]["shot-02"]["attempts"]))

    def test_rejected_take_is_excluded_and_replacing_canon_flags_downstream(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            project = self.make_project(Path(temporary))
            plan = self.plan(project)
            checkpoint = run_video.state_path(project)

            def add_reviewable_attempts(state: dict) -> None:
                batch = state["batches"][plan["batch_id"]]
                first = batch["shots"]["shot-01"]
                first["attempts"] = [
                    {"attempt_id": "take-rejected", "attempt_number": 1, "status": "downloaded", "download_path": "take-1.mp4"},
                    {"attempt_id": "take-accepted", "attempt_number": 2, "status": "downloaded", "download_path": "take-2.mp4"},
                    {"attempt_id": "take-replacement", "attempt_number": 3, "status": "downloaded", "download_path": "take-3.mp4"},
                ]
                batch["shots"]["shot-02"]["attempts"] = [
                    {"attempt_id": "child-take", "attempt_number": 1, "status": "downloaded"}
                ]

            mutate_json(checkpoint, add_reviewable_attempts)
            rejected = run_video.review_take(
                project, batch_id=plan["batch_id"], shot_id="shot-01", attempt_id="take-rejected",
                decision="reject", reviewer="reviewer", note="continuity issue",
            )
            self.assertIsNone(rejected["canon"])
            self.assertNotIn("shot-01", load_json(checkpoint)["canon"])

            accepted = run_video.review_take(
                project, batch_id=plan["batch_id"], shot_id="shot-01", attempt_id="take-accepted",
                decision="accept", reviewer="reviewer",
            )
            self.assertEqual(accepted["canon"]["attempt_id"], "take-accepted")
            replacement = run_video.review_take(
                project, batch_id=plan["batch_id"], shot_id="shot-01", attempt_id="take-replacement",
                decision="accept", reviewer="reviewer-2", note="new preferred take",
            )
            self.assertEqual(replacement["downstream_review_required"], ["shot-02"])
            state = load_json(checkpoint)
            self.assertEqual(state["canon"]["shot-01"]["attempt_id"], "take-replacement")
            self.assertTrue(state["shot_state"]["shot-02"]["downstream_review_required"])
            self.assertTrue(state["batches"][plan["batch_id"]]["shots"]["shot-02"]["downstream_review_required"])


class VideoProviderTests(unittest.TestCase):
    def fixture_profile(self) -> dict:
        return json.loads((ROOT / "skills/manage-video-production/contracts/seedance-rest.fixture.json").read_text())

    def test_injected_transport_exercises_upload_submit_poll_and_download(self) -> None:
        calls: list[tuple[str, str, bytes | None, dict | None]] = []

        def transport(method, url, headers, body, files):
            calls.append((method, url, body, files))
            if url.endswith("/api/upload/image"):
                return 200, b'{"filename":"ref-upload.png"}'
            if method == "POST" and url.endswith("/v1/videos"):
                return 200, b'{"id":"job-1","status":"queued"}'
            if url.endswith("/v1/videos/job-1/content"):
                return 200, b"fixture video bytes"
            if url.endswith("/v1/videos/job-1"):
                return 200, b'{"id":"job-1","status":"completed"}'
            return 404, b'{"error":"missing"}'

        provider = SeedanceVideoProvider({"base_url": "http://127.0.0.1:8765"}, self.fixture_profile(), transport=transport)
        with tempfile.TemporaryDirectory() as temporary:
            image = Path(temporary) / "reference.png"
            image.write_bytes(b"image")
            upload = provider.upload_image(image)
            self.assertEqual(upload["filename"], "ref-upload.png")
        submission = provider.submit_video({"reference_images": [upload["filename"]], "prompt": "a test"})
        polled = provider.poll(submission["remote_id"])
        content = provider.download(submission["remote_id"])
        self.assertEqual(submission["remote_id"], "job-1")
        self.assertEqual(polled["status"], "completed")
        self.assertEqual(content, b"fixture video bytes")
        self.assertEqual([call[0] for call in calls], ["POST", "POST", "GET", "GET"])
        self.assertIsNotNone(calls[0][3])

    def test_live_endpoint_validation_and_secret_redaction(self) -> None:
        live_profile = {
            "profile_name": "live-test",
            "mode": "live",
            "endpoints": {"submit_video": "/v1/videos"},
        }
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            SeedanceVideoProvider({"base_url": "http://example.test"}, live_profile, transport=lambda *args: (200, b"{}"))

        profile = self.fixture_profile()
        profile["endpoints"]["get_video"] = "/v1/videos/{id}?Signature=signature-secret&token=query-secret&X-Amz-Signature=aws-secret"

        def failing_transport(method, url, headers, body, files):
            return 500, b'{"error":"provider failure","api_key":"key-secret","token":"body-secret"}'

        provider = SeedanceVideoProvider(
            {"base_url": "http://127.0.0.1:8765", "api_key": "key-secret", "get_retries": 0},
            profile,
            transport=failing_transport,
        )
        with self.assertRaises(VideoProviderError) as raised:
            provider.poll("job-1")
        message = str(raised.exception)
        for secret in ("signature-secret", "query-secret", "aws-secret", "key-secret", "body-secret"):
            self.assertNotIn(secret, message)

    def test_live_unverified_profile_blocks_image_submit_and_402_maps_to_balance_error(self) -> None:
        calls = []

        def transport(method, url, headers, body, files):
            calls.append(method)
            return 402, b'{"error":"insufficient_balance"}'

        live = {"profile_name": "live", "mode": "live", "verified_for_live_image_jobs": False,
                "endpoints": {"submit_video": "https://api.example.test/v1/videos"}}
        provider = SeedanceVideoProvider({}, live, transport=transport)
        with self.assertRaisesRegex(VideoProviderError, "not verified"):
            provider.submit_video({"reference_images": ["image"]})
        self.assertEqual(calls, [])

        fixture = self.fixture_profile()
        provider = SeedanceVideoProvider({"base_url": "http://127.0.0.1:8765"}, fixture, transport=transport)
        from video_provider import BalanceExhaustedError

        with self.assertRaises(BalanceExhaustedError):
            provider.submit_video({"prompt": "text-only"})
        self.assertEqual(calls, ["POST"])

    def test_get_retries_transient_statuses_with_gets_only(self) -> None:
        calls: list[str] = []

        def transport(method, url, headers, body, files):
            calls.append(method)
            if len(calls) < 3:
                return 503, b'{"error":"temporarily unavailable"}'
            return 200, b'{"id":"job-1","status":"completed"}'

        profile = self.fixture_profile()
        provider = SeedanceVideoProvider(
            {"base_url": "http://127.0.0.1:8765", "get_retries": 2, "backoff_seconds": 0},
            profile,
            transport=transport,
        )
        self.assertEqual(provider.poll("job-1")["status"], "completed")
        self.assertEqual(calls, ["GET", "GET", "GET"])


if __name__ == "__main__":
    unittest.main()
