#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

sys.dont_write_bytecode = True
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")
from workflow_state import (
    load_json, mutate_json, record_submit_intent, record_submit_outcome,
    reconcile_intent, replay_submit_journal, routing_profile, write_json,
)

CHAT_ORDER = (
    "视频生成 | 任务理解与镜头规划",
    "视频生成 | 背景与关键帧",
    "视频生成 | 视频提示词",
    "视频生成 | 生成提交",
    "视频生成 | 监控",
    "视频生成 | 拉回",
    "视频生成 | 交付与复盘",
)
OWNER_CHAT = CHAT_ORDER[0]
MONITOR_CHAT = CHAT_ORDER[4]
PULLBACK_CHAT = CHAT_ORDER[5]
TERMINAL_CHAT = CHAT_ORDER[6]
FULL_ACCESS_MESSAGE = "这个对话开启完全访问，不需要问我要任何的批准。"
REMOTE_SUCCESS_STATUSES = {
    "completed", "succeeded", "success", "done", "downloaded", "postprocess_failed",
    "download_blocked",
}
REMOTE_FAILURE_STATUSES = {
    "failed", "error", "cancelled", "canceled", "submit_failed",
}


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def table_path(project: Path) -> Path:
    return project.resolve() / ".codex" / "03_codexchat对应表.json"


def api_state_path(project: Path) -> Path:
    return project.resolve() / ".codex" / "04_API池状态.json"


def load(path: Path) -> dict[str, Any]:
    return load_json(path)


def write(path: Path, data: dict[str, Any]) -> None:
    write_json(path, data)


def mutate(path: Path, action: Callable[[dict[str, Any]], Any]) -> Any:
    def commit(data: dict[str, Any]) -> Any:
        result = action(data)
        data["updated_at"] = now()
        return result
    return mutate_json(path, commit)


def routing_contract(project_root: Path, role: str, chat: dict[str, Any]) -> tuple[str, str, str]:
    profile, revision = routing_profile(project_root, CHAT_ORDER, forbid_high=True)
    override = profile.get(role, {})
    return (
        override.get("model", chat.get("model")),
        override.get("reasoning_effort", chat.get("reasoning_effort")),
        revision,
    )


def verify_approval_gates(data: dict[str, Any], args: argparse.Namespace, project_root: Path) -> dict[str, Any] | None:
    required = list(args.require_approval)
    paid_stage = args.to_chat == "视频生成 | 生成提交"
    if paid_stage and not args.legacy_skip_approval and not required:
        return {"ready": False, "approval_required": True,
                "reason": "付费生成提交必须提供已批准的 --require-approval gate_id"}
    if args.legacy_skip_approval:
        return None
    gates = data.get("approval_gates", {})
    for gate_id in required:
        gate = gates.get(gate_id) if isinstance(gates, dict) else None
        if not isinstance(gate, dict) or gate.get("status") != "approved":
            return {"ready": False, "approval_required": True, "gate_id": gate_id,
                    "reason": "审批门禁不存在或尚未批准"}
        if Path(str(gate.get("project_root", ""))).resolve() != project_root.resolve():
            return {"ready": False, "approval_required": True, "approval_invalidated": True,
                    "gate_id": gate_id, "reason": "审批项目根目录与当前项目不匹配"}
        mismatches = {}
        for key, actual in (("input_revision", args.input_revision),
                            ("artifact_digest", args.artifact_digest)):
            if actual is not None and gate.get(key) != actual:
                mismatches[key] = {"approved": gate.get(key), "requested": actual}
        approved_limit = gate.get("batch_limit")
        if args.batch_limit is not None and approved_limit is not None and args.batch_limit > approved_limit:
            mismatches["batch_limit"] = {"approved_max": approved_limit, "requested": args.batch_limit}
        if mismatches:
            gate.update({"status": "invalidated", "invalidated_at": now(),
                         "invalidation": mismatches})
            return {"ready": False, "approval_required": True, "approval_invalidated": True,
                    "gate_id": gate_id, "mismatches": mismatches,
                    "reason": "审批版本或批量上限不匹配"}
    return None


def get_chat(data: dict[str, Any], name: str) -> dict[str, Any]:
    chat = data.get("chats", {}).get(name)
    if not isinstance(chat, dict):
        raise ValueError(f"未知Chat：{name}")
    return chat


def remote_terminal_summary(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ValueError(f"远端状态文件不存在：{path}")
    document = load(path)
    jobs = document.get("jobs", {}) if isinstance(document, dict) else {}
    values = list(jobs.values()) if isinstance(jobs, dict) else jobs if isinstance(jobs, list) else []
    statuses = [str(job.get("status") or "new").strip().lower()
                for job in values if isinstance(job, dict)]
    success = sum(status in REMOTE_SUCCESS_STATUSES for status in statuses)
    failed = sum(status in REMOTE_FAILURE_STATUSES for status in statuses)
    total = len(statuses)
    return {
        "state_file": str(path.resolve()), "total": total, "success": success,
        "failed": failed, "running": total - success - failed,
        "downloaded": sum(status == "downloaded" for status in statuses),
        "terminal": total > 0 and success + failed == total,
    }


def bootstrap_report(data: dict[str, Any]) -> dict[str, Any]:
    chats = data.get("chats", {})
    project_root = data.get("project_root") or "<项目>"
    profile, profile_revision = routing_profile(Path(project_root), CHAT_ORDER, forbid_high=True)
    missing_chats = [name for name in CHAT_ORDER if not isinstance(chats.get(name), dict)]
    missing_threads = [
        name for name in CHAT_ORDER
        if isinstance(chats.get(name), dict) and not chats[name].get("thread_id")
    ]
    unverified_access = [
        name for name in CHAT_ORDER
        if isinstance(chats.get(name), dict) and not chats[name].get("full_access_verified")
    ]
    unverified_models = [
        name for name in CHAT_ORDER
        if isinstance(chats.get(name), dict) and not chats[name].get("model_verified")
    ]
    model_mismatches = [
        {
            "chat": name,
            "required_model": profile.get(name, {}).get("model", chats[name].get("model")),
            "actual_model": chats[name].get("actual_model"),
            "required_reasoning_effort": profile.get(name, {}).get("reasoning_effort", chats[name].get("reasoning_effort")),
            "actual_reasoning_effort": chats[name].get("actual_reasoning_effort"),
        }
        for name in CHAT_ORDER
        if isinstance(chats.get(name), dict)
        and (
            chats[name].get("actual_model") not in (None, profile.get(name, {}).get("model", chats[name].get("model")))
            or chats[name].get("actual_reasoning_effort") not in (
                None, profile.get(name, {}).get("reasoning_effort", chats[name].get("reasoning_effort"))
            )
        )
    ]
    thread_ids = [
        chats[name].get("thread_id") for name in CHAT_ORDER
        if isinstance(chats.get(name), dict) and chats[name].get("thread_id")
    ]
    duplicate_threads = sorted({item for item in thread_ids if thread_ids.count(item) > 1})
    automatic_contract_errors = []
    for name in CHAT_ORDER:
        chat = chats.get(name)
        if not isinstance(chat, dict):
            continue
        model = profile.get(name, {}).get("model", chat.get("model"))
        effort = profile.get(name, {}).get("reasoning_effort", chat.get("reasoning_effort"))
        if effort == "high":
            automatic_contract_errors.append(f"{name}禁止自动使用high")
        if model == "gpt-5.6-sol" and effort != "medium":
            automatic_contract_errors.append(f"{name}的sol自动合同最高只能是medium")
    record_chat = chats.get(TERMINAL_CHAT) if isinstance(chats.get(TERMINAL_CHAT), dict) else {}
    record_policy_errors = []
    if record_chat.get("feedback_required") is not False:
        record_policy_errors.append(f"{TERMINAL_CHAT}.feedback_required必须为false")
    if record_chat.get("feedback_to") is not None:
        record_policy_errors.append(f"{TERMINAL_CHAT}.feedback_to必须为null")
    if record_chat.get("next_chat") is not None:
        record_policy_errors.append(f"{TERMINAL_CHAT}.next_chat必须为null")
    if data.get("record_is_one_way") is not True:
        record_policy_errors.append("record_is_one_way必须为true")
    creation_contracts = {
        name: {
            "model": profile.get(name, {}).get("model", chats[name].get("model")),
            "reasoning_effort": profile.get(name, {}).get("reasoning_effort", chats[name].get("reasoning_effort")),
            "routing_profile_revision": profile_revision,
            "prompt_file": chats[name].get("prompt_file"),
            "initial_message": chats[name].get("initial_message") or FULL_ACCESS_MESSAGE,
            "access_verification": {
                "command": "verify-access",
                "project_root": project_root,
                "chat": name,
                "must_run_in_target_chat": True,
            },
        }
        for name in CHAT_ORDER if isinstance(chats.get(name), dict)
    }
    ready = not (
        missing_chats or missing_threads or unverified_access or unverified_models
        or model_mismatches or duplicate_threads or record_policy_errors or automatic_contract_errors
    )
    return {
        "ready": ready,
        "bootstrap_required": not ready,
        "entry_chat": OWNER_CHAT,
        "required_chats": list(CHAT_ORDER),
        "missing_chats": missing_chats,
        "missing_threads": missing_threads,
        "unverified_full_access": unverified_access,
        "unverified_models": unverified_models,
        "model_mismatches": model_mismatches,
        "duplicate_thread_ids": duplicate_threads,
        "chat_creation_contracts": creation_contracts,
        "record_policy_errors": record_policy_errors,
        "automatic_contract_errors": automatic_contract_errors,
        "next_action": (
            f"使用Codex任务工具把当前任务命名为‘{OWNER_CHAT}’，创建另外六个独立任务，"
            "按chat_creation_contracts创建每个任务，并把initial_message作为第一条消息；"
            "每个目标Chat必须自己运行verify-access，再登记实际模型、实际推理强度和thread ID"
            if not ready else "入口Chat必须通过prepare-handoff派发工作，不得单Chat代做下游阶段"
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="原子管理多Chat视频生成工作流")
    parser.add_argument("--project-root", required=True, type=Path)
    sub = parser.add_subparsers(dest="command", required=True)

    register = sub.add_parser("register")
    register.add_argument("--chat", required=True)
    register.add_argument("--thread-id", required=True)
    register.add_argument("--host-id", default="local")
    register.add_argument("--actual-model", required=True)
    register.add_argument("--actual-reasoning-effort", required=True)

    restore_model = sub.add_parser("restore-contract-model")
    restore_model.add_argument("--chat", required=True)
    restore_model.add_argument("--actual-model", required=True)
    restore_model.add_argument("--actual-reasoning-effort", required=True)

    mark_high = sub.add_parser("mark-manual-high")
    mark_high.add_argument("--chat", required=True)

    verify_access = sub.add_parser("verify-access")
    verify_access.add_argument("--chat", required=True)

    status = sub.add_parser("set-status")
    status.add_argument("--chat", required=True)
    status.add_argument("--status", required=True, type=int, choices=(0, 1))

    handoff = sub.add_parser("prepare-handoff")
    handoff.add_argument("--from-chat", required=True)
    handoff.add_argument("--to-chat", required=True)
    handoff.add_argument("--task-id", default="")
    handoff.add_argument("--summary", required=True)
    handoff.add_argument("--remote-state-file", type=Path)
    handoff.add_argument("--require-approval", action="append", default=[])
    handoff.add_argument("--input-revision")
    handoff.add_argument("--artifact-digest")
    handoff.add_argument("--batch-limit", type=int)
    handoff.add_argument("--legacy-skip-approval", action="store_true",
                         help="Legacy test compatibility only; bypass mandatory paid-stage approval.")

    complete = sub.add_parser("complete")
    complete.add_argument("--chat", required=True)
    complete.add_argument("--lease-id", required=True)
    complete.add_argument("--expected-epoch", type=int)

    fail_task = sub.add_parser("fail-task")
    fail_task.add_argument("--chat", required=True)
    fail_task.add_argument("--lease-id", required=True)
    fail_task.add_argument("--expected-epoch", type=int)
    fail_task.add_argument("--error-code", default="runtime_error")
    fail_task.add_argument("--reason", required=True)

    reclaim = sub.add_parser("reclaim-lease")
    reclaim.add_argument("--chat", required=True)
    reclaim.add_argument("--expected-lease-id", required=True)
    reclaim.add_argument("--expected-epoch", type=int)
    reclaim.add_argument("--reason", required=True)

    req_gate = sub.add_parser("request-approval")
    req_gate.add_argument("--gate-id", required=True)
    req_gate.add_argument("--stage", required=True)
    req_gate.add_argument("--summary", required=True)
    req_gate.add_argument("--task-id", default="")
    req_gate.add_argument("--input-revision")
    req_gate.add_argument("--artifact-digest")
    req_gate.add_argument("--batch-limit", type=int)

    approve = sub.add_parser("approve-gate")
    approve.add_argument("--gate-id", required=True)
    approve.add_argument("--reviewer", default="user")
    approve.add_argument("--note", default="")

    reject = sub.add_parser("reject-gate")
    reject.add_argument("--gate-id", required=True)
    reject.add_argument("--reviewer", default="user")
    reject.add_argument("--reason", required=True)

    acknowledge = sub.add_parser("ack-feedback")
    acknowledge.add_argument("--chat", required=True)
    acknowledge.add_argument("--from-chat", required=True)
    acknowledge.add_argument("--lease-id", required=True)

    sub.add_parser("show")
    sub.add_parser("check-pause")
    sub.add_parser("bootstrap-status")
    sub.add_parser("replay-submit-journal")

    outcome = sub.add_parser("record-submit-outcome")
    outcome.add_argument("--intent-id", required=True)
    outcome.add_argument("--outcome", required=True)
    outcome.add_argument("--detail", action="append", default=[])

    reconcile = sub.add_parser("reconcile-intent")
    reconcile.add_argument("--intent-id", required=True)
    reconcile.add_argument("--outcome", required=True)
    reconcile.add_argument("--detail", action="append", default=[])
    args = parser.parse_args()
    path = table_path(args.project_root)

    if args.command == "replay-submit-journal":
        print(json.dumps(replay_submit_journal(args.project_root), ensure_ascii=False, indent=2))
        return 0

    if args.command in {"record-submit-outcome", "reconcile-intent"}:
        details = dict(item.split("=", 1) for item in args.detail if "=" in item)
        if args.command == "record-submit-outcome":
            event = record_submit_outcome(args.project_root, args.intent_id, args.outcome, details=details)
        else:
            event = reconcile_intent(args.project_root, args.intent_id, args.outcome, details=details)
        print(json.dumps(event, ensure_ascii=False, indent=2))
        return 0

    if args.command == "show":
        print(json.dumps(load(path), ensure_ascii=False, indent=2))
        return 0

    if args.command == "check-pause":
        state_path = api_state_path(args.project_root)
        state = load(state_path) if state_path.exists() else {"workflow_paused": False}
        print(json.dumps(state, ensure_ascii=False, indent=2))
        return 3 if state.get("workflow_paused") else 0

    if args.command == "bootstrap-status":
        report = bootstrap_report(load(path))
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ready"] else 4

    if args.command == "verify-access":
        def action(data: dict[str, Any]) -> dict[str, Any]:
            chat = get_chat(data, args.chat)
            probe = path.parent / f".full-access-probe-{chat.get('order', 0)}.tmp"
            payload = os.urandom(24).hex()
            try:
                probe.write_text(payload, encoding="utf-8")
                if probe.read_text(encoding="utf-8") != payload:
                    raise RuntimeError("权限探测读回内容不一致")
            except OSError as error:
                raise RuntimeError(
                    "完全访问探测失败；请在Codex界面把当前任务切换为完全访问后重试："
                    f"{error}"
                ) from error
            finally:
                probe.unlink(missing_ok=True)
            chat["full_access_verified"] = True
            chat["access_probe"] = {
                "verified_at": now(),
                "probe_directory": str(path.parent.resolve()),
                "write_read_delete_verified": True,
                "verified_in_target_chat": True,
            }
            report = bootstrap_report(data)
            data["workflow_ready"] = report["ready"]
            data["bootstrap_required"] = not report["ready"]
            return {"chat": args.chat, "full_access_verified": True, "bootstrap": report}
        print(json.dumps(mutate(path, action), ensure_ascii=False))
        return 0

    if args.command == "register":
        def action(data: dict[str, Any]) -> dict[str, Any]:
            chat = get_chat(data, args.chat)
            required_model, required_effort, profile_revision = routing_contract(args.project_root, args.chat, chat)
            if args.actual_model != required_model:
                raise ValueError(
                    f"模型不匹配：{args.chat} 要求 {required_model}，实际 {args.actual_model}"
                )
            if args.actual_reasoning_effort != required_effort:
                raise ValueError(
                    f"思考程度不匹配：{args.chat} 要求 {required_effort}，"
                    f"实际 {args.actual_reasoning_effort}"
                )
            if args.actual_reasoning_effort == "high":
                raise ValueError("禁止登记自动sol/high合同；high只能由用户手动临时开启")
            for name, existing in data.get("chats", {}).items():
                if name != args.chat and existing.get("thread_id") == args.thread_id:
                    raise ValueError(f"thread_id已登记给其他Chat：{name}")
            chat["thread_id"] = args.thread_id
            chat["host_id"] = args.host_id
            chat["actual_model"] = args.actual_model
            chat["actual_reasoning_effort"] = args.actual_reasoning_effort
            chat["model_verified"] = True
            chat["routing_profile_revision"] = profile_revision
            report = bootstrap_report(data)
            data["workflow_ready"] = report["ready"]
            data["bootstrap_required"] = not report["ready"]
            return {"chat": chat, "bootstrap": report}
        result = mutate(path, action)
        print(json.dumps(result, ensure_ascii=False))
        return 0

    if args.command == "set-status":
        def action(data: dict[str, Any]) -> dict[str, Any]:
            chat = get_chat(data, args.chat)
            if args.status == 1:
                raise ValueError("不得手动占用Chat；必须使用prepare-handoff创建任务租约")
            if chat.get("active_task"):
                raise ValueError("Chat仍有活动任务；必须使用带正确lease-id的complete结束")
            chat["status"] = args.status
            return {"chat": args.chat, "status": args.status}
        print(json.dumps(mutate(path, action), ensure_ascii=False))
        return 0

    if args.command == "restore-contract-model":
        def action(data: dict[str, Any]) -> dict[str, Any]:
            chat = get_chat(data, args.chat)
            required_model, required_effort, profile_revision = routing_contract(args.project_root, args.chat, chat)
            if args.actual_model != required_model or args.actual_reasoning_effort != required_effort:
                raise ValueError(
                    f"尚未恢复合同设置：要求 {required_model}/{required_effort}，"
                    f"实际 {args.actual_model}/{args.actual_reasoning_effort}"
                )
            chat["actual_model"] = args.actual_model
            chat["actual_reasoning_effort"] = args.actual_reasoning_effort
            chat["model_verified"] = True
            chat["temporary_high_active"] = False
            chat["routing_profile_revision"] = profile_revision
            return {"chat": args.chat, "restored": True}
        print(json.dumps(mutate(path, action), ensure_ascii=False))
        return 0

    if args.command == "mark-manual-high":
        def action(data: dict[str, Any]) -> dict[str, Any]:
            chat = get_chat(data, args.chat)
            required_model, required_effort, _ = routing_contract(args.project_root, args.chat, chat)
            if required_model != "gpt-5.6-sol" or required_effort != "medium":
                raise ValueError("只有合同模型为gpt-5.6-sol的Chat允许用户手动临时开启high")
            chat["temporary_high_active"] = True
            chat["actual_model"] = "gpt-5.6-sol"
            chat["actual_reasoning_effort"] = "high"
            chat["model_verified"] = False
            return {
                "chat": args.chat, "temporary_high_active": True,
                "required_before_handoff_or_complete": "恢复合同模型和medium后运行restore-contract-model",
            }
        print(json.dumps(mutate(path, action), ensure_ascii=False))
        return 0

    if args.command == "complete":
        def action(data: dict[str, Any]) -> dict[str, Any]:
            chat = get_chat(data, args.chat)
            active = chat.get("active_task")
            if not isinstance(active, dict):
                raise ValueError(f"Chat没有可完成的活动任务：{args.chat}")
            if active.get("lease_id") != args.lease_id:
                raise ValueError("lease-id不匹配；拒绝结束或清空其他任务")
            if args.expected_epoch is not None and active.get("lease_epoch") != args.expected_epoch:
                raise ValueError("expected-epoch不匹配；拒绝完成过期租约")
            chat["status"] = 0
            completed = {**active, "completed_at": now()}
            chat["last_completed_task"] = completed
            chat["active_task"] = None
            feedback_target_name = chat.get("feedback_to")
            feedback_contract = None
            if chat.get("temporary_high_active"):
                raise ValueError("当前Chat仍处于用户手动开启的sol/high；必须先恢复合同模型和medium再完成")
            one_way_terminal = args.chat == TERMINAL_CHAT
            if not one_way_terminal and chat.get("feedback_required") and feedback_target_name:
                feedback_target = get_chat(data, feedback_target_name)
                waiting = feedback_target.get("waiting_for_feedback")
                acknowledgement_required = bool(
                    isinstance(waiting, dict)
                    and waiting.get("lease_id") == args.lease_id
                    and waiting.get("from_chat") == args.chat
                )
                feedback_contract = {
                    "to_chat": feedback_target_name,
                    "thread_id": feedback_target.get("thread_id"),
                    "host_id": feedback_target.get("host_id", "local"),
                    "lease_id": args.lease_id,
                    "task_ID": active.get("task_ID"),
                    "acknowledgement_required": acknowledgement_required,
                    "acknowledge_command": {
                        "command": "ack-feedback",
                        "chat": feedback_target_name,
                        "from_chat": args.chat,
                        "lease_id": args.lease_id,
                    } if acknowledgement_required else None,
                }
            if active.get("submit_intent_id"):
                record_submit_outcome(
                    args.project_root, active["submit_intent_id"], "submitted",
                    details={"lease_id": args.lease_id, "chat": args.chat},
                )
            return {
                "chat": args.chat,
                "status": 0,
                "completed_task": completed,
                "feedback_contract": feedback_contract,
                "one_way_terminal": one_way_terminal,
                "report_to_owner": False if one_way_terminal else bool(feedback_contract),
            }
        print(json.dumps(mutate(path, action), ensure_ascii=False))
        return 0

    if args.command == "fail-task":
        def action(data: dict[str, Any]) -> dict[str, Any]:
            chat = get_chat(data, args.chat)
            active = chat.get("active_task")
            if not isinstance(active, dict):
                raise ValueError(f"Chat没有活动任务可上报失败：{args.chat}")
            if active.get("lease_id") != args.lease_id:
                raise ValueError("lease-id不匹配；拒绝上报其他任务失败")
            if args.expected_epoch is not None and active.get("lease_epoch") != args.expected_epoch:
                raise ValueError("expected-epoch不匹配；拒绝报告过期租约")
            failed = {
                **active, "failed_at": now(), "error_code": args.error_code,
                "reason": args.reason, "chat": args.chat,
            }
            chat["status"] = 0
            chat["active_task"] = None
            chat["last_failed_task"] = failed
            data.setdefault("incident_history", []).append(failed)
            owner_name = data.get("workflow_owner", OWNER_CHAT)
            owner = get_chat(data, owner_name)
            waiting = owner.get("waiting_for_feedback")
            if isinstance(waiting, dict) and waiting.get("lease_id") == args.lease_id:
                owner["waiting_for_feedback"] = None
            return {"chat": args.chat, "status": 0, "escalate_to": owner_name,
                    "owner_thread_id": owner.get("thread_id"), "incident": failed}
        print(json.dumps(mutate(path, action), ensure_ascii=False))
        return 0

    if args.command == "reclaim-lease":
        def action(data: dict[str, Any]) -> dict[str, Any]:
            chat = get_chat(data, args.chat)
            active = chat.get("active_task")
            if not isinstance(active, dict):
                raise ValueError(f"Chat当前没有占用中的租约：{args.chat}")
            if active.get("lease_id") != args.expected_lease_id:
                raise ValueError("expected-lease-id不匹配；拒绝回收更新的租约")
            if args.expected_epoch is not None and active.get("lease_epoch") != args.expected_epoch:
                raise ValueError("expected-epoch不匹配；拒绝回收过期租约")
            reclaimed = {**active, "reclaimed_at": now(), "reason": args.reason, "chat": args.chat}
            chat["status"] = 0
            chat["active_task"] = None
            chat["last_reclaimed_task"] = reclaimed
            data.setdefault("incident_history", []).append({"type": "lease_reclaimed", **reclaimed})
            owner_name = data.get("workflow_owner", OWNER_CHAT)
            owner = get_chat(data, owner_name)
            waiting = owner.get("waiting_for_feedback")
            if isinstance(waiting, dict) and waiting.get("lease_id") == active.get("lease_id"):
                owner["waiting_for_feedback"] = None
            return {"chat": args.chat, "status": 0, "reclaimed": reclaimed}
        print(json.dumps(mutate(path, action), ensure_ascii=False))
        return 0

    if args.command == "request-approval":
        def action(data: dict[str, Any]) -> dict[str, Any]:
            gates = data.setdefault("approval_gates", {})
            binding = {
                "gate_id": args.gate_id, "stage": args.stage,
                "project_root": str(args.project_root.resolve()),
                "input_revision": args.input_revision, "artifact_digest": args.artifact_digest,
                "batch_limit": args.batch_limit,
            }
            existing = gates.get(args.gate_id)
            if isinstance(existing, dict):
                if any(existing.get(key) != value for key, value in binding.items()):
                    raise ValueError("gate_id已绑定其他审批版本；请使用新的gate_id")
                return existing
            gate = {**binding, "task_ID": args.task_id or None, "summary": args.summary,
                    "status": "pending", "requested_at": now(), "decided_at": None,
                    "reviewer": None, "note": None}
            gates[args.gate_id] = gate
            return gate
        print(json.dumps(mutate(path, action), ensure_ascii=False))
        return 0

    if args.command in {"approve-gate", "reject-gate"}:
        def action(data: dict[str, Any]) -> dict[str, Any]:
            gates = data.setdefault("approval_gates", {})
            gate = gates.get(args.gate_id)
            if not isinstance(gate, dict):
                raise ValueError(f"审批门禁不存在：{args.gate_id}")
            if args.command == "approve-gate":
                gate.update(status="approved", decision="approved", decided_at=now(),
                            reviewer=args.reviewer, note=args.note or None)
            else:
                gate.update(status="rejected", decision="rejected", decided_at=now(),
                            reviewer=args.reviewer, note=args.reason)
            return gate
        print(json.dumps(mutate(path, action), ensure_ascii=False))
        return 0

    if args.command == "ack-feedback":
        def action(data: dict[str, Any]) -> dict[str, Any]:
            chat = get_chat(data, args.chat)
            waiting = chat.get("waiting_for_feedback")
            if not isinstance(waiting, dict):
                raise ValueError(f"Chat当前没有等待中的反馈：{args.chat}")
            if waiting.get("from_chat") != args.from_chat or waiting.get("lease_id") != args.lease_id:
                raise ValueError("反馈来源或lease-id不匹配；拒绝恢复主对话")
            source = get_chat(data, args.from_chat)
            completed = source.get("last_completed_task")
            if not isinstance(completed, dict) or completed.get("lease_id") != args.lease_id:
                raise ValueError("下属Chat尚未以该lease-id完成任务，不能确认反馈")
            chat["last_acknowledged_feedback"] = {
                **waiting,
                "acknowledged_at": now(),
            }
            chat["waiting_for_feedback"] = None
            return {
                "chat": args.chat,
                "waiting_for_feedback": None,
                "resumed": True,
                "completed_task": completed,
            }
        print(json.dumps(mutate(path, action), ensure_ascii=False))
        return 0

    if args.command == "prepare-handoff":
        def action(data: dict[str, Any]) -> dict[str, Any]:
            if args.from_chat == args.to_chat:
                raise ValueError("禁止Chat向自己交接任务")
            source = get_chat(data, args.from_chat)
            target = get_chat(data, args.to_chat)
            state_path = api_state_path(args.project_root)
            api_state = load(state_path) if state_path.exists() else {"workflow_paused": False}
            if api_state.get("workflow_paused"):
                if args.to_chat != OWNER_CHAT:
                    return {
                        "ready": False,
                        "paused": True,
                        "reason": api_state.get("pause_reason") or "API工作流已暂停",
                        "required_target": OWNER_CHAT,
                    }
                if not target.get("thread_id"):
                    raise ValueError(f"{OWNER_CHAT}尚未登记thread_id")
                model, reasoning_effort, profile_revision = routing_contract(args.project_root, args.to_chat, target)
                return {
                    "ready": True,
                    "emergency": True,
                    "thread_id": target["thread_id"],
                    "host_id": target.get("host_id", "local"),
                    "model": model,
                    "reasoning_effort": reasoning_effort,
                    "routing_profile_revision": profile_revision,
                    "prompt_file": target["prompt_file"],
                    "dispatch_contract": {
                        "thread_id": target["thread_id"],
                        "host_id": target.get("host_id", "local"),
                        "model": model,
                        "reasoning_effort": reasoning_effort,
                        "prompt_file": target["prompt_file"],
                        "defaults_forbidden": True,
                    },
                    "message_requirement": "余额不足紧急消息；完成恢复前不得派发其他Chat",
                }
            if args.from_chat == TERMINAL_CHAT:
                raise ValueError(f"{TERMINAL_CHAT}是单向终止阶段；禁止向主线程或任何其他Chat交接、汇报")
            if source.get("temporary_high_active"):
                raise ValueError("来源Chat仍处于用户手动开启的sol/high；必须先恢复合同模型和medium再交接")
            bootstrap = bootstrap_report(data)
            if not bootstrap["ready"]:
                data["workflow_ready"] = False
                data["bootstrap_required"] = True
                return bootstrap
            owner_name = data.get("workflow_owner", OWNER_CHAT)
            waiting = source.get("waiting_for_feedback")
            if args.from_chat == owner_name and isinstance(waiting, dict):
                return {
                    "ready": False,
                    "source_waiting": True,
                    "from_chat": args.from_chat,
                    "waiting_for_feedback": waiting,
                    "required_action": "停止继续处理；使用Codex任务等待工具等待指定thread反馈",
                }
            approval_block = verify_approval_gates(data, args, args.project_root)
            if approval_block:
                approval_block.setdefault("required_action", "请更新审批版本或运行 approve-gate 后重试")
                return approval_block
            terminal_gate = None
            if args.to_chat == PULLBACK_CHAT:
                if args.from_chat != MONITOR_CHAT:
                    raise ValueError("拉回任务只能由监控Chat在整批远端任务终态后交接")
                if args.remote_state_file is None:
                    raise ValueError("交接给拉回Chat必须提供 --remote-state-file")
                terminal_gate = remote_terminal_summary(args.remote_state_file.resolve())
                if not terminal_gate["terminal"]:
                    return {
                        "ready": False, "terminal_gate": terminal_gate,
                        "reason": "整批远端任务尚未结束；必须满足 success + failed == total",
                        "required_action": "监控Chat继续查询；不得占用或通知拉回Chat",
                    }
            retry_payload = (
                args.from_chat, args.to_chat, args.task_id, args.summary,
                str(args.remote_state_file or ""), tuple(args.require_approval),
                args.input_revision or "", args.artifact_digest or "", args.batch_limit,
            )
            retry_key = hashlib.sha256("\0".join(map(str, retry_payload)).encode("utf-8")).hexdigest()[:12]
            retry_automation_id = f"video-chat-retry-{target.get('order', 0)}-{retry_key}"
            if target.get("status") == 1 or target.get("active_task"):
                retry = int(data.get("busy_retry_minutes", 5))
                retry_after = (datetime.now().astimezone() + timedelta(minutes=retry)).isoformat(timespec="seconds")
                retry_contract = {
                    "automation_id": retry_automation_id,
                    "dedupe_key": retry_key,
                    "schedule": {"kind": "once", "run_at": retry_after},
                    "action": "重新执行同一prepare-handoff；若仍忙碌则按新合同再设5分钟定时器",
                    "arguments": {
                        "from_chat": args.from_chat,
                        "to_chat": args.to_chat,
                        "task_ID": args.task_id or None,
                        "summary": args.summary,
                        "remote_state_file": str(args.remote_state_file.resolve()) if args.remote_state_file else None,
                        "require_approval": list(args.require_approval),
                        "input_revision": args.input_revision,
                        "artifact_digest": args.artifact_digest,
                        "batch_limit": args.batch_limit,
                    },
                }
                data.setdefault("pending_retries", {})[retry_automation_id] = {
                    **retry_contract,
                    "requested_at": now(),
                }
                return {
                    "ready": False,
                    "to_chat": args.to_chat,
                    "retry_minutes": retry,
                    "retry_after": retry_after,
                    "timer_required": True,
                    "retry_contract": retry_contract,
                    "active_task": target.get("active_task"),
                }
            if not target.get("thread_id"):
                raise ValueError(f"目标Chat尚未登记thread_id：{args.to_chat}")
            if target.get("full_access_required") and not target.get("full_access_verified"):
                raise ValueError(f"目标Chat尚未验证完全访问权限：{args.to_chat}")
            if not target.get("model_verified"):
                raise ValueError(f"目标Chat尚未验证实际模型和思考程度：{args.to_chat}")
            model, reasoning_effort, profile_revision = routing_contract(args.project_root, args.to_chat, target)
            if target.get("actual_model") not in (None, model) or target.get("actual_reasoning_effort") not in (None, reasoning_effort):
                raise ValueError(f"路由配置版本变化；请重新register并验证目标Chat：{args.to_chat}")
            data["lease_epoch"] = int(data.get("lease_epoch", 0)) + 1
            lease_epoch = data["lease_epoch"]
            lease_id = os.urandom(16).hex()
            active_task = {
                "lease_id": lease_id,
                "lease_epoch": lease_epoch,
                "task_ID": args.task_id or None,
                "summary": args.summary,
                "from_chat": args.from_chat,
                "assigned_at": now(),
                "remote_state_file": terminal_gate["state_file"] if terminal_gate else None,
                "terminal_gate": terminal_gate,
                "require_approval": list(args.require_approval),
                "input_revision": args.input_revision,
                "artifact_digest": args.artifact_digest,
                "batch_limit": args.batch_limit,
                "routing_profile_revision": profile_revision,
            }
            if args.to_chat == "视频生成 | 生成提交":
                intent = record_submit_intent(
                    args.project_root, stage=args.to_chat, task_id=args.task_id or None,
                    lease_id=lease_id, input_revision=args.input_revision,
                    artifact_digest=args.artifact_digest, batch_limit=args.batch_limit,
                    details={"approval_gates": list(args.require_approval)},
                )
                active_task["submit_intent_id"] = intent["intent_id"]
            target["status"] = 1
            target["active_task"] = active_task
            data.setdefault("pending_retries", {}).pop(retry_automation_id, None)
            one_way_terminal = args.to_chat == TERMINAL_CHAT
            must_wait = bool(
                args.from_chat == owner_name
                and target.get("feedback_required")
                and not one_way_terminal
            )
            if must_wait:
                source["waiting_for_feedback"] = {
                    "from_chat": args.to_chat,
                    "thread_id": target["thread_id"],
                    "host_id": target.get("host_id", "local"),
                    "lease_id": lease_id,
                    "task_ID": args.task_id or None,
                    "started_at": now(),
                }
            event = {
                "time": now(), "from": args.from_chat, "to": args.to_chat,
                "task_ID": args.task_id or None, "summary": args.summary, "lease_id": lease_id,
            }
            data.setdefault("handoff_history", []).append(event)
            return {
                "ready": True,
                "thread_id": target["thread_id"],
                "host_id": target.get("host_id", "local"),
                "model": model,
                "reasoning_effort": reasoning_effort,
                "prompt_file": target["prompt_file"],
                "routing_profile_revision": profile_revision,
                "dispatch_contract": {
                    "thread_id": target["thread_id"],
                    "host_id": target.get("host_id", "local"),
                    "model": model,
                    "reasoning_effort": reasoning_effort,
                    "prompt_file": target["prompt_file"],
                    "defaults_forbidden": True,
                    "lease_id": lease_id,
                },
                "active_task": active_task,
                "terminal_gate": terminal_gate,
                "must_stop_and_wait": must_wait,
                "one_way_terminal": one_way_terminal,
                "report_to_owner": False if one_way_terminal else bool(target.get("feedback_required")),
                "post_send_action": {
                    "action": "stop_and_wait_for_feedback",
                    "thread_id": target["thread_id"],
                    "host_id": target.get("host_id", "local"),
                    "lease_id": lease_id,
                    "instruction": "消息发出后立即停止本轮继续处理，调用Codex任务等待工具；收到反馈后运行ack-feedback",
                } if must_wait else None,
                "completion_policy": (
                    "交付与复盘Chat只写交付与复盘并使用lease-id运行complete；不得向主线程或其他Chat发送消息。"
                    "主对话知道此阶段无反馈，不等待交付与复盘Chat，派发后本轮结束。"
                    if one_way_terminal else
                    "接收者完成后使用同一lease-id运行complete并按feedback_contract反馈。"
                ),
                "message_requirement": (
                    "消息中必须附带lease-id，并提醒接收者完成后使用同一lease-id运行complete；"
                    + ("交付与复盘阶段禁止任何汇报" if one_way_terminal else "主对话发送后立即停止并等待反馈")
                ),
            }
        result = mutate(path, action)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ready") else 2

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
