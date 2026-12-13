#!/usr/bin/env python3
"""Validate and import portable voice-handoff.v1 bundles."""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from workflow_state import load_json, lock_path, mutate_json, write_json


CONTRACT = "media-production-voice-handoff.v1"
IMPORT_CONTRACT = "media-production-voice-import.v1"
MANIFEST_NAME = "voice-handoff.v1.json"
STATE_NAME = "video-batch-state.json"
SAFE_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
AUDIO_RELPATH = re.compile(r"^[A-Za-z0-9._/-]+\.mp3$")


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"Duplicate JSON object key: {key}")
        value[key] = item
    return value


def _read_manifest(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_json_object)
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError(f"Could not read voice handoff manifest {path}: {error}") from error
    if not isinstance(value, dict):
        raise ValueError("Voice handoff manifest must contain a JSON object")
    return value


def _required_string(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value


def _string_array(value: Any, label: str) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{label} must be an array")
    result: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        entry = _required_string(item, f"{label}[{index}]")
        if entry in seen:
            raise ValueError(f"{label} contains duplicate value {entry!r}")
        seen.add(entry)
        result.append(entry)
    return result


def _validate_manifest_structure(manifest: dict[str, Any]) -> None:
    allowed = {
        "schema_version", "contract", "project_id", "run_id", "generated_at", "include_captions",
        "required_line_ids", "missing_line_ids", "waived_line_ids", "track_count", "tracks",
    }
    if set(manifest) - allowed:
        raise ValueError(f"Voice handoff manifest has unsupported fields: {sorted(set(manifest) - allowed)}")
    required = allowed
    if set(manifest) != required:
        raise ValueError(f"Voice handoff manifest is missing fields: {sorted(required - set(manifest))}")
    if isinstance(manifest["schema_version"], bool) or manifest["schema_version"] != 1:
        raise ValueError("schema_version must be 1")
    if manifest["contract"] != CONTRACT:
        raise ValueError(f"contract must be {CONTRACT!r}")
    _required_string(manifest["project_id"], "project_id")
    run_id = _required_string(manifest["run_id"], "run_id")
    if not SAFE_RUN_ID.fullmatch(run_id):
        raise ValueError("run_id must contain 1-100 letters, digits, dot, underscore, or hyphen and start with a letter or digit")
    generated_at = _required_string(manifest["generated_at"], "generated_at")
    try:
        parsed_time = datetime.fromisoformat(generated_at.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError("generated_at must be a valid date-time") from error
    if parsed_time.tzinfo is None or parsed_time.utcoffset() is None:
        raise ValueError("generated_at must include a timezone")
    if not isinstance(manifest["include_captions"], bool):
        raise ValueError("include_captions must be boolean")

    required_ids = _string_array(manifest["required_line_ids"], "required_line_ids")
    missing_ids = _string_array(manifest["missing_line_ids"], "missing_line_ids")
    if not isinstance(manifest["waived_line_ids"], list):
        raise ValueError("waived_line_ids must be an array")
    waived_ids: set[str] = set()
    for index, waiver in enumerate(manifest["waived_line_ids"]):
        label = f"waived_line_ids[{index}]"
        if not isinstance(waiver, dict) or set(waiver) != {"line_id", "reason", "reviewer"}:
            raise ValueError(f"{label} must contain line_id, reason, and reviewer")
        line_id = _required_string(waiver["line_id"], f"{label}.line_id")
        _required_string(waiver["reason"], f"{label}.reason")
        _required_string(waiver["reviewer"], f"{label}.reviewer")
        if line_id in waived_ids:
            raise ValueError(f"waived_line_ids contains duplicate line_id {line_id!r}")
        waived_ids.add(line_id)
    if any(line_id not in required_ids for line_id in missing_ids):
        raise ValueError("missing_line_ids must contain only required line IDs")

    track_count = manifest["track_count"]
    tracks = manifest["tracks"]
    if isinstance(track_count, bool) or not isinstance(track_count, int) or track_count < 0:
        raise ValueError("track_count must be a non-negative integer")
    if not isinstance(tracks, list):
        raise ValueError("tracks must be an array")
    if track_count != len(tracks):
        raise ValueError("track_count must equal the number of tracks")

    allowed_track = {
        "line_id", "take_id", "audio_relpath", "sha256", "duration_sec", "format", "qc_verdict",
        "qc_score", "review_status", "provenance", "caption_text",
    }
    required_track = allowed_track - {"caption_text"}
    seen_lines: set[str] = set()
    for index, track in enumerate(tracks):
        label = f"tracks[{index}]"
        if not isinstance(track, dict):
            raise ValueError(f"{label} must be an object")
        if set(track) - allowed_track:
            raise ValueError(f"{label} has unsupported fields: {sorted(set(track) - allowed_track)}")
        if not required_track <= set(track):
            raise ValueError(f"{label} is missing fields: {sorted(required_track - set(track))}")
        line_id = _required_string(track["line_id"], f"{label}.line_id")
        if line_id in seen_lines:
            raise ValueError(f"Duplicate line_id: {line_id}")
        seen_lines.add(line_id)
        _required_string(track["take_id"], f"{label}.take_id")
        relpath = track["audio_relpath"]
        if not isinstance(relpath, str) or not AUDIO_RELPATH.fullmatch(relpath) or "\\" in relpath:
            raise ValueError(f"{label}.audio_relpath must be a strictly relative POSIX .mp3 path")
        pure_path = PurePosixPath(relpath)
        if pure_path.is_absolute() or any(part in {"", ".", ".."} for part in relpath.split("/")):
            raise ValueError(f"{label}.audio_relpath must not be absolute or contain dot/traversal segments")
        digest = track["sha256"]
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            raise ValueError(f"{label}.sha256 must be a 64-character SHA-256 digest")
        duration = track["duration_sec"]
        if isinstance(duration, bool) or not isinstance(duration, (int, float)) or not math.isfinite(float(duration)) or duration <= 0:
            raise ValueError(f"{label}.duration_sec must be a positive finite number")
        if track["format"] != "mp3":
            raise ValueError(f"{label}.format must be 'mp3'")
        if track["qc_verdict"] not in {"pass", "warn"}:
            raise ValueError(f"{label}.qc_verdict must be 'pass' or 'warn'")
        score = track["qc_score"]
        if isinstance(score, bool) or not isinstance(score, int) or not 0 <= score <= 100:
            raise ValueError(f"{label}.qc_score must be an integer from 0 to 100")
        if track["review_status"] != "approved":
            raise ValueError(f"{label}.review_status must be 'approved'")
        if "caption_text" in track:
            if not manifest["include_captions"]:
                raise ValueError(f"{label}.caption_text is not allowed when include_captions is false")
            if not isinstance(track["caption_text"], str):
                raise ValueError(f"{label}.caption_text must be a string")
        provenance = track["provenance"]
        provenance_required = {"run_id", "task_name", "input_task_id", "variant"}
        if not isinstance(provenance, dict) or set(provenance) != provenance_required:
            raise ValueError(f"{label}.provenance must contain run_id, task_name, input_task_id, and variant")
        for key in ("run_id", "task_name", "input_task_id"):
            _required_string(provenance[key], f"{label}.provenance.{key}")
        variant = provenance["variant"]
        if isinstance(variant, bool) or not (
            isinstance(variant, int) and variant >= 1
            or isinstance(variant, str) and bool(variant.strip())
        ):
            raise ValueError(f"{label}.provenance.variant must be a positive integer or non-empty string")

    if seen_lines.intersection(missing_ids):
        raise ValueError("missing_line_ids cannot also appear in tracks")
    waived_required = waived_ids.intersection(required_ids)
    undeclared_missing = set(required_ids) - seen_lines - set(missing_ids) - waived_required
    if undeclared_missing:
        raise ValueError(f"Required line IDs absent from tracks are not declared missing or waived: {sorted(undeclared_missing)}")


def _bundle_audio_path(bundle_root: Path, relpath: str, label: str) -> Path:
    candidate = bundle_root.joinpath(*PurePosixPath(relpath).parts)
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise ValueError(f"{label} does not resolve to a readable file: {relpath}") from error
    try:
        resolved.relative_to(bundle_root)
    except ValueError as error:
        raise ValueError(f"{label} resolves outside the bundle directory: {relpath}") from error
    if not resolved.is_file():
        raise ValueError(f"{label} is not a file: {relpath}")
    return resolved


def _probe_audio(path: Path, label: str) -> float | None:
    executable = shutil.which("ffprobe")
    if executable is None:
        return None
    try:
        result = subprocess.run(
            [executable, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError as error:
        raise ValueError(f"Could not run ffprobe for {label}: {error}") from error
    if result.returncode:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise ValueError(f"ffprobe could not read {label}: {detail or 'unknown media error'}")
    try:
        metadata = json.loads(result.stdout.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError(f"ffprobe returned invalid metadata for {label}") from error
    if not isinstance(metadata, dict):
        raise ValueError(f"ffprobe returned invalid metadata for {label}")
    streams = metadata.get("streams")
    audio = [item for item in streams if isinstance(item, dict) and item.get("codec_type") == "audio"] if isinstance(streams, list) else []
    if not audio:
        raise ValueError(f"{label} has no readable audio stream")
    values = [audio[0].get("duration"), metadata.get("format", {}).get("duration") if isinstance(metadata.get("format"), dict) else None]
    measured: float | None = None
    for value in values:
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number) and number > 0:
            measured = number
            break
    if measured is None:
        raise ValueError(f"{label} has no valid positive measured duration")
    return measured


def validate_handoff_bundle(
    bundle_dir: Path,
    manifest_path: Path | None = None,
    allow_missing: bool = False,
) -> dict[str, Any]:
    """Load and validate a handoff manifest and every referenced MP3 file."""
    if not isinstance(allow_missing, bool):
        raise ValueError("allow_missing must be boolean")
    try:
        bundle_root = Path(bundle_dir).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise ValueError(f"Bundle directory does not exist: {bundle_dir}") from error
    if not bundle_root.is_dir():
        raise ValueError(f"Bundle path is not a directory: {bundle_root}")
    if manifest_path is None:
        path = bundle_root / MANIFEST_NAME
    else:
        path = Path(manifest_path).expanduser()
        if not path.is_absolute():
            path = bundle_root / path
    try:
        path = path.resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise ValueError(f"Voice handoff manifest does not exist: {path}") from error
    if not path.is_file():
        raise ValueError(f"Voice handoff manifest is not a file: {path}")
    manifest = _read_manifest(path)
    _validate_manifest_structure(manifest)
    missing_ids = manifest["missing_line_ids"]
    if missing_ids and not allow_missing:
        raise ValueError(f"Voice handoff is missing required line IDs: {missing_ids}; pass --allow-missing to import a partial bundle")

    bundle_paths: set[str] = set()
    for index, track in enumerate(manifest["tracks"]):
        label = f"tracks[{index}].audio_relpath"
        relpath = track["audio_relpath"]
        if relpath in bundle_paths:
            raise ValueError(f"Duplicate audio_relpath: {relpath}")
        bundle_paths.add(relpath)
        media_path = _bundle_audio_path(bundle_root, relpath, label)
        actual_digest = hashlib.sha256(media_path.read_bytes()).hexdigest()
        if not hmac.compare_digest(actual_digest, track["sha256"].lower()):
            raise ValueError(f"SHA-256 checksum mismatch for {relpath}")
        _probe_audio(media_path, label)
    return manifest


def _import_relpath(audio_relpath: str) -> PurePosixPath:
    parts = PurePosixPath(audio_relpath).parts
    if parts and parts[0] == "audio":
        parts = parts[1:]
    if not parts:
        raise ValueError(f"audio_relpath does not contain a filename: {audio_relpath}")
    return PurePosixPath(*parts)


def _import_manifest_path(project_root: Path, run_id: str) -> Path:
    return project_root / "data" / "imported-voice" / run_id / "import-manifest.json"


def _read_existing_import(path: Path) -> dict[str, Any]:
    try:
        value = _read_manifest(path)
    except ValueError as error:
        raise ValueError(f"An existing import for this run_id is incomplete or invalid: {path}") from error
    if value.get("contract") != IMPORT_CONTRACT or not isinstance(value.get("tracks"), list):
        raise ValueError(f"An existing import for this run_id is incomplete or invalid: {path}")
    return value


def _same_track_digests(left: dict[str, Any], right: dict[str, Any]) -> bool:
    left_tracks = left.get("tracks")
    right_tracks = right.get("tracks")
    if not isinstance(left_tracks, list) or not isinstance(right_tracks, list):
        return False
    def mapping(tracks: list[Any]) -> dict[str, str] | None:
        values: dict[str, str] = {}
        for track in tracks:
            if not isinstance(track, dict) or not isinstance(track.get("line_id"), str) or not isinstance(track.get("sha256"), str):
                return None
            if track["line_id"] in values:
                return None
            values[track["line_id"]] = track["sha256"].lower()
        return values
    left_values, right_values = mapping(left_tracks), mapping(right_tracks)
    return left_values is not None and left_values == right_values


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _state_defaults(project_root: Path) -> dict[str, Any]:
    timestamp = _now()
    return {
        "schema_version": 1,
        "project_root": str(project_root),
        "created_at": timestamp,
        "updated_at": timestamp,
        "batches": {},
        "approval_gates": {},
        "canon": {},
        "shot_state": {},
        "state_epoch": 0,
    }


def _record_import_state(project_root: Path, import_manifest: dict[str, Any], import_path: Path) -> None:
    checkpoint = project_root / ".codex" / STATE_NAME
    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    if not checkpoint.exists():
        write_json(checkpoint, _state_defaults(project_root))

    run_id = import_manifest["run_id"]
    metadata = {
        "run_id": run_id,
        "source_project_id": import_manifest["source_project_id"],
        "import_manifest_path": str(import_path),
        "track_count": import_manifest["track_count"],
        "missing_line_ids": list(import_manifest["missing_line_ids"]),
        "track_digests": {track["line_id"]: track["sha256"] for track in import_manifest["tracks"]},
        "imported_at": import_manifest["imported_at"],
    }

    def action(state: dict[str, Any]) -> None:
        state.setdefault("imported_voice_runs", {})[run_id] = metadata
        state.setdefault("project_root", str(project_root))
        state["updated_at"] = _now()

    mutate_json(checkpoint, action)


def _make_import_manifest(source: dict[str, Any], project_root: Path, import_root: Path) -> dict[str, Any]:
    imported_at = _now()
    tracks: list[dict[str, Any]] = []
    for source_track in source["tracks"]:
        relpath = _import_relpath(source_track["audio_relpath"])
        target = import_root / "audio" / Path(*relpath.parts)
        track = {
            key: value for key, value in source_track.items()
        }
        track["source_audio_relpath"] = source_track["audio_relpath"]
        track["audio_relpath"] = target.relative_to(project_root).as_posix()
        track["audio_path"] = str(target)
        tracks.append(track)
    return {
        "schema_version": 1,
        "contract": IMPORT_CONTRACT,
        "source_project_id": source["project_id"],
        "run_id": source["run_id"],
        "generated_at": source["generated_at"],
        "imported_at": imported_at,
        "include_captions": source["include_captions"],
        "required_line_ids": list(source["required_line_ids"]),
        "missing_line_ids": list(source["missing_line_ids"]),
        "waived_line_ids": list(source["waived_line_ids"]),
        "track_count": len(tracks),
        "tracks": tracks,
    }


def import_voice_bundle(
    project_root: Path,
    bundle_dir: Path,
    manifest_path: Path | None = None,
    allow_missing: bool = False,
) -> dict[str, Any]:
    """Validate and copy a handoff bundle into a video project."""
    source = validate_handoff_bundle(bundle_dir, manifest_path, allow_missing=allow_missing)
    try:
        root = Path(project_root).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise ValueError(f"Project root does not exist: {project_root}") from error
    if not root.is_dir():
        raise ValueError(f"Project root is not a directory: {root}")
    bundle_root = Path(bundle_dir).expanduser().resolve(strict=True)
    if manifest_path is None:
        source_manifest_path = bundle_root / MANIFEST_NAME
    else:
        source_manifest_path = Path(manifest_path).expanduser()
        if not source_manifest_path.is_absolute():
            source_manifest_path = bundle_root / source_manifest_path
        source_manifest_path = source_manifest_path.resolve(strict=True)

    run_id = source["run_id"]
    import_path = _import_manifest_path(root, run_id)
    import_root = import_path.parent
    import_parent = import_root.parent
    import_parent.mkdir(parents=True, exist_ok=True)
    try:
        resolved_parent = import_parent.resolve(strict=True)
        resolved_parent.relative_to(root)
    except (OSError, ValueError) as error:
        raise ValueError("Imported voice storage resolves outside the project root") from error

    if import_root.exists() or import_root.is_symlink():
        if import_root.is_symlink() or not import_root.is_dir() or not import_path.is_file():
            raise ValueError(f"An existing import for run_id {run_id!r} is incomplete; refusing to overwrite it")
        existing = _read_existing_import(import_path)
        if existing.get("run_id") != run_id or not _same_track_digests(existing, source):
            raise ValueError(f"run_id {run_id!r} already exists with different track SHA-256 digests")
        for track in existing["tracks"]:
            audio = Path(track.get("audio_path", ""))
            try:
                resolved_audio = audio.resolve(strict=True)
                resolved_audio.relative_to(root)
            except (OSError, ValueError) as error:
                raise ValueError("Existing imported voice audio is missing or outside the project root") from error
            digest = hashlib.sha256(resolved_audio.read_bytes()).hexdigest()
            if digest != str(track.get("sha256", "")).lower():
                raise ValueError(f"Existing imported voice audio checksum mismatch for {track.get('line_id')}")
        _record_import_state(root, existing, import_path)
        return {
            "ok": True,
            "run_id": run_id,
            "imported_count": existing["track_count"],
            "missing_line_ids": list(existing["missing_line_ids"]),
            "import_manifest_path": str(import_path),
            "tracks": existing["tracks"],
        }

    staged_manifest = _make_import_manifest(source, root, import_root)
    temporary_root = Path(tempfile.mkdtemp(prefix=f".{run_id}.", suffix=".importing", dir=import_parent))
    try:
        for source_track, imported_track in zip(source["tracks"], staged_manifest["tracks"]):
            relative = Path(imported_track["audio_relpath"]).relative_to(Path("data/imported-voice") / run_id)
            destination = temporary_root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            source_path = _bundle_audio_path(bundle_root, source_track["audio_relpath"], "audio_relpath")
            shutil.copyfile(source_path, destination)
            if hashlib.sha256(destination.read_bytes()).hexdigest() != source_track["sha256"].lower():
                raise ValueError(f"Staged voice audio checksum mismatch for {source_track['line_id']}")
        staged_path = temporary_root / "import-manifest.json"
        _write_json(staged_path, staged_manifest)
        try:
            os.rename(temporary_root, import_root)
        except FileExistsError as error:
            raise ValueError(f"An import for run_id {run_id!r} was created concurrently; retry the import") from error
    finally:
        if temporary_root.exists():
            shutil.rmtree(temporary_root)

    _record_import_state(root, staged_manifest, import_path)
    return {
        "ok": True,
        "run_id": run_id,
        "imported_count": staged_manifest["track_count"],
        "missing_line_ids": list(staged_manifest["missing_line_ids"]),
        "import_manifest_path": str(import_path),
        "tracks": staged_manifest["tracks"],
    }


def build_voice_cues(import_manifest: dict[str, Any], cue_schedule: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Map scheduled line IDs to imported audio cues accepted by assemble_video."""
    if not isinstance(import_manifest, dict) or not isinstance(import_manifest.get("tracks"), list):
        raise ValueError("import_manifest must contain a tracks array")
    if not isinstance(cue_schedule, list):
        raise ValueError("cue_schedule must be an array")
    tracks: dict[str, dict[str, Any]] = {}
    for item in import_manifest["tracks"]:
        if not isinstance(item, dict) or not isinstance(item.get("line_id"), str):
            raise ValueError("import_manifest tracks must contain line_id strings")
        if item["line_id"] in tracks:
            raise ValueError(f"Duplicate imported line_id: {item['line_id']}")
        tracks[item["line_id"]] = item
    cues: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, scheduled in enumerate(cue_schedule):
        label = f"cue_schedule[{index}]"
        if not isinstance(scheduled, dict):
            raise ValueError(f"{label} must be an object")
        if set(scheduled) - {"line_id", "start_sec"}:
            raise ValueError(f"{label} may contain only line_id and start_sec")
        line_id = _required_string(scheduled.get("line_id"), f"{label}.line_id")
        if line_id in seen:
            raise ValueError(f"Duplicate scheduled line_id: {line_id}")
        seen.add(line_id)
        track = tracks.get(line_id)
        if track is None:
            raise ValueError(f"No imported voice track for scheduled line_id {line_id!r}")
        start = scheduled.get("start_sec")
        if isinstance(start, bool) or not isinstance(start, (int, float)) or not math.isfinite(float(start)) or start < 0:
            raise ValueError(f"{label}.start_sec must be a finite non-negative number")
        audio_path = track.get("audio_path")
        if not isinstance(audio_path, str) or not audio_path:
            raise ValueError(f"Imported track {line_id!r} has no audio_path")
        duration = track.get("duration_sec")
        cue: dict[str, Any] = {
            "cue_id": line_id,
            "audio_path": audio_path,
            "start_sec": float(start),
        }
        if isinstance(duration, (int, float)) and not isinstance(duration, bool) and math.isfinite(float(duration)) and duration > 0:
            cue["duration_sec"] = float(duration)
        if "caption_text" in track:
            cue["caption_text"] = track["caption_text"]
        cues.append(cue)
    return cues


__all__ = ["validate_handoff_bundle", "import_voice_bundle", "build_voice_cues"]
