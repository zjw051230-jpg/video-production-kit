from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_SCRIPTS = ROOT / "skills" / "manage-video-production" / "scripts"
sys.path.insert(0, str(WORKFLOW_SCRIPTS))

from workflow_state import (
    atomic_write_json,
    load_json,
    lock_path,
    mutate_json,
    os_lock,
    reconcile_intent,
    record_submit_intent,
    record_submit_outcome,
    replay_submit_journal,
    routing_profile,
    write_json,
)


INIT_CLI = WORKFLOW_SCRIPTS / "init_video_chat_workflow.py"
WORKFLOW_CLI = WORKFLOW_SCRIPTS / "manage_chat_workflow.py"
CHAT_ORDER = (
    "视频生成 | 任务理解与镜头规划", "视频生成 | 背景与关键帧", "视频生成 | 视频提示词",
    "视频生成 | 生成提交", "视频生成 | 监控", "视频生成 | 拉回", "视频生成 | 交付与复盘",
)


def ready_project(root: Path, profile: dict | None = None) -> Path:
    project = root / "project"
    initialized = subprocess.run(
        [sys.executable, str(INIT_CLI), "--project-root", str(project)],
        capture_output=True, text=True, encoding="utf-8",
    )
    if initialized.returncode:
        raise AssertionError(initialized.stdout + initialized.stderr)
    if profile is not None:
        atomic_write_json(project / ".codex" / "routing_profile.json", profile)
    table = project / ".codex" / "03_codexchat对应表.json"
    loaded_profile = profile or {}

    def configure(data: dict) -> None:
        for index, (name, chat) in enumerate(data["chats"].items(), 1):
            contract = loaded_profile.get(name, {})
            chat.update({
                "thread_id": f"video-thread-{index}",
                "full_access_verified": True,
                "actual_model": contract.get("model", chat["model"]),
                "actual_reasoning_effort": contract.get("reasoning_effort", chat["reasoning_effort"]),
                "model_verified": True,
            })

    mutate_json(table, configure)
    return project


class VideoWorkflowStateTests(unittest.TestCase):
    def test_os_lock_serializes_competing_writers_and_releases_killed_holder(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            checkpoint = root / "checkpoint.json"
            write_json(checkpoint, {"counter": 0})
            writer = (
                "from pathlib import Path; import sys; from workflow_state import mutate_json; "
                "p=Path(sys.argv[1]); n=int(sys.argv[2]); "
                "[mutate_json(p, lambda d: d.update(counter=d['counter']+1)) for _ in range(n)]"
            )
            env = dict(os.environ, PYTHONPATH=str(WORKFLOW_SCRIPTS), PYTHONDONTWRITEBYTECODE="1")
            processes = [
                subprocess.Popen([sys.executable, "-c", writer, str(checkpoint), "20"], env=env)
                for _ in range(4)
            ]
            self.assertEqual([process.wait(timeout=20) for process in processes], [0] * 4)
            self.assertEqual(load_json(checkpoint)["counter"], 80)
            self.assertEqual(load_json(checkpoint)["state_epoch"], 80)
            self.assertTrue(lock_path(checkpoint).exists())

            marker = root / "holder-ready"
            holder = (
                "from pathlib import Path\nimport sys,time\nfrom workflow_state import os_lock,lock_path\n"
                "p=Path(sys.argv[1]); marker=Path(sys.argv[2])\n"
                "with os_lock(lock_path(p)):\n    marker.write_text('locked')\n    time.sleep(60)\n"
            )
            lock_process = subprocess.Popen([sys.executable, "-c", holder, str(checkpoint), str(marker)], env=env)
            deadline = time.monotonic() + 10
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(marker.exists())
            lock_process.kill()
            lock_process.wait(timeout=10)
            mutate_json(checkpoint, lambda data: data.update(counter=data["counter"] + 1))
            self.assertEqual(load_json(checkpoint)["counter"], 81)
            self.assertTrue(lock_path(checkpoint).exists())

    def test_submit_journal_replay_and_corrupt_prefix_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary) / "project"
            intent = record_submit_intent(project, stage="生成提交", task_id="task-1")
            replay = replay_submit_journal(project)
            self.assertEqual(replay["needs_reconciliation"][0]["intent_id"], intent["intent_id"])
            record_submit_outcome(project, intent["intent_id"], "submitted")
            reconciled = record_submit_intent(project, stage="生成提交", task_id="task-2")
            reconcile_intent(project, reconciled["intent_id"], "not_submitted")
            self.assertEqual(len(replay_submit_journal(project)["needs_reconciliation"]), 0)
            journal = project / ".codex" / "submit-intents.jsonl"
            with journal.open("ab") as stream:
                stream.write(b'{"event":"intent","intent_id":"interrupted"')
                stream.flush()
                os.fsync(stream.fileno())
            replay = replay_submit_journal(project)
            self.assertTrue(replay["quarantined"])
            self.assertTrue(Path(replay["quarantined"]).is_file())
            self.assertEqual(replay["needs_reconciliation"], [])

            corrupt = Path(temporary) / "corrupt" / ".codex" / "submit-intents.jsonl"
            corrupt.parent.mkdir(parents=True)
            later = json.dumps({"event": "intent", "intent_id": "later"}).encode("utf-8") + b"\n"
            corrupt.write_bytes(b'{"event":"invalid"}\n' + later)
            with self.assertRaisesRegex(ValueError, "Corrupt submit journal prefix"):
                replay_submit_journal(corrupt)

    def test_revision_approval_retry_fences_routing_and_paid_intent(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            profile = {"视频生成 | 视频提示词": {"model": "gpt-5.5", "reasoning_effort": "low"}}
            project = ready_project(Path(temporary), profile)
            _, routing_revision = routing_profile(project, CHAT_ORDER)

            def run(*args: str) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [sys.executable, str(WORKFLOW_CLI), "--project-root", str(project), *args],
                    capture_output=True, text=True, encoding="utf-8",
                )

            self.assertEqual(run("request-approval", "--gate-id", "video-retry", "--stage", "视频提示词审核",
                                 "--summary", "review", "--input-revision", "r1", "--artifact-digest", "sha256:one",
                                 "--batch-limit", "3").returncode, 0)
            self.assertEqual(run("approve-gate", "--gate-id", "video-retry", "--reviewer", "reviewer-1").returncode, 0)

            def occupy(data: dict) -> None:
                target = data["chats"]["视频生成 | 视频提示词"]
                target["status"] = 1
                target["active_task"] = {"lease_id": "busy-lease", "lease_epoch": 1}

            mutate_json(project / ".codex" / "03_codexchat对应表.json", occupy)
            common = ("prepare-handoff", "--from-chat", "视频生成 | 监控", "--to-chat", "视频生成 | 视频提示词",
                      "--summary", "retry", "--require-approval", "video-retry", "--input-revision", "r1",
                      "--artifact-digest", "sha256:one", "--batch-limit", "3")
            busy = run(*common)
            self.assertEqual(busy.returncode, 2)
            retry_args = json.loads(busy.stdout)["retry_contract"]["arguments"]
            self.assertEqual(retry_args["require_approval"], ["video-retry"])
            self.assertEqual(retry_args["input_revision"], "r1")
            self.assertEqual(retry_args["artifact_digest"], "sha256:one")
            self.assertEqual(retry_args["batch_limit"], 3)

            def release(data: dict) -> None:
                target = data["chats"]["视频生成 | 视频提示词"]
                target["status"] = 0
                target["active_task"] = None

            mutate_json(project / ".codex" / "03_codexchat对应表.json", release)
            dispatch_proc = run(*common)
            self.assertEqual(dispatch_proc.returncode, 0, dispatch_proc.stderr)
            dispatch = json.loads(dispatch_proc.stdout)
            self.assertEqual(dispatch["model"], "gpt-5.5")
            self.assertEqual(dispatch["routing_profile_revision"], routing_revision)
            lease_id = dispatch["active_task"]["lease_id"]
            lease_epoch = dispatch["active_task"]["lease_epoch"]
            stale = run("complete", "--chat", "视频生成 | 视频提示词", "--lease-id", lease_id,
                        "--expected-epoch", str(lease_epoch + 1))
            self.assertNotEqual(stale.returncode, 0)
            stale_reclaim = run("reclaim-lease", "--chat", "视频生成 | 视频提示词",
                                "--expected-lease-id", "old-lease", "--reason", "stale reclaim")
            self.assertNotEqual(stale_reclaim.returncode, 0)
            self.assertEqual(run("reclaim-lease", "--chat", "视频生成 | 视频提示词",
                                 "--expected-lease-id", lease_id, "--expected-epoch", str(lease_epoch),
                                 "--reason", "recovery").returncode, 0)

            self.assertEqual(run("request-approval", "--gate-id", "video-revision", "--stage", "视频提示词审核",
                                 "--summary", "revision", "--input-revision", "r1", "--artifact-digest", "sha256:one",
                                 "--batch-limit", "3").returncode, 0)
            self.assertEqual(run("approve-gate", "--gate-id", "video-revision").returncode, 0)
            invalid = run("prepare-handoff", "--from-chat", "视频生成 | 监控", "--to-chat", "视频生成 | 视频提示词",
                          "--summary", "changed", "--require-approval", "video-revision", "--input-revision", "r2",
                          "--artifact-digest", "sha256:one", "--batch-limit", "3")
            self.assertEqual(invalid.returncode, 2)
            self.assertTrue(json.loads(invalid.stdout)["approval_invalidated"])
            self.assertEqual(run("request-approval", "--gate-id", "video-batch", "--stage", "视频提示词审核",
                                 "--summary", "batch", "--input-revision", "r2", "--artifact-digest", "sha256:two",
                                 "--batch-limit", "1").returncode, 0)
            self.assertEqual(run("approve-gate", "--gate-id", "video-batch").returncode, 0)
            over_limit = run("prepare-handoff", "--from-chat", "视频生成 | 监控", "--to-chat", "视频生成 | 视频提示词",
                             "--summary", "batch increase", "--require-approval", "video-batch",
                             "--input-revision", "r2", "--artifact-digest", "sha256:two", "--batch-limit", "2")
            self.assertEqual(over_limit.returncode, 2)
            self.assertTrue(json.loads(over_limit.stdout)["approval_invalidated"])

            missing_paid = run("prepare-handoff", "--from-chat", "视频生成 | 视频提示词",
                               "--to-chat", "视频生成 | 生成提交", "--summary", "paid")
            self.assertEqual(missing_paid.returncode, 2)
            self.assertTrue(json.loads(missing_paid.stdout)["approval_required"])
            self.assertEqual(run("request-approval", "--gate-id", "paid-video", "--stage", "视频生成提交审核",
                                 "--summary", "paid", "--input-revision", "r2", "--artifact-digest", "sha256:two",
                                 "--batch-limit", "1").returncode, 0)
            self.assertEqual(run("approve-gate", "--gate-id", "paid-video").returncode, 0)
            paid = run("prepare-handoff", "--from-chat", "视频生成 | 视频提示词", "--to-chat", "视频生成 | 生成提交",
                       "--summary", "paid", "--require-approval", "paid-video", "--input-revision", "r2",
                       "--artifact-digest", "sha256:two", "--batch-limit", "1")
            self.assertEqual(paid.returncode, 0, paid.stderr)
            paid_task = json.loads(paid.stdout)["active_task"]
            self.assertIn("submit_intent_id", paid_task)
            complete = run("complete", "--chat", "视频生成 | 生成提交", "--lease-id", paid_task["lease_id"],
                           "--expected-epoch", str(paid_task["lease_epoch"]))
            self.assertEqual(complete.returncode, 0, complete.stderr)
            replay = replay_submit_journal(project)
            self.assertEqual(replay["needs_reconciliation"], [])

            invalid_profile = project / ".codex" / "routing_profile.json"
            atomic_write_json(invalid_profile, {"视频生成 | 视频提示词": {
                "model": "gpt-5.6-sol", "reasoning_effort": "high"
            }})
            with self.assertRaisesRegex(ValueError, "cannot enable automatic high"):
                routing_profile(project, CHAT_ORDER, forbid_high=True)


if __name__ == "__main__":
    unittest.main()
