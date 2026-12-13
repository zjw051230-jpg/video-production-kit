#!/usr/bin/env python3
"""Crash-resumable batch planning, submission, polling, and review for video jobs."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

sys.dont_write_bytecode = True

from validate_video_project import first_value, predecessor_id, record_id, validate_manifest
from assemble_video import assemble_video, sha256_file
from delivery_qc import run_delivery_qc
from import_voice_handoff import import_voice_bundle
from video_provider import SeedanceVideoProvider, VideoProviderError
from workflow_state import (
    load_json,
    lock_path,
    mutate_json,
    os_lock,
    reconcile_intent,
    record_submit_intent,
    record_submit_outcome,
    replay_submit_journal,
    write_json,
)


DEFAULT_PROFILE = Path(__file__).resolve().parents[1] / "contracts" / "seedance-rest.fixture.json"
CHAT_STATE_NAME = "03_codexchat对应表.json"
STATE_NAME = "video-batch-state.json"
SUCCESS_STATUSES = {"completed", "succeeded", "success", "done", "downloaded"}
FAILURE_STATUSES = {"failed", "error", "cancelled", "canceled", "submit_failed", "rejected"}
NON_ATTEMPT_STATUSES = {"not_created"}


def now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def state_path(project_root: Path) -> Path:
    return project_root.resolve() / ".codex" / STATE_NAME


def chat_state_path(project_root: Path) -> Path:
    return project_root.resolve() / ".codex" / CHAT_STATE_NAME


def _empty_state(project_root: Path) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "project_root": str(project_root.resolve()),
        "created_at": now(),
        "updated_at": now(),
        "batches": {},
        "approval_gates": {},
        "canon": {},
        "shot_state": {},
        "state_epoch": 0,
    }


def _ensure_state(project_root: Path) -> Path:
    path = state_path(project_root)
    if not path.exists():
        write_json(path, _empty_state(project_root))
    return path


def _read_state(project_root: Path) -> dict[str, Any]:
    path = state_path(project_root)
    if not path.exists():
        return _empty_state(project_root)
    value = load_json(path)
    if not isinstance(value, dict):
        raise ValueError(f"Video batch state must be a JSON object: {path}")
    return value


def _mutate_state(project_root: Path, action: Any) -> Any:
    path = _ensure_state(project_root)

    def commit(data: dict[str, Any]) -> Any:
        result = action(data)
        data["updated_at"] = now()
        return result

    return mutate_json(path, commit)


def _register_delivery_chat_gate(project_root: Path, gate: dict[str, Any], summary: str) -> None:
    path = chat_state_path(project_root)
    if not path.is_file():
        write_json(path, {
            "schema_version": 1,
            "workflow": "video-production",
            "project_root": str(project_root.resolve()),
            "approval_gates": {},
            "updated_at": now(),
        })

    def action(data: dict[str, Any]) -> None:
        gates = data.setdefault("approval_gates", {})
        gates[gate["gate_id"]] = {
            **gate,
            "summary": summary,
            "task_ID": None,
            "status": "pending",
            "requested_at": now(),
            "decided_at": None,
            "reviewer": None,
            "note": None,
        }

    mutate_json(path, action)


def assemble_delivery(project_root: str | Path, edit_plan_path: str | Path) -> dict[str, Any]:
    """Render, QC, and checkpoint a delivery under the workflow-state lock."""
    root = Path(project_root).resolve(strict=True)
    rendered = assemble_video(root, edit_plan_path)
    qc = run_delivery_qc(root, edit_plan_path, rendered["media_path"])
    edit_plan_id = rendered["edit_plan_id"]
    gate_id = f"delivery_signoff:{edit_plan_id}"
    delivery = {
        "edit_plan_id": edit_plan_id,
        "batch_id": rendered["batch_id"],
        "edit_plan_path": str(Path(edit_plan_path).expanduser().resolve(strict=True)),
        "edit_plan_digest": rendered["edit_plan_digest"],
        "staging_dir": rendered["staging_dir"],
        "media_path": rendered["media_path"],
        "media_sha256": rendered["media_sha256"],
        "provenance_path": rendered["provenance_path"],
        "qc_report_path": qc["report_path"],
        "qc_passed": qc["qc_passed"],
        "approval_gate_id": gate_id if qc["qc_passed"] else None,
        "status": "pending_signoff" if qc["qc_passed"] else "qc_failed",
        "updated_at": now(),
    }
    gate = {
        "gate_id": gate_id,
        "stage": "delivery_signoff",
        "project_root": str(root),
        "edit_plan_id": edit_plan_id,
        "input_revision": rendered["edit_plan_digest"],
        "artifact_digest": rendered["media_sha256"],
    }

    def persist(data: dict[str, Any]) -> None:
        data.setdefault("project_root", str(root))
        data.setdefault("deliveries", {})[edit_plan_id] = delivery
        if qc["qc_passed"]:
            data.setdefault("approval_gates", {})[gate_id] = {
                **gate,
                "summary": f"Delivery signoff for {edit_plan_id}",
                "status": "pending",
                "requested_at": now(),
                "decided_at": None,
                "reviewer": None,
                "note": None,
            }

    _mutate_state(root, persist)
    if qc["qc_passed"]:
        _register_delivery_chat_gate(root, gate, f"Delivery signoff for {edit_plan_id}")
    return {"ok": qc["qc_passed"], "delivery": delivery, "qc": qc}


def _current_delivery_gate(project_root: Path, gate_id: str, state: dict[str, Any]) -> dict[str, Any] | None:
    path = chat_state_path(project_root)
    if path.is_file():
        chat_data = load_json(path)
        gates = chat_data.get("approval_gates", {}) if isinstance(chat_data, dict) else {}
        candidate = gates.get(gate_id) if isinstance(gates, dict) else None
        if isinstance(candidate, dict):
            return candidate
    gates = state.get("approval_gates", {})
    candidate = gates.get(gate_id) if isinstance(gates, dict) else None
    return candidate if isinstance(candidate, dict) else None


def publish_delivery(
    project_root: str | Path,
    edit_plan_id: str,
    submission_dir: str | Path,
) -> dict[str, Any]:
    """Atomically publish a QC-passed, human-approved staged delivery."""
    root = Path(project_root).resolve(strict=True)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", edit_plan_id):
        raise ValueError("edit_plan_id must contain only letters, digits, dot, underscore, and hyphen")
    state = _read_state(root)
    delivery = state.get("deliveries", {}).get(edit_plan_id)
    if not isinstance(delivery, dict):
        raise ValueError(f"No staged delivery is recorded for edit plan {edit_plan_id}")
    if delivery.get("qc_passed") is not True:
        raise ValueError(f"Publish blocked: delivery QC has not passed for {edit_plan_id}")
    media = (root / ".codex" / "staging" / edit_plan_id / "delivery.mp4").resolve(strict=True)
    stage = media.parent
    try:
        media.relative_to(root)
    except ValueError as error:
        raise ValueError("Staged media resolves outside the project root") from error
    if sha256_file(media) != delivery.get("media_sha256"):
        raise ValueError("Publish blocked: staged media digest no longer matches its QC record")
    plan_path = Path(delivery.get("edit_plan_path", ""))
    if not plan_path.is_file() or sha256_file(plan_path) != delivery.get("edit_plan_digest"):
        raise ValueError("Publish blocked: edit plan is missing or changed after QC")
    report_path = stage / "delivery-qc-report.json"
    if not report_path.is_file():
        raise ValueError("Publish blocked: delivery QC report is missing")
    report = load_json(report_path)
    if report.get("qc_passed") is not True or report.get("media_sha256") != delivery.get("media_sha256"):
        raise ValueError("Publish blocked: delivery QC report does not match the staged media")

    gate_id = f"delivery_signoff:{edit_plan_id}"
    gate = _current_delivery_gate(root, gate_id, state)
    if not isinstance(gate, dict) or gate.get("status") != "approved":
        raise ValueError(f"Publish blocked: approval gate {gate_id} is missing or not approved")
    if (
        gate.get("project_root") != str(root)
        or gate.get("input_revision") != delivery.get("edit_plan_digest")
        or gate.get("artifact_digest") != delivery.get("media_sha256")
        or gate.get("edit_plan_id") != edit_plan_id
    ):
        raise ValueError(f"Publish blocked: approval gate {gate_id} does not match the current edit plan and media")

    target = Path(submission_dir).expanduser()
    if not target.is_absolute():
        target = root / target
    target = target.absolute()
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() or target.is_symlink():
        raise ValueError(f"Refusing to overwrite existing submission directory: {target}")
    required = ["delivery.mp4", "render-provenance.json", "delivery-qc-report.json"]
    if (stage / "delivery.srt").is_file():
        required.append("delivery.srt")
    temporary = target.with_name(f".{target.name}.publish-{uuid.uuid4().hex}.tmp")
    try:
        temporary.mkdir()
        for name in required:
            source = stage / name
            if not source.is_file():
                raise ValueError(f"Staged delivery is incomplete: missing {name}")
            shutil.copy2(source, temporary / name)
        # Serialize publication against state updates and recheck before the atomic rename.
        with os_lock(lock_path(state_path(root))):
            if target.exists() or target.is_symlink():
                raise ValueError(f"Refusing to overwrite existing submission directory: {target}")
            os.rename(temporary, target)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
    return {
        "ok": True,
        "edit_plan_id": edit_plan_id,
        "submission_dir": str(target),
        "media_sha256": delivery["media_sha256"],
        "files": required,
    }


def _load_manifest(project_root: Path, manifest: str | Path | None = None) -> tuple[Path, dict[str, Any]]:
    path = Path(manifest) if manifest else project_root / "project-manifest.json"
    if not path.is_absolute():
        path = project_root / path
    path = path.resolve(strict=True)
    value = load_json(path)
    if not isinstance(value, dict):
        raise ValueError("Project manifest must contain a JSON object")
    return path, value


def _asset_index(manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for asset in manifest.get("assets", []):
        if isinstance(asset, dict):
            asset_id = record_id(asset, "asset_id", "id")
            if asset_id:
                result[asset_id] = asset
    return result


def _extract_ids(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, dict):
        candidate = record_id(value, "asset_id", "keyframe_asset_id", "id")
        if candidate:
            return [candidate]
        result: list[str] = []
        for item in value.values():
            result.extend(_extract_ids(item))
        return result
    if isinstance(value, list):
        result: list[str] = []
        for item in value:
            result.extend(_extract_ids(item))
        return result
    return []


def _shot_asset_ids(shot: dict[str, Any], assets: dict[str, dict[str, Any]]) -> list[str]:
    keys = (
        "reference_images", "reference_image_asset_ids", "reference_asset_ids", "image_asset_ids",
        "asset_ids", "reference_assets", "references", "background_master_asset_id", "background_master_id", "background_master",
        "character_turnaround_asset_id", "character_turnaround_id", "character_turnaround",
        "identity_authority_asset_id", "keyframes", "temporal_anchor_keyframes", "temporal_anchors",
        "reference_videos", "reference_video_asset_ids", "video_asset_ids", "reference_audio",
        "reference_audio_asset_ids", "voice_track_asset_id", "voice_track",
    )
    result: list[str] = []
    for key in keys:
        for asset_id in _extract_ids(shot.get(key)):
            if asset_id in assets and asset_id not in result:
                result.append(asset_id)
    return result


def _revision_for(
    project_root: Path,
    manifest_path: Path,
    manifest: dict[str, Any],
    shots: list[dict[str, Any]],
) -> tuple[str, dict[str, Any]]:
    assets = _asset_index(manifest)
    selected_ids = {record_id(shot, "shot_id", "id") for shot in shots}
    selected_asset_ids: list[str] = []
    for shot in shots:
        for asset_id in _shot_asset_ids(shot, assets):
            if asset_id not in selected_asset_ids:
                selected_asset_ids.append(asset_id)
    asset_inputs = []
    for asset_id in sorted(selected_asset_ids):
        asset = assets[asset_id]
        declared = asset.get("path")
        if not isinstance(declared, str):
            raise ValueError(f"Asset {asset_id} has no project-relative path")
        path = (project_root / declared).resolve(strict=True)
        try:
            path.relative_to(project_root.resolve())
        except ValueError as error:
            raise ValueError(f"Asset {asset_id} escapes the project root") from error
        content_digest = hashlib.sha256(path.read_bytes()).hexdigest()
        asset_inputs.append({"asset_id": asset_id, "path": declared, "sha256": content_digest})
    ordered_shots = [
        shot for shot in manifest.get("shots", [])
        if isinstance(shot, dict) and record_id(shot, "shot_id", "id") in selected_ids
    ]
    bundle = {
        "manifest_sha256": hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
        "shots": ordered_shots,
        "assets": asset_inputs,
    }
    encoded = json.dumps(bundle, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest(), bundle


def _gate_binding(batch_id: str, revision: str, batch_limit: int, project_root: Path) -> dict[str, Any]:
    return {
        "gate_id": f"paid_generation:{batch_id}",
        "stage": "paid_generation",
        "project_root": str(project_root.resolve()),
        "batch_id": batch_id,
        "batch_revision": revision,
        "input_revision": revision,
        "artifact_digest": f"sha256:{revision}",
        "batch_limit": batch_limit,
    }


def _register_chat_gate(project_root: Path, gate: dict[str, Any], summary: str) -> None:
    path = chat_state_path(project_root)
    if not path.is_file():
        write_json(path, {
            "schema_version": 1,
            "workflow": "video-production",
            "project_root": str(project_root.resolve()),
            "approval_gates": {},
            "updated_at": now(),
        })

    def action(data: dict[str, Any]) -> None:
        gates = data.setdefault("approval_gates", {})
        gate_id = gate["gate_id"]
        existing = gates.get(gate_id)
        if isinstance(existing, dict):
            for key in ("project_root", "input_revision", "artifact_digest", "batch_limit", "batch_id", "batch_revision"):
                if existing.get(key) != gate.get(key):
                    raise ValueError(f"Approval gate {gate_id} is already bound to different inputs")
            return
        gates[gate_id] = {
            **gate,
            "summary": summary,
            "task_ID": None,
            "status": "pending",
            "requested_at": now(),
            "decided_at": None,
            "reviewer": None,
            "note": None,
        }

    mutate_json(path, action)


def plan_project(
    project_root: str | Path,
    *,
    batch_id: str | None = None,
    shot_ids: list[str] | None = None,
    batch_limit: int | None = None,
    manifest: str | Path | None = None,
) -> dict[str, Any]:
    root = Path(project_root).resolve()
    manifest_path, manifest_data = _load_manifest(root, manifest)
    report = validate_manifest(root, manifest_path)
    if not report["ok"]:
        raise ValueError("Video project preflight failed: " + "; ".join(report["errors"]))
    raw_shots = manifest_data.get("shots", [])
    available = {
        record_id(shot, "shot_id", "id"): shot for shot in raw_shots
        if isinstance(shot, dict) and record_id(shot, "shot_id", "id")
    }
    if shot_ids:
        missing = [shot_id for shot_id in shot_ids if shot_id not in available]
        if missing:
            raise ValueError(f"Unknown shot IDs: {', '.join(missing)}")
        chosen = []
        for shot_id in shot_ids:
            if shot_id not in [record_id(shot, "shot_id", "id") for shot in chosen]:
                chosen.append(available[shot_id])
    else:
        chosen = [shot for shot in raw_shots if isinstance(shot, dict)]
    if batch_limit is not None and batch_limit < 1:
        raise ValueError("batch_limit must be at least 1")
    if batch_limit is not None:
        chosen = chosen[:batch_limit]
    if not chosen:
        raise ValueError("No shots were selected for this batch")
    effective_limit = batch_limit if batch_limit is not None else len(chosen)
    revision, input_bundle = _revision_for(root, manifest_path, manifest_data, chosen)
    final_batch_id = batch_id or f"batch-{revision[:12]}"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", final_batch_id):
        raise ValueError("batch_id must contain only letters, digits, dot, underscore, and hyphen")
    gate = _gate_binding(final_batch_id, revision, effective_limit, root)
    batch = {
        "batch_id": final_batch_id,
        "batch_revision": revision,
        "batch_limit": effective_limit,
        "shot_ids": [record_id(shot, "shot_id", "id") for shot in chosen],
        "manifest_path": str(manifest_path),
        "manifest_sha256": input_bundle["manifest_sha256"],
        "input_bundle": input_bundle,
        "approval_gate_id": gate["gate_id"],
        "approval_gate": {**gate, "status": "pending"},
        "status": "planned",
        "created_at": now(),
        "shots": {
            record_id(shot, "shot_id", "id"): {
                "shot_id": record_id(shot, "shot_id", "id"),
                "status": "planned",
                "attempts": [],
                "downstream_review_required": False,
            }
            for shot in chosen
        },
    }
    _ensure_state(root)

    def persist(data: dict[str, Any]) -> None:
        data.setdefault("project_root", str(root))
        batches = data.setdefault("batches", {})
        existing = batches.get(final_batch_id)
        if isinstance(existing, dict) and existing.get("batch_revision") != revision:
            raise ValueError(f"batch_id {final_batch_id} already refers to a different revision")
        if not isinstance(existing, dict):
            batches[final_batch_id] = batch
        gates = data.setdefault("approval_gates", {})
        existing_gate = gates.get(gate["gate_id"])
        if isinstance(existing_gate, dict):
            for key in ("project_root", "batch_id", "batch_revision", "batch_limit"):
                if existing_gate.get(key) != gate.get(key):
                    raise ValueError(f"Approval gate {gate['gate_id']} is already bound to different inputs")
        else:
            gates[gate["gate_id"]] = {**gate, "status": "pending", "summary": f"Paid generation for {final_batch_id}", "requested_at": now()}

    _mutate_state(root, persist)
    _register_chat_gate(root, gate, f"Paid generation for {final_batch_id}")
    updated_state = _read_state(root)
    registered_gate = _current_approval(root, _batch_or_error(updated_state, final_batch_id), updated_state)
    return {
        "ok": True,
        "batch_id": final_batch_id,
        "batch_revision": revision,
        "batch_limit": effective_limit,
        "shot_ids": batch["shot_ids"],
        "approval_gate_id": gate["gate_id"],
        "approval_status": registered_gate.get("status", "pending") if registered_gate else "pending",
        "preflight": report["summary"],
    }


def _batch_or_error(state: dict[str, Any], batch_id: str) -> dict[str, Any]:
    batch = state.get("batches", {}).get(batch_id)
    if not isinstance(batch, dict):
        raise ValueError(f"Unknown video batch: {batch_id}")
    return batch


def _current_approval(project_root: Path, batch: dict[str, Any], state: dict[str, Any]) -> dict[str, Any] | None:
    gate_id = batch.get("approval_gate_id")
    chat_path = chat_state_path(project_root)
    chat_gate = None
    if chat_path.is_file():
        chat_data = load_json(chat_path)
        gates = chat_data.get("approval_gates", {}) if isinstance(chat_data, dict) else {}
        candidate = gates.get(gate_id) if isinstance(gates, dict) else None
        if isinstance(candidate, dict):
            chat_gate = candidate
    local_gates = state.get("approval_gates", {})
    local_gate = local_gates.get(gate_id) if isinstance(local_gates, dict) else None
    return chat_gate if chat_gate is not None else (local_gate if isinstance(local_gate, dict) else None)


def _verify_approval(project_root: Path, state: dict[str, Any], batch: dict[str, Any]) -> dict[str, Any]:
    gate = _current_approval(project_root, batch, state)
    if not isinstance(gate, dict) or gate.get("status") != "approved":
        raise ValueError(f"Submit blocked: approval gate {batch.get('approval_gate_id')} is missing or not approved")
    expected = {
        "project_root": str(project_root.resolve()),
        "batch_id": batch["batch_id"],
        "batch_revision": batch["batch_revision"],
        "batch_limit": batch["batch_limit"],
    }
    actual_revision = gate.get("batch_revision", gate.get("input_revision"))
    mismatch = []
    for key, value in expected.items():
        actual = actual_revision if key == "batch_revision" else gate.get(key)
        if actual != value:
            mismatch.append(key)
    expected_digest = f"sha256:{batch['batch_revision']}"
    if gate.get("artifact_digest") not in {None, expected_digest}:
        mismatch.append("artifact_digest")
    if mismatch:
        raise ValueError(f"Submit blocked: approval gate does not match batch fields {sorted(set(mismatch))}")
    return gate


def _route_alias(provider: Any) -> str:
    value = getattr(provider, "route_alias", None)
    if value:
        return str(value)
    config = getattr(provider, "config", {})
    if isinstance(config, Mapping) and config.get("route_alias"):
        return str(config["route_alias"])
    profile = getattr(provider, "profile", {})
    if isinstance(profile, Mapping) and profile.get("profile_name"):
        return str(profile["profile_name"])
    return "default"


def _profile(provider: Any) -> dict[str, Any]:
    value = getattr(provider, "profile", {})
    return dict(value) if isinstance(value, Mapping) else {}


def _media_type(asset: dict[str, Any]) -> str:
    return str(first_value(asset, "media_type", "type") or "").lower()


def _image_backed(shot: dict[str, Any], assets: dict[str, dict[str, Any]]) -> bool:
    return any(_media_type(assets.get(asset_id, {})) == "image" for asset_id in _shot_asset_ids(shot, assets))


def _verify_live_image_profile(provider: Any, chosen: list[dict[str, Any]], assets: dict[str, dict[str, Any]]) -> None:
    profile = _profile(provider)
    if profile.get("mode") == "live" and profile.get("verified_for_live_image_jobs") is not True:
        if any(_image_backed(shot, assets) for shot in chosen):
            raise ValueError(
                "Live image-backed video submission is blocked: profile is not verified for live image jobs"
            )


def _asset_upload(provider: Any, path: Path, media_type: str) -> Any:
    method = getattr(provider, "upload_asset", None)
    if callable(method):
        return method(path, media_type)
    method = getattr(provider, f"upload_{media_type}", None)
    if callable(method):
        return method(path)
    raise ValueError(f"Provider does not support {media_type} asset uploads")


def _uploaded_name(result: Any, fallback: str) -> str:
    if isinstance(result, str) and result:
        return result
    if isinstance(result, Mapping):
        for key in ("filename", "id", "file_id", "name"):
            value = result.get(key)
            if isinstance(value, str) and value:
                return value
    return fallback


def _group_master_id(manifest: dict[str, Any], shot: dict[str, Any]) -> str | None:
    direct = record_id(shot, "background_master_asset_id", "background_master_id")
    if direct:
        return direct
    group_ids = []
    for key in ("background_group", "background_group_id", "background_continuity_group", "continuity_group"):
        group_ids.extend(_extract_ids(shot.get(key)))
    raw_groups = first_value(manifest, "background_groups", "background_continuity_groups", "continuity_groups") or []
    groups: dict[str, dict[str, Any]] = {}
    if isinstance(raw_groups, dict):
        groups = {str(key): value for key, value in raw_groups.items() if isinstance(value, dict)}
    elif isinstance(raw_groups, list):
        groups = {
            str(record_id(item, "group_id", "id", "background_group_id")): item
            for item in raw_groups if isinstance(item, dict) and record_id(item, "group_id", "id", "background_group_id")
        }
    for group_id in group_ids:
        group = groups.get(group_id, {})
        master = first_value(group, "background_master_asset_id", "background_master_id", "background_master", "master_asset_id")
        found = _extract_ids(master)
        if found:
            return found[0]
    return None


def _build_payload(
    shot: dict[str, Any],
    manifest: dict[str, Any],
    assets: dict[str, dict[str, Any]],
    uploaded: dict[str, str],
    provider: Any,
) -> dict[str, Any]:
    def translated(value: Any) -> Any:
        if isinstance(value, str) and value in uploaded:
            return uploaded[value]
        if isinstance(value, dict):
            copied = dict(value)
            for key in ("asset_id", "keyframe_asset_id", "id"):
                if isinstance(copied.get(key), str) and copied[key] in uploaded:
                    copied[key] = uploaded[copied[key]]
                    break
            return copied
        if isinstance(value, list):
            return [translated(item) for item in value]
        return value

    reference_values: list[Any] = []
    reference_keys = (
        "reference_images", "reference_image_asset_ids", "reference_asset_ids", "image_asset_ids",
        "asset_ids", "reference_assets", "references",
    )
    for key in reference_keys:
        for asset_id in _extract_ids(shot.get(key)):
            asset = assets.get(asset_id, {})
            role = first_value(asset, "reference_role", "role")
            if (
                asset_id in uploaded and _media_type(asset) == "image"
                and role not in {"background_master", "character_turnaround", "keyframe"}
                and uploaded[asset_id] not in reference_values
            ):
                reference_values.append(uploaded[asset_id])
    background_id = _group_master_id(manifest, shot)
    if not background_id:
        background_id = record_id(shot, "background_master_asset_id", "background_master_id", "background_master")
    if not background_id:
        direct_background_ids = _extract_ids(shot.get("background_master"))
        background_id = direct_background_ids[0] if direct_background_ids else None
    character_id = record_id(
        shot, "character_turnaround_asset_id", "character_turnaround_id", "identity_authority_asset_id",
        "character_turnaround", "identity_authority",
    )
    if not character_id:
        character_ids = _extract_ids(first_value(shot, "character_turnaround", "identity_authority"))
        character_id = character_ids[0] if character_ids else None
    raw_keyframes = first_value(shot, "temporal_anchor_keyframes", "keyframes", "temporal_anchors")
    payload = {
        "reference_images": reference_values,
        "background_master": uploaded.get(background_id, background_id) if background_id else None,
        "character_turnaround": uploaded.get(character_id, character_id) if character_id else None,
        "keyframes": translated(raw_keyframes) if raw_keyframes is not None else [],
        "prompt": first_value(shot, "prompt", "video_prompt", "generation_prompt") or "",
        "seconds": first_value(shot, "seconds", "duration_seconds", "duration"),
        "aspect_ratio": first_value(shot, "aspect_ratio", "ratio"),
        "model": shot.get("model"),
    }
    for key, media_type in (("reference_videos", "video"), ("reference_audio", "audio")):
        ids = []
        for field in (
            key, f"{media_type}_asset_ids", f"reference_{media_type}_asset_ids",
            "reference_asset_ids", "asset_ids", "reference_assets", "references",
        ):
            ids.extend(_extract_ids(shot.get(field)))
        names = [uploaded[item] for item in ids if item in uploaded and _media_type(assets.get(item, {})) == media_type]
        if names:
            payload[key] = names
    config = getattr(provider, "config", {})
    if isinstance(config, Mapping):
        for key in ("model", "aspect_ratio", "seconds"):
            if payload.get(key) is None and config.get(key) is not None:
                payload[key] = config[key]
    return {key: value for key, value in payload.items() if value is not None}


def _load_batch_inputs(project_root: Path, batch: dict[str, Any]) -> tuple[dict[str, Any], dict[str, dict[str, Any]], list[dict[str, Any]], str]:
    manifest_path, manifest = _load_manifest(project_root, batch["manifest_path"])
    shots_by_id = {
        record_id(item, "shot_id", "id"): item for item in manifest.get("shots", [])
        if isinstance(item, dict) and record_id(item, "shot_id", "id")
    }
    missing = [shot_id for shot_id in batch["shot_ids"] if shot_id not in shots_by_id]
    if missing:
        raise ValueError(f"Planned shots disappeared from the manifest: {', '.join(missing)}")
    chosen = [shots_by_id[shot_id] for shot_id in batch["shot_ids"]]
    report = validate_manifest(project_root, manifest_path)
    if not report["ok"]:
        raise ValueError("Video project preflight failed: " + "; ".join(report["errors"]))
    revision, _ = _revision_for(project_root, manifest_path, manifest, chosen)
    if revision != batch.get("batch_revision"):
        raise ValueError("Batch inputs changed after planning; create a new plan and approval")
    return manifest, _asset_index(manifest), chosen, revision


def _find_attempt(state: dict[str, Any], batch_id: str, attempt_id: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    batch = _batch_or_error(state, batch_id)
    for shot_state in batch.get("shots", {}).values():
        for attempt in shot_state.get("attempts", []):
            if attempt.get("attempt_id") == attempt_id:
                return batch, shot_state, attempt
    raise ValueError(f"Unknown attempt_id {attempt_id} in batch {batch_id}")


def _latest_attempt(shot_state: dict[str, Any]) -> dict[str, Any] | None:
    for attempt in reversed(shot_state.get("attempts", [])):
        if attempt.get("status") not in NON_ATTEMPT_STATUSES:
            return attempt
    return None


def _normalized_status(value: Any) -> str:
    return str(value or "running").strip().lower().replace(" ", "_")


def terminal_summary(batch: dict[str, Any]) -> dict[str, Any]:
    shot_records = list(batch.get("shots", {}).values())
    statuses = [(_latest_attempt(shot) or {}).get("status", "planned") for shot in shot_records]
    success = sum(_normalized_status(status) in SUCCESS_STATUSES for status in statuses)
    failed = sum(_normalized_status(status) in FAILURE_STATUSES for status in statuses)
    total = len(shot_records)
    return {
        "total": total,
        "success": success,
        "failed": failed,
        "running": total - success - failed,
        "terminal": total > 0 and success + failed == total,
    }


def _persist_attempt(project_root: Path, batch_id: str, shot_id: str, attempt_id: str, updates: dict[str, Any]) -> None:
    def action(state: dict[str, Any]) -> None:
        batch = _batch_or_error(state, batch_id)
        shot_state = batch["shots"][shot_id]
        attempt = next((item for item in shot_state["attempts"] if item.get("attempt_id") == attempt_id), None)
        if not isinstance(attempt, dict):
            raise ValueError(f"Attempt not found while updating state: {attempt_id}")
        attempt.update(updates)
        shot_state["status"] = updates.get("status", attempt.get("status", shot_state.get("status")))
        summary = terminal_summary(batch)
        batch["terminal_summary"] = summary
        batch["status"] = "terminal" if summary["terminal"] else "running"

    _mutate_state(project_root, action)


def _provider_submit(provider: Any, payload: dict[str, Any]) -> dict[str, Any]:
    method = getattr(provider, "submit_video", None) or getattr(provider, "submit", None)
    if not callable(method):
        raise ValueError("Provider does not support video submission")
    result = method(payload)
    if not isinstance(result, Mapping):
        raise VideoProviderError("Provider submit response must be an object", response_received=True)
    return dict(result)


def submit_batch(project_root: str | Path, batch_id: str, provider: Any) -> dict[str, Any]:
    root = Path(project_root).resolve()
    state = _read_state(root)
    batch = _batch_or_error(state, batch_id)
    _verify_approval(root, state, batch)
    manifest, assets, chosen, revision = _load_batch_inputs(root, batch)
    _verify_live_image_profile(provider, chosen, assets)

    # Replaying the journal is the first recovery action. Any open paid intent
    # blocks another POST until the caller resolves it explicitly.
    replay = replay_submit_journal(root)
    intent_by_id = {item.get("intent_id"): item for item in replay["intents"]}
    for event in replay["outcomes"]:
        intent = intent_by_id.get(event.get("intent_id"))
        if not isinstance(intent, dict) or intent.get("details", {}).get("batch_id") != batch_id:
            continue
        attempt_id = str(intent.get("details", {}).get("attempt_id") or intent.get("intent_id"))
        shot_id = str(intent.get("details", {}).get("shot_id") or intent.get("task_id"))
        try:
            _batch, _shot, saved_attempt = _find_attempt(_read_state(root), batch_id, attempt_id)
        except ValueError:
            continue
        if saved_attempt.get("status") not in {"preparing", "submitting", "needs_reconciliation"}:
            continue
        details = event.get("details", {}) if isinstance(event.get("details"), dict) else {}
        if event.get("outcome") == "submitted" and details.get("remote_id") is not None:
            recovered_status = _normalized_status(details.get("status", "submitted"))
            _persist_attempt(root, batch_id, shot_id, attempt_id, {
                "remote_id": str(details["remote_id"]),
                "remote_status": recovered_status,
                "status": recovered_status,
                "route_alias": intent.get("details", {}).get("route_alias", saved_attempt.get("route_alias")),
                "recovered_from_submit_journal": True,
            })
        else:
            _persist_attempt(root, batch_id, shot_id, attempt_id, {
                "status": "submit_failed",
                "recovered_from_submit_journal": True,
            })
    unresolved = []
    for intent in replay["needs_reconciliation"]:
        details = intent.get("details", {})
        attempt_id = str(details.get("attempt_id") or intent.get("intent_id"))
        try:
            _attempt_batch, _attempt_shot, _attempt = _find_attempt(_read_state(root), batch_id, attempt_id)
            belongs_to_batch = True
        except ValueError:
            belongs_to_batch = False
            _attempt_shot = {}
        if details.get("batch_id") != batch_id and not belongs_to_batch:
            continue
        unresolved.append(intent)
        shot_id = str(details.get("shot_id") or intent.get("task_id") or _attempt_shot.get("shot_id") or "")
        try:
            _persist_attempt(root, batch_id, shot_id, attempt_id, {"status": "needs_reconciliation"})
        except (KeyError, ValueError):
            pass
    unresolved_ids = {str(item.get("details", {}).get("attempt_id") or item.get("intent_id")) for item in unresolved}
    for shot_state in _batch_or_error(_read_state(root), batch_id).get("shots", {}).values():
        for attempt in shot_state.get("attempts", []):
            if attempt.get("status") == "needs_reconciliation" and attempt.get("attempt_id") not in unresolved_ids:
                raise ValueError(
                    f"Submit blocked: attempt {attempt.get('attempt_id')} needs reconciliation but has no open journal intent"
                )
    if unresolved:
        ids = [str(item.get("details", {}).get("attempt_id") or item.get("intent_id")) for item in unresolved]
        raise ValueError("Submit blocked: unresolved paid submit intent(s) need reconciliation: " + ", ".join(ids))

    active_route = _route_alias(provider)
    cache: dict[str, str] = {}
    submitted: list[dict[str, Any]] = []
    for shot in chosen:
        shot_id = record_id(shot, "shot_id", "id")
        current_state = _read_state(root)
        current_batch = _batch_or_error(current_state, batch_id)
        current_shot_state = current_batch["shots"][shot_id]
        previous = _latest_attempt(current_shot_state)
        if previous and previous.get("status") not in FAILURE_STATUSES and previous.get("status") not in NON_ATTEMPT_STATUSES:
            # Successful and in-flight attempts are immutable; do not duplicate them.
            submitted.append({"shot_id": shot_id, "attempt_id": previous["attempt_id"], "status": previous["status"], "skipped": True})
            continue
        attempt_number = len(current_shot_state.get("attempts", [])) + 1
        attempt_id = uuid.uuid4().hex
        attempt = {
            "attempt_id": attempt_id,
            "attempt_number": attempt_number,
            "status": "preparing",
            "route_alias": active_route,
            "created_at": now(),
            "remote_id": None,
        }

        def add_attempt(data: dict[str, Any]) -> None:
            target = _batch_or_error(data, batch_id)["shots"][shot_id]
            target.setdefault("attempts", []).append(attempt)
            target["status"] = "preparing"

        _mutate_state(root, add_attempt)
        try:
            for asset_id in _shot_asset_ids(shot, assets):
                if asset_id in cache:
                    continue
                asset = assets[asset_id]
                media_type = _media_type(asset)
                if media_type not in {"image", "video", "audio"}:
                    continue
                path = (root / asset["path"]).resolve(strict=True)
                result = _asset_upload(provider, path, media_type)
                cache[asset_id] = _uploaded_name(result, path.name)
            payload = _build_payload(shot, manifest, assets, cache, provider)
            request_digest = hashlib.sha256(
                json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            _persist_attempt(root, batch_id, shot_id, attempt_id, {
                "status": "submitting", "request_digest": request_digest,
                "uploaded_assets": {asset_id: cache[asset_id] for asset_id in _shot_asset_ids(shot, assets) if asset_id in cache},
            })
        except Exception as error:
            _persist_attempt(root, batch_id, shot_id, attempt_id, {
                "status": "submit_failed", "error": str(error), "finished_at": now(),
            })
            submitted.append({"shot_id": shot_id, "attempt_id": attempt_id, "status": "submit_failed", "error": str(error)})
            continue

        intent = record_submit_intent(
            root,
            stage="video_generation",
            task_id=shot_id,
            input_revision=revision,
            artifact_digest=request_digest,
            batch_limit=int(batch["batch_limit"]),
            intent_id=attempt_id,
            details={
                "batch_id": batch_id,
                "attempt_id": attempt_id,
                "shot_id": shot_id,
                "request_digest": request_digest,
                "route_alias": active_route,
            },
        )
        try:
            response = _provider_submit(provider, payload)
        except VideoProviderError as error:
            definite_client_rejection = (
                error.response_received
                and error.status_code is not None
                and 400 <= error.status_code < 500
                and error.status_code not in {408, 425, 429}
            )
            if definite_client_rejection:
                record_submit_outcome(
                    root, intent["intent_id"], "submit_failed",
                    details={"http_status": error.status_code, "error": str(error)},
                )
                _persist_attempt(root, batch_id, shot_id, attempt_id, {
                    "status": "submit_failed", "error": str(error), "finished_at": now(),
                })
                submitted.append({"shot_id": shot_id, "attempt_id": attempt_id, "status": "submit_failed", "error": str(error)})
                continue
            _persist_attempt(root, batch_id, shot_id, attempt_id, {
                "status": "needs_reconciliation", "error": str(error),
            })
            submitted.append({"shot_id": shot_id, "attempt_id": attempt_id, "status": "needs_reconciliation"})
            break
        except Exception as error:
            # A lost response is ambiguous: preserve the open intent and stop.
            _persist_attempt(root, batch_id, shot_id, attempt_id, {
                "status": "needs_reconciliation", "error": str(error),
            })
            submitted.append({"shot_id": shot_id, "attempt_id": attempt_id, "status": "needs_reconciliation"})
            break

        remote_id = response.get("remote_id", response.get("id"))
        status = _normalized_status(response.get("status", "submitted"))
        outcome = "submitted" if remote_id is not None else "submit_failed"
        record_submit_outcome(root, intent["intent_id"], outcome, details={"remote_id": remote_id, "status": status})
        if remote_id is None:
            status = "submit_failed"
        _persist_attempt(root, batch_id, shot_id, attempt_id, {
            "remote_id": str(remote_id) if remote_id is not None else None,
            "remote_status": status,
            "status": status,
            "submitted_at": now(),
        })
        submitted.append({"shot_id": shot_id, "attempt_id": attempt_id, "remote_id": remote_id, "status": status})

    final_state = _read_state(root)
    final_batch = _batch_or_error(final_state, batch_id)
    return {"batch_id": batch_id, "submissions": submitted, "terminal_summary": terminal_summary(final_batch)}


def _poll_method(provider: Any, remote_id: str) -> dict[str, Any]:
    method = getattr(provider, "poll", None) or getattr(provider, "get_video", None)
    if not callable(method):
        raise ValueError("Provider does not support polling")
    value = method(remote_id)
    if not isinstance(value, Mapping):
        raise ValueError("Provider poll response must be an object")
    return dict(value)


def poll_batch(
    project_root: str | Path,
    batch_id: str,
    provider: Any,
    *,
    max_poll_rounds: int = 1,
    poll_interval: float = 0.0,
) -> dict[str, Any]:
    if max_poll_rounds < 1:
        raise ValueError("max_poll_rounds must be at least 1")
    root = Path(project_root).resolve()
    active_route = _route_alias(provider)
    polled: list[dict[str, Any]] = []
    for round_index in range(max_poll_rounds):
        state = _read_state(root)
        batch = _batch_or_error(state, batch_id)
        pending: list[tuple[str, dict[str, Any]]] = []
        for shot_id, shot_state in batch.get("shots", {}).items():
            attempt = _latest_attempt(shot_state)
            if not attempt or not attempt.get("remote_id"):
                continue
            if attempt.get("route_alias") != active_route:
                raise ValueError(
                    f"Route alias mismatch for attempt {attempt['attempt_id']}: saved {attempt.get('route_alias')!r}, active {active_route!r}"
                )
            if _normalized_status(attempt.get("status")) not in SUCCESS_STATUSES | FAILURE_STATUSES:
                pending.append((shot_id, attempt))
        if not pending:
            break
        for shot_id, attempt in pending:
            try:
                response = _poll_method(provider, str(attempt["remote_id"]))
                status = _normalized_status(response.get("status", response.get("state", "running")))
                updates = {"status": status, "remote_status": status, "last_polled_at": now()}
                if response.get("error"):
                    updates["remote_error"] = str(response["error"])
                _persist_attempt(root, batch_id, shot_id, attempt["attempt_id"], updates)
                polled.append({"shot_id": shot_id, "attempt_id": attempt["attempt_id"], "status": status})
            except Exception as error:
                # Poll failures are retryable and don't change a successful submit intent.
                polled.append({"shot_id": shot_id, "attempt_id": attempt["attempt_id"], "poll_error": str(error)})
        if round_index + 1 < max_poll_rounds and poll_interval > 0:
            time.sleep(poll_interval)
    final_batch = _batch_or_error(_read_state(root), batch_id)
    summary = terminal_summary(final_batch)
    _mutate_state(root, lambda data: _batch_or_error(data, batch_id).update(terminal_summary=summary))
    return {"batch_id": batch_id, "polls": polled, "terminal_summary": summary}


def _download_method(provider: Any, remote_id: str) -> bytes:
    method = getattr(provider, "download", None) or getattr(provider, "download_video", None)
    if not callable(method):
        raise ValueError("Provider does not support video downloads")
    value = method(remote_id)
    if isinstance(value, bytes):
        return value
    if isinstance(value, bytearray):
        return bytes(value)
    raise ValueError("Provider download must return raw bytes")


def _safe_filename(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._")
    if not cleaned:
        raise ValueError("Shot ID cannot be converted to a safe output filename")
    return cleaned


def pullback_batch(project_root: str | Path, batch_id: str, provider: Any) -> dict[str, Any]:
    root = Path(project_root).resolve()
    active_route = _route_alias(provider)
    state = _read_state(root)
    batch = _batch_or_error(state, batch_id)
    summary = terminal_summary(batch)
    if not (summary["total"] > 0 and summary["success"] + summary["failed"] == summary["total"]):
        raise ValueError("Pullback blocked until the whole batch is terminal")
    output_root = root / "6.生成结果" / batch_id
    pulled: list[dict[str, Any]] = []
    for shot_id, shot_state in batch.get("shots", {}).items():
        attempt = _latest_attempt(shot_state)
        if not attempt:
            continue
        if _normalized_status(attempt.get("status")) in FAILURE_STATUSES:
            _persist_attempt(root, batch_id, shot_id, attempt["attempt_id"], {"pullback_status": "not_downloaded_failed"})
            pulled.append({"shot_id": shot_id, "attempt_id": attempt["attempt_id"], "status": "not_downloaded_failed"})
            continue
        if _normalized_status(attempt.get("status")) not in SUCCESS_STATUSES:
            continue
        if attempt.get("route_alias") != active_route:
            raise ValueError(
                f"Route alias mismatch for attempt {attempt['attempt_id']}: saved {attempt.get('route_alias')!r}, active {active_route!r}"
            )
        attempt_number = int(attempt.get("attempt_number", 1))
        destination = output_root / f"{_safe_filename(shot_id)}_v{attempt_number}.mp4"
        temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.part")
        try:
            content = _download_method(provider, str(attempt["remote_id"]))
            output_root.mkdir(parents=True, exist_ok=True)
            with temporary.open("wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, destination)
            _persist_attempt(root, batch_id, shot_id, attempt["attempt_id"], {
                "status": "downloaded", "pullback_status": "downloaded",
                "download_path": destination.relative_to(root).as_posix(), "downloaded_at": now(),
            })
            pulled.append({"shot_id": shot_id, "attempt_id": attempt["attempt_id"], "status": "downloaded", "path": str(destination)})
        except Exception as error:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
            _persist_attempt(root, batch_id, shot_id, attempt["attempt_id"], {
                "pullback_status": "download_failed", "pullback_error": str(error),
            })
            pulled.append({"shot_id": shot_id, "attempt_id": attempt["attempt_id"], "status": "download_failed", "error": str(error)})
    final_batch = _batch_or_error(_read_state(root), batch_id)
    return {"batch_id": batch_id, "pullbacks": pulled, "terminal_summary": terminal_summary(final_batch)}


def review_take(
    project_root: str | Path,
    *,
    batch_id: str,
    shot_id: str,
    attempt_id: str,
    decision: str,
    reviewer: str,
    note: str | None = None,
) -> dict[str, Any]:
    if decision not in {"accept", "reject"}:
        raise ValueError("decision must be accept or reject")
    if not reviewer.strip():
        raise ValueError("reviewer must not be empty")
    root = Path(project_root).resolve()
    state = _read_state(root)
    batch, shot_state, attempt = _find_attempt(state, batch_id, attempt_id)
    if shot_state.get("shot_id") != shot_id:
        raise ValueError(f"attempt {attempt_id} belongs to shot {shot_state.get('shot_id')}, not {shot_id}")
    if _normalized_status(attempt.get("status")) not in SUCCESS_STATUSES:
        raise ValueError("Only successful takes can be reviewed")
    canon_before = state.get("canon", {}).get(shot_id)
    canonical = {
        "batch_id": batch_id,
        "attempt_id": attempt_id,
        "reviewer": reviewer,
        "accepted_at": now(),
        "download_path": attempt.get("download_path"),
    }
    manifest_path = Path(batch["manifest_path"])
    manifest = load_json(manifest_path)
    downstream = [
        record_id(item, "shot_id", "id") for item in manifest.get("shots", [])
        if isinstance(item, dict) and predecessor_id(item) == shot_id
    ]

    def action(data: dict[str, Any]) -> dict[str, Any]:
        target_batch, target_shot, target_attempt = _find_attempt(data, batch_id, attempt_id)
        target_attempt.update({
            "review_decision": decision,
            "reviewer": reviewer,
            "review_note": note,
            "reviewed_at": now(),
        })
        canon = data.setdefault("canon", {})
        previous = canon.get(shot_id)
        if decision == "accept":
            canon[shot_id] = canonical
        elif isinstance(previous, dict) and previous.get("attempt_id") == attempt_id:
            canon.pop(shot_id, None)
        changed = decision == "accept" and (
            not isinstance(previous, dict) or previous.get("attempt_id") != attempt_id
        )
        if changed:
            for downstream_id in downstream:
                if not downstream_id:
                    continue
                shot_record = data.setdefault("shot_state", {}).setdefault(downstream_id, {"shot_id": downstream_id})
                shot_record["downstream_review_required"] = True
                shot_record["downstream_review_reason"] = f"accepted predecessor {shot_id} changed to {attempt_id}"
                for other_batch in data.get("batches", {}).values():
                    if isinstance(other_batch, dict) and isinstance(other_batch.get("shots", {}).get(downstream_id), dict):
                        other_batch["shots"][downstream_id]["downstream_review_required"] = True
        elif decision == "reject" and isinstance(previous, dict) and previous.get("attempt_id") == attempt_id:
            for downstream_id in downstream:
                if downstream_id:
                    data.setdefault("shot_state", {}).setdefault(downstream_id, {"shot_id": downstream_id})[
                        "downstream_review_required"
                    ] = True
        return {
            "batch_id": batch_id,
            "shot_id": shot_id,
            "attempt_id": attempt_id,
            "decision": decision,
            "canon": canon.get(shot_id),
            "downstream_review_required": downstream if changed else [],
        }

    return _mutate_state(root, action)


def reconcile_attempt(
    project_root: str | Path,
    *,
    batch_id: str,
    attempt_id: str,
    remote_id: str | None = None,
    mark_not_created: bool = False,
) -> dict[str, Any]:
    if (remote_id is None) == (not mark_not_created):
        raise ValueError("Provide exactly one of --remote-id or --mark-not-created")
    root = Path(project_root).resolve()
    state = _read_state(root)
    batch, shot_state, attempt = _find_attempt(state, batch_id, attempt_id)
    if attempt.get("status") not in {"needs_reconciliation", "submitting", "preparing"}:
        raise ValueError(f"Attempt {attempt_id} is not awaiting reconciliation")
    replay = replay_submit_journal(root)
    if not any(item.get("intent_id") == attempt_id for item in replay["needs_reconciliation"]):
        raise ValueError(f"Attempt {attempt_id} has no unresolved submit intent")
    if mark_not_created:
        outcome = "confirmed_not_created"
        details = {"batch_id": batch_id, "shot_id": shot_state["shot_id"], "mark_not_created": True}
        status = "not_created"
    else:
        outcome = "externally_verified_submitted"
        details = {"batch_id": batch_id, "shot_id": shot_state["shot_id"], "remote_id": str(remote_id)}
        status = "running"
    reconcile_intent(root, attempt_id, outcome, details=details)
    updates = {"status": status, "reconciled_at": now(), "reconciliation": details}
    if remote_id is not None:
        updates.update(remote_id=str(remote_id), remote_status="running")
    _persist_attempt(root, batch_id, shot_state["shot_id"], attempt_id, updates)
    return {"batch_id": batch_id, "attempt_id": attempt_id, "status": status, **details}


def status_report(project_root: str | Path, batch_id: str | None = None) -> dict[str, Any]:
    state = _read_state(Path(project_root).resolve())
    if batch_id:
        batch = _batch_or_error(state, batch_id)
        return {"batch": batch, "terminal_summary": terminal_summary(batch), "state_epoch": state.get("state_epoch", 0)}
    return {"state": state, "state_epoch": state.get("state_epoch", 0)}


def _load_profile(path: str | None) -> dict[str, Any]:
    profile_path = Path(path).resolve() if path else DEFAULT_PROFILE
    value = load_json(profile_path)
    if not isinstance(value, dict):
        raise ValueError(f"Provider profile must be a JSON object: {profile_path}")
    return value


def _load_config(path: str | None) -> dict[str, Any]:
    config: dict[str, Any] = {}
    if path:
        value = load_json(Path(path).resolve())
        if not isinstance(value, dict):
            raise ValueError("Provider config must be a JSON object")
        config.update(value)
    if os.environ.get("SEEDANCE_BASE_URL"):
        config.setdefault("base_url", os.environ["SEEDANCE_BASE_URL"])
    if os.environ.get("SEEDANCE_API_KEY"):
        config.setdefault("api_key", os.environ["SEEDANCE_API_KEY"])
    return config


def _provider(args: argparse.Namespace) -> SeedanceVideoProvider:
    return SeedanceVideoProvider(_load_config(args.provider_config), _load_profile(args.profile))


def _add_project_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--project-root", type=Path, default=argparse.SUPPRESS, help="video project directory")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, help="video project directory")
    commands = parser.add_subparsers(dest="command", required=True)

    plan = commands.add_parser("plan", help="preflight and freeze a generation batch")
    _add_project_option(plan)
    plan.add_argument("--batch-id")
    plan.add_argument("--shot-id", action="append", dest="shot_ids")
    plan.add_argument("--batch-limit", type=int)
    plan.add_argument("--manifest")

    submit = commands.add_parser("submit", help="submit approved shots")
    _add_project_option(submit)
    submit.add_argument("--batch-id", required=True)
    submit.add_argument("--provider-config")
    submit.add_argument("--profile")

    poll = commands.add_parser("poll", help="poll active remote jobs")
    _add_project_option(poll)
    poll.add_argument("--batch-id", required=True)
    poll.add_argument("--max-poll-rounds", type=int, default=1)
    poll.add_argument("--poll-interval", type=float, default=0.0)
    poll.add_argument("--provider-config")
    poll.add_argument("--profile")

    pullback = commands.add_parser("pullback", help="download successful takes after batch completion")
    _add_project_option(pullback)
    pullback.add_argument("--batch-id", required=True)
    pullback.add_argument("--provider-config")
    pullback.add_argument("--profile")

    review = commands.add_parser("review", help="accept or reject a completed take")
    _add_project_option(review)
    review.add_argument("--batch-id", required=True)
    review.add_argument("--shot-id", required=True)
    review.add_argument("--attempt-id", required=True)
    review.add_argument("--decision", required=True, choices=("accept", "reject"))
    review.add_argument("--reviewer", required=True)
    review.add_argument("--note")

    reconcile = commands.add_parser("reconcile", help="resolve an ambiguous paid submit")
    _add_project_option(reconcile)
    reconcile.add_argument("--batch-id", required=True)
    reconcile.add_argument("--attempt-id", required=True)
    choice = reconcile.add_mutually_exclusive_group(required=True)
    choice.add_argument("--remote-id")
    choice.add_argument("--mark-not-created", action="store_true")

    status = commands.add_parser("status", help="print structured batch state")
    _add_project_option(status)
    status.add_argument("--batch-id")

    assemble = commands.add_parser("assemble", help="render an edit plan and run delivery QC")
    _add_project_option(assemble)
    assemble.add_argument("--edit-plan", required=True, type=Path)

    import_voice = commands.add_parser("import-voice", help="validate and import a portable Voice handoff bundle")
    _add_project_option(import_voice)
    import_voice.add_argument("--bundle-dir", required=True, type=Path)
    import_voice.add_argument("--manifest", type=Path)
    import_voice.add_argument("--allow-missing", action="store_true", help="explicitly allow a partial voice bundle")

    publish = commands.add_parser("publish", help="publish a QC-passed, approved staged delivery")
    _add_project_option(publish)
    publish.add_argument("--edit-plan-id", required=True)
    publish.add_argument("--submission-dir", required=True, type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.project_root:
        parser.error("--project-root is required")
    try:
        if args.command == "plan":
            result = plan_project(
                args.project_root,
                batch_id=args.batch_id,
                shot_ids=args.shot_ids,
                batch_limit=args.batch_limit,
                manifest=args.manifest,
            )
        elif args.command == "submit":
            result = submit_batch(args.project_root, args.batch_id, _provider(args))
        elif args.command == "poll":
            result = poll_batch(
                args.project_root, args.batch_id, _provider(args),
                max_poll_rounds=args.max_poll_rounds, poll_interval=args.poll_interval,
            )
        elif args.command == "pullback":
            result = pullback_batch(args.project_root, args.batch_id, _provider(args))
        elif args.command == "review":
            result = review_take(
                args.project_root,
                batch_id=args.batch_id,
                shot_id=args.shot_id,
                attempt_id=args.attempt_id,
                decision=args.decision,
                reviewer=args.reviewer,
                note=args.note,
            )
        elif args.command == "reconcile":
            result = reconcile_attempt(
                args.project_root,
                batch_id=args.batch_id,
                attempt_id=args.attempt_id,
                remote_id=args.remote_id,
                mark_not_created=args.mark_not_created,
            )
        elif args.command == "assemble":
            result = assemble_delivery(args.project_root, args.edit_plan)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["ok"] else 1
        elif args.command == "import-voice":
            result = import_voice_bundle(
                args.project_root,
                args.bundle_dir,
                manifest_path=args.manifest,
                allow_missing=args.allow_missing,
            )
        elif args.command == "publish":
            result = publish_delivery(args.project_root, args.edit_plan_id, args.submission_dir)
        else:
            result = status_report(args.project_root, args.batch_id)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as error:
        print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "main", "plan_project", "submit_batch", "poll_batch", "pullback_batch",
    "review_take", "reconcile_attempt", "status_report", "terminal_summary", "state_path",
    "assemble_delivery", "publish_delivery", "import_voice_bundle",
]
