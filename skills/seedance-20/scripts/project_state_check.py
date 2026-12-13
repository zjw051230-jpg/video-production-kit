#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from pathlib import PurePosixPath


REQUIRED_PROJECT_FIELDS = {
    "schema_version", "state_revision", "project_id", "project_mode", "surface",
    "clip_budget_sec", "prompt_budget", "story", "world_bible", "reference_registry",
    "scenes", "beats", "clips", "take_history", "current_clip_id", "canon_revision", "updated_at",
}
REQUIRED_SCENE_FIELDS = {
    "scene_id", "scene_index", "narrative_function", "arc_position", "location",
    "time_of_day", "anchor_source", "max_chain_depth", "audio_plan",
    "assigned_clip_ids", "transition_out", "status",
}
ARC_POSITIONS = {"open", "rising", "turn", "climax", "release"}
SCENE_STATUSES = {"planned", "current", "completed", "omitted", "replaced"}
MAX_CHAIN_DEPTH_CEILING = 3
REQUIRED_STORY_FIELDS = {
    "logline", "story_promise", "objective", "initial_condition", "final_outcome",
    "target_duration_sec", "tone", "medium",
}
REQUIRED_BEAT_FIELDS = {
    "beat_id", "description", "narrative_function", "status", "assigned_clip_id", "dependencies",
}
REQUIRED_CLIP_FIELDS = {
    "clip_id", "parent_clip_id", "scene_id", "sequence_index", "prompt_version", "generation_mode",
    "status", "narrative_job", "felt_intent", "already_happened", "this_clip_only", "reserved_for_later",
    "planned_start_state", "planned_end_state", "observed_start_state", "observed_end_state",
    "continuity_locks", "allowed_changes", "continuity_breaks", "accepted_deviations",
    "transition_in", "transition_out", "open_motion_vectors", "handoff_requirements",
    "extension_depth",
}
REQUIRED_CLIP_CONTRACT_FIELDS = {
    "project_id", "clip_id", "parent_clip_id", "scene_id", "sequence_index", "narrative_job", "felt_intent",
    "target_duration_sec", "generation_mode", "shot_structure", "already_happened",
    "this_clip_only", "reserved_for_later", "planned_start_state", "planned_end_state",
    "continuity_locks", "allowed_changes", "status",
}
REQUIRED_TAKE_REVIEW_FIELDS = {
    "project_id", "clip_id", "take_id", "source_status", "verdict",
    "observed_start_state", "observed_end_state", "completed_beats", "incomplete_beats",
    "unexpected_completed_beats", "continuity_breaks", "accepted_deviations",
    "observation_confidence", "uncertainties", "requires_user_confirmation",
}
ACCEPTED = {"accepted", "accepted_with_deviation"}


def load_json(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


def check_required(obj: dict, required: set[str], label: str, errors: list[str]) -> None:
    missing = sorted(required - set(obj))
    if missing:
        errors.append(f"{label}: missing fields: {', '.join(missing)}")


def sequence_paths(root: Path) -> list[Path]:
    paths = []
    for path in (root / "examples").rglob("*.json") if (root / "examples").exists() else []:
        if "project-state" in path.name:
            paths.append(path)
    return sorted(paths)


def iter_asset_records(value: object):
    """Yield records that explicitly declare both an asset path and digest."""
    if isinstance(value, dict):
        if "path" in value and "sha256" in value:
            yield value
        for child in value.values():
            yield from iter_asset_records(child)
    elif isinstance(value, list):
        for child in value:
            yield from iter_asset_records(child)


def validate_asset_records(data: dict, root: Path, rel: str, errors: list[str]) -> None:
    for record in iter_asset_records(data):
        declared_path = record.get("path")
        expected = record.get("sha256")
        if not isinstance(declared_path, str) or not declared_path.strip():
            errors.append(f"{rel}: asset path must be a non-empty path string")
            continue
        if not isinstance(expected, str) or len(expected) != 64 or any(c not in "0123456789abcdefABCDEF" for c in expected):
            errors.append(f"{rel}: asset {declared_path!r} has an invalid SHA-256 digest")
            continue

        # Asset paths are project-relative. Reject lexical traversal before
        # resolving so an in-root path cannot disguise an escape attempt.
        normalized = declared_path.replace("\\", "/")
        if Path(declared_path).is_absolute() or PurePosixPath(normalized).is_absolute() or ".." in PurePosixPath(normalized).parts:
            errors.append(f"{rel}: asset path escapes project root: {declared_path}")
            continue
        asset_path = root / declared_path
        try:
            resolved = asset_path.resolve(strict=True)
            resolved.relative_to(root)
        except FileNotFoundError:
            errors.append(f"{rel}: asset file does not exist: {declared_path}")
            continue
        except (OSError, RuntimeError, ValueError):
            errors.append(f"{rel}: asset path escapes project root or cannot be resolved: {declared_path}")
            continue
        if not resolved.is_file():
            errors.append(f"{rel}: asset path is not a file: {declared_path}")
            continue
        try:
            actual = hashlib.sha256(resolved.read_bytes()).hexdigest()
        except OSError as exc:
            errors.append(f"{rel}: cannot read asset file {declared_path}: {exc}")
            continue
        if actual.lower() != expected.lower():
            errors.append(f"{rel}: asset SHA-256 mismatch for {declared_path}")


def clip_parent_id(clip: dict) -> object:
    for field in ("parent_clip_id", "predecessor_clip_id", "predecessor_id"):
        parent = clip.get(field)
        if parent:
            return parent
    return None


def report_parent_cycles(clips: list[dict], rel: str, errors: list[str]) -> None:
    by_id = {clip.get("clip_id"): clip for clip in clips if isinstance(clip.get("clip_id"), str)}
    state: dict[str, int] = {}
    stack: list[str] = []
    reported: set[tuple[str, ...]] = set()

    def visit(clip_id: str) -> None:
        marker = state.get(clip_id, 0)
        if marker == 2:
            return
        if marker == 1:
            start = stack.index(clip_id)
            cycle = tuple(stack[start:] + [clip_id])
            canonical = min(tuple(cycle[i:-1] + cycle[:i]) for i in range(len(cycle) - 1))
            if canonical not in reported:
                reported.add(canonical)
                errors.append(f"{rel}: predecessor/parent clip cycle detected: {' -> '.join(cycle)}")
            return
        state[clip_id] = 1
        stack.append(clip_id)
        parent = clip_parent_id(by_id[clip_id])
        if isinstance(parent, str) and parent in by_id:
            visit(parent)
        stack.pop()
        state[clip_id] = 2

    for clip_id in by_id:
        visit(clip_id)


def validate_project(path: Path, root: Path) -> list[str]:
    rel = path.relative_to(root).as_posix()
    errors: list[str] = []
    try:
        data = load_json(path)
    except Exception as exc:
        return [f"{rel}: invalid JSON: {exc}"]
    if not isinstance(data, dict):
        return [f"{rel}: project state must be an object"]

    check_required(data, REQUIRED_PROJECT_FIELDS, rel, errors)
    if errors:
        return errors

    if data["project_mode"] not in {"standalone_clip", "sequence_project"}:
        errors.append(f"{rel}: invalid project_mode {data['project_mode']}")
    if data["project_mode"] == "sequence_project" and not data["story"].get("final_outcome"):
        errors.append(f"{rel}: sequence project missing final_outcome")
    check_required(data["story"], REQUIRED_STORY_FIELDS, f"{rel}: story", errors)

    validate_asset_records(data, root, rel, errors)

    clip_ids = set()
    accepted_ids = set()
    scene_ids = set()
    scene_depth_caps = {}
    scene_indexes = set()
    scene_assigned = {}
    clip_scene = {}
    scenes = data.get("scenes", [])
    if not isinstance(scenes, list):
        errors.append(f"{rel}: scenes must be an array of scene objects")
        scenes = []
    for scene in scenes:
        if not isinstance(scene, dict):
            errors.append(f"{rel}: scenes entries must be objects")
            continue
        check_required(scene, REQUIRED_SCENE_FIELDS, f"{rel}: scene", errors)
        sid = scene.get("scene_id")
        if sid in scene_ids:
            errors.append(f"{rel}: duplicate scene_id {sid}")
        scene_ids.add(sid)
        idx = scene.get("scene_index")
        if not isinstance(idx, int) or isinstance(idx, bool) or idx < 1:
            errors.append(f"{rel}: scene {sid} scene_index must be an integer >= 1")
        elif idx in scene_indexes:
            errors.append(f"{rel}: duplicate scene_index {idx}")
        else:
            scene_indexes.add(idx)
        if scene.get("status") not in SCENE_STATUSES:
            errors.append(f"{rel}: scene {sid} invalid status {scene.get('status')}")
        if scene.get("arc_position") not in ARC_POSITIONS:
            errors.append(f"{rel}: scene {sid} invalid arc_position {scene.get('arc_position')}")
        depth_cap = scene.get("max_chain_depth")
        if not isinstance(depth_cap, int) or isinstance(depth_cap, bool) or depth_cap < 0 or depth_cap > MAX_CHAIN_DEPTH_CEILING:
            errors.append(f"{rel}: scene {sid} max_chain_depth must be an integer between 0 and {MAX_CHAIN_DEPTH_CEILING}")
        else:
            scene_depth_caps[sid] = depth_cap
        assigned_list = scene.get("assigned_clip_ids", [])
        seen_assigned = set()
        for assigned in assigned_list if isinstance(assigned_list, list) else []:
            if assigned in seen_assigned:
                errors.append(f"{rel}: scene {sid} lists clip {assigned} more than once")
            seen_assigned.add(assigned)
        scene_assigned[sid] = seen_assigned
    clips = data.get("clips")
    if not isinstance(clips, list):
        errors.append(f"{rel}: clips must be an array of clip objects")
        clips = []
    valid_clips = []
    for clip in clips:
        if not isinstance(clip, dict):
            errors.append(f"{rel}: clips entries must be objects")
            continue
        valid_clips.append(clip)
        check_required(clip, REQUIRED_CLIP_FIELDS, f"{rel}: clip", errors)
        cid = clip.get("clip_id")
        if cid in clip_ids:
            errors.append(f"{rel}: duplicate clip_id {cid}")
        clip_ids.add(cid)
        sid = clip.get("scene_id")
        clip_scene[cid] = sid
        depth = clip.get("extension_depth")
        if not isinstance(depth, int) or isinstance(depth, bool) or depth < 0:
            errors.append(f"{rel}: clip {cid} extension_depth must be a non-negative integer")
            depth = None
        felt = clip.get("felt_intent")
        if "felt_intent" in clip and (not isinstance(felt, str) or not felt.strip()):
            errors.append(f"{rel}: clip {cid} felt_intent must be a non-empty one-line string")
        if sid not in scene_ids:
            errors.append(f"{rel}: clip {cid} scene {sid} is missing")
        elif sid in scene_depth_caps and depth is not None and depth > scene_depth_caps[sid]:
            errors.append(
                f"{rel}: clip {cid} extension_depth {depth} exceeds "
                f"scene {sid} max_chain_depth {scene_depth_caps[sid]}; open from canonical references instead"
            )
        if clip.get("status") in ACCEPTED:
            accepted_ids.add(cid)
            if not clip.get("observed_end_state"):
                errors.append(f"{rel}: accepted clip {cid} missing observed_end_state")
        if clip.get("status") == "rejected" and clip.get("observed_end_state"):
            errors.append(f"{rel}: rejected clip {cid} must not publish observed_end_state as canon")

    report_parent_cycles(valid_clips, rel, errors)
    for clip in valid_clips:
        cid = clip.get("clip_id")
        parent = clip_parent_id(clip)
        if clip.get("sequence_index", 1) > 1:
            if not parent:
                errors.append(f"{rel}: later clip {cid} missing parent_clip_id")
            elif not isinstance(parent, str):
                errors.append(f"{rel}: later clip {cid} parent_clip_id must be a string")
            elif parent not in clip_ids:
                errors.append(f"{rel}: later clip {cid} parent {parent} is missing")
            elif clip.get("status") != "planned" and parent not in accepted_ids:
                errors.append(f"{rel}: later clip {cid} parent {parent} is not accepted")
        overlap_current_future = set(clip.get("this_clip_only", [])) & set(clip.get("reserved_for_later", []))
        if overlap_current_future:
            errors.append(f"{rel}: clip {cid} overlaps current and reserved beats: {sorted(overlap_current_future)}")
        overlap_done_current = set(clip.get("already_happened", [])) & set(clip.get("this_clip_only", []))
        if overlap_done_current:
            errors.append(f"{rel}: clip {cid} replays completed beats: {sorted(overlap_done_current)}")

    beats = data.get("beats")
    if not isinstance(beats, list):
        errors.append(f"{rel}: beats must be an array of beat objects")
        beats = []
    for beat in beats:
        if not isinstance(beat, dict):
            errors.append(f"{rel}: beats entries must be objects")
            continue
        check_required(beat, REQUIRED_BEAT_FIELDS, f"{rel}: beat", errors)
        assigned = beat.get("assigned_clip_id")
        if assigned is not None and assigned not in clip_ids:
            errors.append(f"{rel}: beat {beat.get('beat_id')} assigned to missing clip {assigned}")

    assignment_owners = {}
    for sid, assigned_set in scene_assigned.items():
        for assigned in assigned_set:
            if assigned not in clip_ids:
                errors.append(f"{rel}: scene {sid} assigned to missing clip {assigned}")
            assignment_owners.setdefault(assigned, []).append(sid)
    for cid, owners in assignment_owners.items():
        if len(owners) > 1:
            errors.append(f"{rel}: clip {cid} is assigned to multiple scenes: {sorted(owners)}")
    for cid, sid in clip_scene.items():
        if sid in scene_assigned and cid not in scene_assigned[sid]:
            errors.append(f"{rel}: clip {cid} carries scene_id {sid} but scene {sid} does not list it in assigned_clip_ids")
        owners = assignment_owners.get(cid, [])
        if owners and sid not in owners:
            errors.append(f"{rel}: clip {cid} carries scene_id {sid} but is listed under scene {owners[0]}")

    references = data.get("reference_registry", [])
    if not isinstance(references, list):
        errors.append(f"{rel}: reference_registry must be an array")
        references = []
    for ref in references:
        if not isinstance(ref, dict):
            errors.append(f"{rel}: reference_registry entries must be objects")
            continue
        if not ref.get("preserve_exact_tag"):
            errors.append(f"{rel}: reference {ref.get('tag')} must set preserve_exact_tag true")

    if data["current_clip_id"] not in clip_ids:
        errors.append(f"{rel}: current_clip_id missing from clips")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("repo", nargs="?", default=".")
    parser.add_argument("--strict", action="store_true")
    args = parser.parse_args()

    root = Path(args.repo).resolve()
    errors: list[str] = []
    paths = sequence_paths(root)
    if not paths:
        errors.append("missing project-state examples")
    for path in paths:
        errors.extend(validate_project(path, root))

    for path in sorted((root / "examples").rglob("*.json")) if (root / "examples").exists() else []:
        rel = path.relative_to(root).as_posix()
        try:
            obj = load_json(path)
        except Exception as exc:
            errors.append(f"{rel}: invalid JSON: {exc}")
            continue
        if not isinstance(obj, dict):
            errors.append(f"{rel}: JSON example must be an object")
            continue
        if "contract" in path.name:
            check_required(obj, REQUIRED_CLIP_CONTRACT_FIELDS, rel, errors)
            felt = obj.get("felt_intent")
            if "felt_intent" in obj and (not isinstance(felt, str) or not felt.strip()):
                errors.append(f"{rel}: felt_intent must be a non-empty one-line string")
            if set(obj.get("this_clip_only", [])) & set(obj.get("reserved_for_later", [])):
                errors.append(f"{rel}: current and reserved beats overlap")
        if "take-review" in path.name or path.name == "take-review.json":
            check_required(obj, REQUIRED_TAKE_REVIEW_FIELDS, rel, errors)
            if obj.get("verdict") == "reject" and obj.get("accepted_deviations"):
                errors.append(f"{rel}: rejected take must not accept deviations")

    for schema in (root / "schemas").glob("*.schema.json") if (root / "schemas").exists() else []:
        try:
            load_json(schema)
        except Exception as exc:
            errors.append(f"{schema.relative_to(root).as_posix()}: invalid JSON: {exc}")

    if errors:
        print("Project state errors:")
        for error in errors:
            print(f"- {error}")
        return 1
    print(f"Project state check passed: {len(paths)} project states.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
