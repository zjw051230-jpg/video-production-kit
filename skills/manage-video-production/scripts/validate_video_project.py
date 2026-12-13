#!/usr/bin/env python3
"""Validate a video project manifest and the assets it references."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
from pathlib import Path, PurePosixPath
from typing import Any


MEDIA_TYPES = {"image", "video", "audio", "text"}
REFERENCE_ROLES = {
    "background_master",
    "character_turnaround",
    "keyframe",
    "action_ref",
    "voice_track",
}
ACCEPTED_STATUSES = {"accepted", "accepted_with_deviation", "approved"}
APPROVED_STATUSES = {"approved", "accepted", "selected", "locked"}
TRANSITION_MODES = {"continuous", "editorial_cut", "reanchor"}


def first_value(obj: dict, *keys: str) -> Any:
    for key in keys:
        if key in obj:
            return obj[key]
    return None


def record_id(obj: object, *keys: str) -> str | None:
    if not isinstance(obj, dict):
        return None
    value = first_value(obj, *keys)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def approved(record: dict | None) -> bool:
    if not record:
        return False
    if record.get("approved") is True or record.get("accepted") is True or record.get("selected") is True:
        return True
    for key in ("status", "approval", "approval_status"):
        value = record.get(key)
        if isinstance(value, str) and value.strip().lower() in APPROVED_STATUSES:
            return True
    return False


def values(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def as_reference_id(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, dict):
        return record_id(value, "asset_id", "id", "group_id", "shot_id")
    return None


def safe_asset_file(project_root: Path, asset: dict, errors: list[str]) -> Path | None:
    asset_name = record_id(asset, "asset_id", "id") or "<unnamed>"
    declared_path = asset.get("path")
    if not isinstance(declared_path, str) or not declared_path.strip():
        errors.append(f"asset {asset_name}: path must be a project-relative file path")
        return None
    normalized = declared_path.replace("\\", "/")
    posix_path = PurePosixPath(normalized)
    if Path(declared_path).is_absolute() or posix_path.is_absolute() or ".." in posix_path.parts:
        errors.append(f"asset {asset_name}: path escapes project root: {declared_path}")
        return None
    try:
        resolved = (project_root / declared_path).resolve(strict=True)
        resolved.relative_to(project_root)
    except FileNotFoundError:
        errors.append(f"asset {asset_name}: file does not exist: {declared_path}")
        return None
    except (OSError, RuntimeError, ValueError):
        errors.append(f"asset {asset_name}: resolved path escapes project root: {declared_path}")
        return None
    if not resolved.is_file():
        errors.append(f"asset {asset_name}: path is not a file: {declared_path}")
        return None
    return resolved


def validate_assets(project_root: Path, manifest: dict, errors: list[str]) -> tuple[dict[str, dict], int]:
    raw_assets = manifest.get("assets")
    if not isinstance(raw_assets, list):
        errors.append("manifest: assets must be an array")
        return {}, 0

    assets: dict[str, dict] = {}
    files_hashed = 0
    for index, asset in enumerate(raw_assets):
        if not isinstance(asset, dict):
            errors.append(f"asset at index {index}: entry must be an object")
            continue
        asset_id = record_id(asset, "asset_id", "id")
        if not asset_id:
            errors.append(f"asset at index {index}: asset_id must be a non-empty string")
        elif asset_id in assets:
            errors.append(f"asset {asset_id}: duplicate asset ID")
        else:
            assets[asset_id] = asset

        media_type = first_value(asset, "media_type", "type")
        if not isinstance(media_type, str) or media_type.lower() not in MEDIA_TYPES:
            errors.append(f"asset {asset_id or index}: media_type must be one of {sorted(MEDIA_TYPES)}")
        role = first_value(asset, "reference_role", "role")
        if not isinstance(role, str) or role not in REFERENCE_ROLES:
            errors.append(f"asset {asset_id or index}: reference role must be one of {sorted(REFERENCE_ROLES)}")

        expected = asset.get("sha256")
        if not isinstance(expected, str) or re.fullmatch(r"[0-9a-fA-F]{64}", expected) is None:
            errors.append(f"asset {asset_id or index}: sha256 must be a 64-character hexadecimal digest")

        resolved = safe_asset_file(project_root, asset, errors)
        if resolved is not None and isinstance(expected, str) and re.fullmatch(r"[0-9a-fA-F]{64}", expected):
            try:
                actual = hashlib.sha256(resolved.read_bytes()).hexdigest()
                files_hashed += 1
                if actual.lower() != expected.lower():
                    errors.append(f"asset {asset_id or index}: SHA-256 digest does not match file contents")
            except OSError as exc:
                errors.append(f"asset {asset_id or index}: cannot read file for hashing: {exc}")
    return assets, files_hashed


def group_records(manifest: dict) -> dict[str, dict]:
    raw_groups = first_value(manifest, "background_groups", "background_continuity_groups", "continuity_groups") or []
    groups: dict[str, dict] = {}
    if isinstance(raw_groups, dict):
        for group_id, data in raw_groups.items():
            if isinstance(data, dict):
                groups[str(group_id)] = {**data, "group_id": data.get("group_id", group_id)}
    elif isinstance(raw_groups, list):
        for group in raw_groups:
            group_id = record_id(group, "group_id", "id", "background_group_id")
            if group_id and isinstance(group, dict) and group_id not in groups:
                groups[group_id] = group
    return groups


def asset_group_ids(asset: dict) -> set[str]:
    result: set[str] = set()
    for key in ("background_group", "background_group_id", "continuity_group", "group_id"):
        for value in values(asset.get(key)):
            group_id = as_reference_id(value)
            if group_id:
                result.add(group_id)
    return result


def shot_group_ids(shot: dict) -> list[str]:
    result: list[str] = []
    for key in (
        "background_group", "background_group_id", "background_group_ids",
        "background_continuity_group", "background_continuity_group_id",
        "continuity_group", "continuity_group_id",
    ):
        for value in values(shot.get(key)):
            group_id = as_reference_id(value)
            if group_id and group_id not in result:
                result.append(group_id)
    return result


def background_master_id(group: dict) -> str | None:
    value = first_value(group, "background_master_asset_id", "background_master_id", "background_master", "master_asset_id")
    return as_reference_id(value)


def validate_background_groups(
    manifest: dict,
    assets: dict[str, dict],
    shots: list[dict],
    errors: list[str],
) -> int:
    groups = group_records(manifest)
    referenced: set[str] = set()
    for shot in shots:
        shot_id = record_id(shot, "shot_id", "id") or "<unnamed>"
        group_ids = shot_group_ids(shot)
        referenced.update(group_ids)
        for group_id in group_ids:
            group = groups.get(group_id, {})
            master_id = background_master_id(group)
            masters = [
                asset_id for asset_id, asset in assets.items()
                if "background_master" == first_value(asset, "reference_role", "role")
                and group_id in asset_group_ids(asset)
            ]
            if master_id:
                candidates = [master_id]
            else:
                candidates = masters
            if not candidates:
                errors.append(f"shot {shot_id}: background group {group_id} has no background_master")
                continue
            if len(set(candidates)) != 1:
                errors.append(f"shot {shot_id}: background group {group_id} must resolve to exactly one background_master")
                continue
            master_id = candidates[0]
            master = assets.get(master_id)
            if not master:
                errors.append(f"shot {shot_id}: background group {group_id} references missing master asset {master_id}")
                continue
            if first_value(master, "reference_role", "role") != "background_master":
                errors.append(f"shot {shot_id}: asset {master_id} is not a background_master")
            if not (approved(group) or approved(master)):
                errors.append(f"shot {shot_id}: background group {group_id} background_master {master_id} is not approved")

        direct_master_id = record_id(shot, "background_master_asset_id", "background_master_id")
        if direct_master_id:
            master = assets.get(direct_master_id)
            if not master:
                errors.append(f"shot {shot_id}: references missing background_master asset {direct_master_id}")
            elif first_value(master, "reference_role", "role") != "background_master" or not approved(master):
                errors.append(f"shot {shot_id}: background_master {direct_master_id} must have role background_master and approval")
    return len(referenced)


def is_character_shot(shot: dict) -> bool:
    if shot.get("character_shot") is True or shot.get("has_character") is True:
        return True
    for key in ("character", "characters", "character_id", "character_ids", "character_name", "character_identity"):
        value = shot.get(key)
        if value is True or (isinstance(value, str) and value.strip()) or (isinstance(value, list) and value):
            return True
    return False


def validate_character_authorities(shots: list[dict], assets: dict[str, dict], errors: list[str]) -> None:
    for shot in shots:
        if not is_character_shot(shot):
            continue
        shot_id = record_id(shot, "shot_id", "id") or "<unnamed>"
        authority_id = record_id(
            shot,
            "character_turnaround_asset_id", "character_turnaround_id",
            "identity_authority_asset_id", "identity_authority", "identity_asset_id",
            "character_reference_asset_id", "character_reference_id",
        )
        if not authority_id:
            authority = shot.get("character_turnaround")
            authority_id = as_reference_id(authority)
        if not authority_id:
            errors.append(f"shot {shot_id}: character shot must reference an explicit character_turnaround identity authority")
            continue
        authority = assets.get(authority_id)
        if not authority:
            errors.append(f"shot {shot_id}: character identity authority asset {authority_id} is missing")
        elif first_value(authority, "reference_role", "role") != "character_turnaround":
            errors.append(f"shot {shot_id}: identity authority {authority_id} must have role character_turnaround")


def predecessor_id(shot: dict) -> str | None:
    return record_id(
        shot, "predecessor_shot_id", "predecessor_id", "predecessor",
        "parent_shot_id", "parent_shot", "previous_shot_id",
    )


def is_accepted(shot: dict) -> bool:
    status = shot.get("status")
    return shot.get("accepted") is True or shot.get("approved") is True or (
        isinstance(status, str) and status.strip().lower() in ACCEPTED_STATUSES
    )


def keyframe_list(shot: dict) -> list[Any]:
    value = first_value(shot, "temporal_anchor_keyframes", "keyframes", "temporal_anchors")
    if isinstance(value, dict):
        return [{"anchor_id": name, **item} if isinstance(item, dict) else {"anchor_id": name, "value": item}
                for name, item in value.items()]
    return value if isinstance(value, list) else []


def validate_keyframe_references(shot_id: str, keyframes: list[Any], assets: dict[str, dict], errors: list[str]) -> None:
    for index, keyframe in enumerate(keyframes):
        explicit_asset_ref = isinstance(keyframe, dict) and bool(first_value(keyframe, "asset_id", "keyframe_asset_id"))
        ref_id = record_id(keyframe, "asset_id", "keyframe_asset_id") if isinstance(keyframe, dict) else as_reference_id(keyframe)
        if explicit_asset_ref and ref_id not in assets:
            errors.append(f"shot {shot_id}: keyframe {index + 1} references missing asset {ref_id}")
            continue
        if not ref_id or ref_id not in assets:
            continue  # A planned temporal anchor may be a timestamp or prompt descriptor.
        if first_value(assets[ref_id], "reference_role", "role") != "keyframe":
            errors.append(f"shot {shot_id}: keyframe {index + 1} asset {ref_id} must have role keyframe")


def valid_temporal_anchor(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return math.isfinite(value) and value >= 0
    if isinstance(value, dict) and value:
        return any(
            (isinstance(detail, str) and bool(detail.strip()))
            or (isinstance(detail, (int, float)) and not isinstance(detail, bool) and math.isfinite(detail) and detail >= 0)
            for detail in value.values()
        )
    return False


def validate_shots(manifest: dict, assets: dict[str, dict], errors: list[str]) -> tuple[list[dict], int]:
    raw_shots = manifest.get("shots")
    if not isinstance(raw_shots, list):
        errors.append("manifest: shots must be an array")
        return [], 0
    shots: list[dict] = []
    by_id: dict[str, dict] = {}
    for index, shot in enumerate(raw_shots):
        if not isinstance(shot, dict):
            errors.append(f"shot at index {index}: entry must be an object")
            continue
        shots.append(shot)
        shot_id = record_id(shot, "shot_id", "id")
        if not shot_id:
            errors.append(f"shot at index {index}: shot_id must be a non-empty string")
        elif shot_id in by_id:
            errors.append(f"shot {shot_id}: duplicate shot ID")
        else:
            by_id[shot_id] = shot

        mode = shot.get("transition_mode")
        if not isinstance(mode, str) or mode not in TRANSITION_MODES:
            errors.append(f"shot {shot_id or index}: transition_mode must be one of {sorted(TRANSITION_MODES)}")
        pred = predecessor_id(shot)
        if mode == "continuous":
            if not pred:
                errors.append(f"shot {shot_id or index}: continuous continuation must reference an accepted predecessor")
            keyframes = keyframe_list(shot)
            valid_frames = [frame for frame in keyframes if valid_temporal_anchor(frame)]
            if len(valid_frames) < 5:
                errors.append(f"shot {shot_id or index}: continuous shot requires at least 5 temporal anchor keyframes")
            for frame_index, frame in enumerate(keyframes):
                if not valid_temporal_anchor(frame):
                    errors.append(f"shot {shot_id or index}: temporal anchor keyframe {frame_index + 1} is empty or invalid")
            serialized = [json.dumps(frame, sort_keys=True, ensure_ascii=False, default=str) for frame in valid_frames]
            if len(set(serialized)) < min(5, len(valid_frames)):
                errors.append(f"shot {shot_id or index}: temporal anchor keyframes must be distinct")
            validate_keyframe_references(shot_id or str(index), keyframes, assets, errors)
            job_count = shot.get("generation_job_count", shot.get("job_count"))
            jobs = shot.get("generation_jobs", shot.get("jobs"))
            if isinstance(job_count, int) and not isinstance(job_count, bool) and job_count > 1:
                errors.append(f"shot {shot_id or index}: a continuous shot must remain one generation job")
            if isinstance(jobs, list) and len(jobs) > 1:
                errors.append(f"shot {shot_id or index}: a continuous shot must remain one generation job")

    for shot_id, shot in by_id.items():
        pred = predecessor_id(shot)
        if pred and pred not in by_id:
            errors.append(f"shot {shot_id}: predecessor shot {pred} does not exist")
        elif shot.get("transition_mode") == "continuous" and pred in by_id and not is_accepted(by_id[pred]):
            errors.append(f"shot {shot_id}: continuation predecessor {pred} is not accepted")

    states: dict[str, int] = {}
    stack: list[str] = []
    reported: set[tuple[str, ...]] = set()

    def visit(shot_id: str) -> None:
        marker = states.get(shot_id, 0)
        if marker == 2:
            return
        if marker == 1:
            start = stack.index(shot_id)
            cycle = tuple(stack[start:] + [shot_id])
            canonical = min(tuple(cycle[i:-1] + cycle[:i]) for i in range(len(cycle) - 1))
            if canonical not in reported:
                reported.add(canonical)
                errors.append(f"shot graph contains predecessor cycle: {' -> '.join(cycle)}")
            return
        states[shot_id] = 1
        stack.append(shot_id)
        pred = predecessor_id(by_id[shot_id])
        if pred in by_id:
            visit(pred)
        stack.pop()
        states[shot_id] = 2

    for shot_id in by_id:
        visit(shot_id)
    return shots, len(by_id)


def validate_manifest(project_root: Path, manifest_path: Path) -> dict:
    errors: list[str] = []
    warnings: list[str] = []
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {
            "ok": False,
            "errors": [f"manifest cannot be read as JSON: {exc}"],
            "warnings": warnings,
            "summary": {"project_root": str(project_root), "assets": 0, "shots": 0, "background_groups": 0},
        }
    if not isinstance(manifest, dict):
        return {
            "ok": False,
            "errors": ["manifest root must be a JSON object"],
            "warnings": warnings,
            "summary": {"project_root": str(project_root), "assets": 0, "shots": 0, "background_groups": 0},
        }

    assets, files_hashed = validate_assets(project_root, manifest, errors)
    shots, shot_count = validate_shots(manifest, assets, errors)
    background_group_count = validate_background_groups(manifest, assets, shots, errors)
    validate_character_authorities(shots, assets, errors)
    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "summary": {
            "project_root": str(project_root),
            "assets": len(manifest.get("assets", [])) if isinstance(manifest.get("assets"), list) else 0,
            "verified_asset_files": files_hashed,
            "shots": shot_count,
            "background_groups": background_group_count,
            "continuous_shots": sum(shot.get("transition_mode") == "continuous" for shot in shots),
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Preflight a video project manifest and its assets.")
    parser.add_argument("--project-root", required=True, help="project directory containing assets and manifest")
    parser.add_argument("--manifest", help="manifest path (default: <project-root>/project-manifest.json)")
    args = parser.parse_args()

    project_root = Path(args.project_root).resolve()
    if args.manifest:
        manifest_path = Path(args.manifest)
        if not manifest_path.is_absolute():
            root_relative = project_root / manifest_path
            manifest_path = root_relative if root_relative.exists() else manifest_path.resolve()
    else:
        manifest_path = project_root / "project-manifest.json"
    try:
        manifest_path = manifest_path.resolve(strict=True)
    except OSError:
        # Preserve a useful missing-file diagnostic from validate_manifest.
        manifest_path = manifest_path.absolute()

    report = validate_manifest(project_root, manifest_path)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
