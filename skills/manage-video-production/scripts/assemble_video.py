#!/usr/bin/env python3
"""Deterministically assemble a project edit plan into a staged MP4 delivery."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path, PurePosixPath
from typing import Any

sys.dont_write_bytecode = True


DEFAULT_OUTPUT_PROFILE = {
    "width": 1080,
    "height": 1920,
    "fps": 30,
    "fit_mode": "pad",
    "mute_source_audio": True,
    "audio_sample_rate": 48000,
}
PLAN_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _run(args: list[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    except FileNotFoundError as error:
        raise ValueError(f"Required media tool was not found: {args[0]}") from error


def ffmpeg_version() -> str:
    result = _run(["ffmpeg", "-version"])
    if result.returncode:
        raise ValueError("Could not read FFmpeg version: " + result.stderr.decode("utf-8", "replace").strip())
    return result.stdout.decode("utf-8", "replace").splitlines()[0]


def _probe(path: Path) -> dict[str, Any]:
    result = _run([
        "ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path),
    ])
    if result.returncode:
        raise ValueError(f"Could not inspect media {path}: {result.stderr.decode('utf-8', 'replace').strip()}")
    try:
        value = json.loads(result.stdout.decode("utf-8"))
    except json.JSONDecodeError as error:
        raise ValueError(f"ffprobe returned invalid JSON for {path}") from error
    if not isinstance(value, dict):
        raise ValueError(f"ffprobe returned invalid media metadata for {path}")
    return value


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _safe_media_path(value: Any, project_root: Path, workspace_root: Path, field: str) -> Path:
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError(f"{field} must be a non-empty path")
    # Reject traversal syntax before resolution, including Windows separators on POSIX.
    if ".." in PurePosixPath(value.replace("\\", "/")).parts:
        raise ValueError(f"{field} must not contain path traversal: {value}")
    declared = Path(value).expanduser()
    candidates = [declared] if declared.is_absolute() else [project_root / declared, workspace_root / declared]
    target: Path | None = None
    for candidate in candidates:
        try:
            resolved = candidate.resolve(strict=True)
        except (FileNotFoundError, OSError):
            continue
        if resolved.is_file():
            target = resolved
            break
    if target is None:
        raise ValueError(f"{field} does not name an existing file: {value}")
    if not (_within(target, project_root) or _within(target, workspace_root)):
        raise ValueError(f"{field} resolves outside the allowed project/workspace roots: {value}")
    return target


def load_edit_plan(path: str | Path) -> tuple[dict[str, Any], Path, str]:
    plan_path = Path(path).expanduser().resolve(strict=True)
    if not plan_path.is_file():
        raise ValueError(f"Edit plan is not a file: {plan_path}")
    raw = plan_path.read_bytes()
    try:
        plan = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"Could not read edit plan JSON: {error}") from error
    if not isinstance(plan, dict):
        raise ValueError("Edit plan must contain a JSON object")
    return plan, plan_path, hashlib.sha256(raw).hexdigest()


def _finite_number(value: Any, label: str, *, minimum: float | None = None, exclusive_minimum: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ValueError(f"{label} must be a finite number")
    number = float(value)
    if minimum is not None and (number <= minimum if exclusive_minimum else number < minimum):
        operator = "greater than" if exclusive_minimum else "at least"
        raise ValueError(f"{label} must be {operator} {minimum}")
    return number


def validate_edit_plan(
    plan: dict[str, Any], project_root: str | Path, *, workspace_root: str | Path | None = None,
) -> dict[str, Any]:
    root = Path(project_root).resolve(strict=True)
    workspace = Path(workspace_root or Path.cwd()).resolve(strict=True)
    if not root.is_dir():
        raise ValueError(f"Project root is not a directory: {root}")
    allowed_top = {"schema_version", "edit_plan_id", "batch_id", "output_profile", "clips", "voice_cues", "captions"}
    if set(plan) - allowed_top:
        raise ValueError(f"Edit plan has unsupported fields: {sorted(set(plan) - allowed_top)}")
    if plan.get("schema_version") != 1:
        raise ValueError("Edit plan schema_version must be 1")
    plan_id = plan.get("edit_plan_id")
    if not isinstance(plan_id, str) or not PLAN_ID_PATTERN.fullmatch(plan_id):
        raise ValueError("edit_plan_id must contain only letters, digits, dot, underscore, and hyphen")
    if not isinstance(plan.get("batch_id"), str) or not plan["batch_id"].strip():
        raise ValueError("batch_id must be a non-empty string")

    profile = plan.get("output_profile")
    if not isinstance(profile, dict):
        raise ValueError("output_profile must be an object")
    if set(profile) - set(DEFAULT_OUTPUT_PROFILE):
        raise ValueError(f"output_profile has unsupported fields: {sorted(set(profile) - set(DEFAULT_OUTPUT_PROFILE))}")
    merged_profile = {**DEFAULT_OUTPUT_PROFILE, **profile}
    for name in ("width", "height", "audio_sample_rate"):
        value = merged_profile[name]
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"output_profile.{name} must be an integer")
        if value < (8000 if name == "audio_sample_rate" else 2):
            raise ValueError(f"output_profile.{name} is below its supported minimum")
    if merged_profile["width"] % 2 or merged_profile["height"] % 2:
        raise ValueError("output_profile width and height must be even for yuv420p")
    merged_profile["fps"] = _finite_number(merged_profile.get("fps"), "output_profile.fps", minimum=0, exclusive_minimum=True)
    if merged_profile["fps"] > 240:
        raise ValueError("output_profile.fps must not exceed 240")
    if merged_profile["fit_mode"] not in {"pad", "crop"}:
        raise ValueError("output_profile.fit_mode must be 'pad' or 'crop'")
    if not isinstance(merged_profile["mute_source_audio"], bool):
        raise ValueError("output_profile.mute_source_audio must be boolean")

    raw_clips = plan.get("clips")
    if not isinstance(raw_clips, list) or not raw_clips:
        raise ValueError("clips must be a non-empty array")
    clips: list[dict[str, Any]] = []
    timeline = 0.0
    for index, clip in enumerate(raw_clips):
        label = f"clips[{index}]"
        if not isinstance(clip, dict):
            raise ValueError(f"{label} must be an object")
        if set(clip) - {"shot_id", "take_path", "in_sec", "out_sec"}:
            raise ValueError(f"{label} has unsupported fields")
        if not isinstance(clip.get("shot_id"), str) or not clip["shot_id"].strip():
            raise ValueError(f"{label}.shot_id must be a non-empty string")
        in_sec = _finite_number(clip.get("in_sec"), f"{label}.in_sec", minimum=0)
        out_sec = _finite_number(clip.get("out_sec"), f"{label}.out_sec", minimum=0, exclusive_minimum=True)
        if out_sec <= in_sec:
            raise ValueError(f"{label} must have positive duration (out_sec > in_sec)")
        media_path = _safe_media_path(clip.get("take_path"), root, workspace, f"{label}.take_path")
        metadata = _probe(media_path)
        video_streams = [item for item in metadata.get("streams", []) if item.get("codec_type") == "video"]
        if not video_streams:
            raise ValueError(f"{label}.take_path has no video stream: {media_path}")
        source_duration = _stream_duration(video_streams[0], metadata)
        if source_duration is not None and out_sec > source_duration + 0.05:
            raise ValueError(f"{label}.out_sec exceeds source duration ({source_duration:.3f}s)")
        duration = out_sec - in_sec
        timeline += duration
        clips.append({
            "shot_id": clip["shot_id"], "path": media_path, "in_sec": in_sec,
            "out_sec": out_sec, "duration_sec": duration,
            "has_audio": any(item.get("codec_type") == "audio" for item in metadata.get("streams", [])),
        })

    raw_cues = plan.get("voice_cues", [])
    if not isinstance(raw_cues, list):
        raise ValueError("voice_cues must be an array")
    cues: list[dict[str, Any]] = []
    cue_ids: set[str] = set()
    for index, cue in enumerate(raw_cues):
        label = f"voice_cues[{index}]"
        if not isinstance(cue, dict):
            raise ValueError(f"{label} must be an object")
        allowed = {"cue_id", "audio_path", "start_sec", "duration_sec", "gain_db", "caption_text"}
        if set(cue) - allowed:
            raise ValueError(f"{label} has unsupported fields")
        cue_id = cue.get("cue_id")
        if not isinstance(cue_id, str) or not cue_id.strip():
            raise ValueError(f"{label}.cue_id must be a non-empty string")
        if cue_id in cue_ids:
            raise ValueError(f"Duplicate voice cue id: {cue_id}")
        cue_ids.add(cue_id)
        start_sec = _finite_number(cue.get("start_sec"), f"{label}.start_sec", minimum=0)
        path = _safe_media_path(cue.get("audio_path"), root, workspace, f"{label}.audio_path")
        metadata = _probe(path)
        audio_streams = [item for item in metadata.get("streams", []) if item.get("codec_type") == "audio"]
        if not audio_streams:
            raise ValueError(f"{label}.audio_path has no audio stream: {path}")
        media_duration = _stream_duration(audio_streams[0], metadata)
        requested_duration = cue.get("duration_sec")
        duration = (
            _finite_number(requested_duration, f"{label}.duration_sec", minimum=0, exclusive_minimum=True)
            if requested_duration is not None else media_duration
        )
        if duration is None or duration <= 0:
            raise ValueError(f"Could not determine positive duration for {label}")
        if start_sec >= timeline or start_sec + duration > timeline + 1e-9:
            raise ValueError(f"{label} must fit inside the {timeline:.3f}s edit timeline")
        gain_db = _finite_number(cue.get("gain_db", 0), f"{label}.gain_db")
        if not -120 <= gain_db <= 24:
            raise ValueError(f"{label}.gain_db must be between -120 and 24")
        caption = cue.get("caption_text")
        if caption is not None and not isinstance(caption, str):
            raise ValueError(f"{label}.caption_text must be a string")
        cues.append({
            "cue_id": cue_id, "path": path, "start_sec": start_sec,
            "duration_sec": duration, "gain_db": gain_db, "caption_text": caption,
        })

    captions = plan.get("captions")
    if not isinstance(captions, dict) or set(captions) - {"emit_srt", "burn_in"}:
        raise ValueError("captions must contain only emit_srt and burn_in")
    if not isinstance(captions.get("emit_srt", False), bool) or not isinstance(captions.get("burn_in", False), bool):
        raise ValueError("captions.emit_srt and captions.burn_in must be boolean")

    return {
        "edit_plan_id": plan_id,
        "batch_id": plan["batch_id"],
        "output_profile": merged_profile,
        "clips": clips,
        "voice_cues": cues,
        "captions": {"emit_srt": captions.get("emit_srt", False), "burn_in": captions.get("burn_in", False)},
        "timeline_duration_sec": timeline,
    }


def _stream_duration(stream: dict[str, Any], metadata: dict[str, Any]) -> float | None:
    value = stream.get("duration", metadata.get("format", {}).get("duration"))
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _srt_timestamp(seconds: float) -> str:
    millis = max(0, int(round(seconds * 1000)))
    hours, millis = divmod(millis, 3_600_000)
    minutes, millis = divmod(millis, 60_000)
    whole_seconds, millis = divmod(millis, 1000)
    return f"{hours:02d}:{minutes:02d}:{whole_seconds:02d},{millis:03d}"


def _write_srt(path: Path, cues: list[dict[str, Any]], timeline: float) -> None:
    entries = []
    index = 0
    for cue in cues:
        text = cue.get("caption_text")
        if not isinstance(text, str) or not text.strip():
            continue
        start = cue["start_sec"]
        end = min(timeline, start + cue["duration_sec"])
        index += 1
        entries.append(f"{index}\n{_srt_timestamp(start)} --> {_srt_timestamp(end)}\n{text.strip()}\n")
    content = "\n".join(entries)
    if content:
        content += "\n"
    path.write_text(content, encoding="utf-8", newline="\n")


def _filter_available(name: str) -> bool:
    result = _run(["ffmpeg", "-hide_banner", "-filters"])
    if result.returncode:
        raise ValueError("Could not inspect FFmpeg filters: " + result.stderr.decode("utf-8", "replace").strip())
    output = (result.stdout + result.stderr).decode("utf-8", "replace")
    return any(len(parts := line.split()) > 1 and parts[1] == name for line in output.splitlines())


def assemble_video(
    project_root: str | Path,
    edit_plan_path: str | Path,
    *,
    workspace_root: str | Path | None = None,
) -> dict[str, Any]:
    root = Path(project_root).resolve(strict=True)
    workspace = Path(workspace_root or Path.cwd()).resolve(strict=True)
    plan, plan_path, plan_digest = load_edit_plan(edit_plan_path)
    if not (_within(plan_path, root) or _within(plan_path, workspace)):
        raise ValueError("Edit plan resolves outside the allowed project/workspace roots")
    validated = validate_edit_plan(plan, root, workspace_root=workspace)
    profile = validated["output_profile"]
    clips = validated["clips"]
    cues = validated["voice_cues"]
    timeline = validated["timeline_duration_sec"]
    stage = root / ".codex" / "staging" / validated["edit_plan_id"]
    if not _within(stage.resolve(), root):
        raise ValueError("Staging directory resolves outside the project root")
    stage.mkdir(parents=True, exist_ok=True)
    media_path = stage / "delivery.mp4"
    srt_path = stage / "delivery.srt"
    provenance_path = stage / "render-provenance.json"
    emit_srt = validated["captions"]["emit_srt"]
    burn_in = validated["captions"]["burn_in"]
    burn_path = srt_path if emit_srt else stage / ".delivery-burn-in.srt"
    if emit_srt or burn_in:
        _write_srt(burn_path, cues, timeline)
    if burn_in and not _filter_available("subtitles"):
        raise ValueError("This FFmpeg build does not provide the 'subtitles' filter required by captions.burn_in")

    input_paths = [item["path"] for item in clips] + [item["path"] for item in cues]
    input_digests = []
    seen_paths: set[str] = set()
    for path in input_paths:
        key = str(path)
        if key in seen_paths:
            continue
        seen_paths.add(key)
        input_digests.append({"path": key, "sha256": sha256_file(path)})

    args = [
        "ffmpeg", "-hide_banner", "-y", "-v", "error", "-nostdin",
        "-filter_complex_threads", "1", "-fflags", "+bitexact",
    ]
    for clip in clips:
        args.extend(["-i", str(clip["path"])])
    for cue in cues:
        args.extend(["-i", str(cue["path"])])

    width, height = profile["width"], profile["height"]
    fps = profile["fps"]
    filters: list[str] = []
    video_parts = []
    for index, clip in enumerate(clips):
        if profile["fit_mode"] == "pad":
            fit = f"scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black"
        else:
            fit = f"scale={width}:{height}:force_original_aspect_ratio=increase:force_divisible_by=2,crop={width}:{height}"
        filters.append(
            f"[{index}:v:0]trim=start={clip['in_sec']:.9f}:end={clip['out_sec']:.9f},"
            f"setpts=PTS-STARTPTS,{fit},setsar=1,format=yuv420p[v{index}]"
        )
        video_parts.append(f"[v{index}]")
    filters.append("".join(video_parts) + f"concat=n={len(clips)}:v=1:a=0,fps=fps={fps:.9f},"
                   f"trim=end_frame={max(1, int(round(timeline * fps)))},setpts=N/({fps:.9f}*TB)[vout]")

    audio_tracks: list[str] = []
    sample_rate = profile["audio_sample_rate"]
    if not profile["mute_source_audio"]:
        for index, clip in enumerate(clips):
            if clip["has_audio"]:
                label = f"srca{index}"
                offset_ms = int(round(sum(item["duration_sec"] for item in clips[:index]) * 1000))
                filters.append(
                    f"[{index}:a:0]atrim=start={clip['in_sec']:.9f}:duration={clip['duration_sec']:.9f},"
                    f"asetpts=PTS-STARTPTS,aresample={sample_rate},aformat=sample_fmts=fltp:channel_layouts=stereo,"
                    f"adelay={offset_ms}:all=1,apad,atrim=duration={timeline:.9f}[{label}]"
                )
                audio_tracks.append(f"[{label}]")
    for index, cue in enumerate(cues):
        input_index = len(clips) + index
        label = f"cuea{index}"
        delay_ms = int(round(cue["start_sec"] * 1000))
        filters.append(
            f"[{input_index}:a:0]atrim=duration={cue['duration_sec']:.9f},asetpts=PTS-STARTPTS,"
            f"aresample={sample_rate},aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"volume={cue['gain_db']:.6f}dB,adelay={delay_ms}:all=1,apad,"
            f"atrim=duration={timeline:.9f}[{label}]"
        )
        audio_tracks.append(f"[{label}]")
    if audio_tracks:
        filters.append("".join(audio_tracks) + f"amix=inputs={len(audio_tracks)}:duration=longest:dropout_transition=0:normalize=0,"
                       f"apad,atrim=duration={timeline:.9f},aresample={sample_rate}[aout]")
    else:
        filters.append(f"anullsrc=r={sample_rate}:cl=stereo,atrim=duration={timeline:.9f}[aout]")
    video_label = "vout"
    if burn_in:
        filters.append(f"[vout]subtitles=filename={burn_path.name}:charenc=UTF-8[vburn]")
        video_label = "vburn"

    args.extend([
        "-filter_complex", ";".join(filters), "-map", f"[{video_label}]", "-map", "[aout]",
        "-map_metadata", "-1", "-map_chapters", "-1",
        "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-threads", "1", "-pix_fmt", "yuv420p",
        "-r", f"{fps:.9f}", "-fps_mode", "cfr", "-c:a", "aac", "-b:a", "192k",
        "-ar", str(sample_rate), "-t", f"{timeline:.9f}", "-movflags", "+faststart",
        "-flags:v", "+bitexact", "-flags:a", "+bitexact",
        "-f", "mp4",
    ])
    temporary_media = stage / f".delivery-{uuid.uuid4().hex}.part.mp4"
    args.append(str(temporary_media))
    try:
        result = _run(args, cwd=stage)
        if result.returncode:
            raise ValueError("FFmpeg assembly failed: " + result.stderr.decode("utf-8", "replace").strip())
        if not temporary_media.is_file() or temporary_media.stat().st_size == 0:
            raise ValueError("FFmpeg did not produce a non-empty MP4")
        os.replace(temporary_media, media_path)
    finally:
        temporary_media.unlink(missing_ok=True)
        if burn_in and not emit_srt:
            burn_path.unlink(missing_ok=True)

    provenance = {
        "schema_version": 1,
        "edit_plan_id": validated["edit_plan_id"],
        "batch_id": validated["batch_id"],
        "edit_plan_digest": plan_digest,
        "input_files": input_digests,
        "ffmpeg_version": ffmpeg_version(),
        "expected_timeline_duration_sec": timeline,
        "frame_aligned_duration_sec": round(round(timeline * fps) / fps, 9),
        "output_profile": profile,
        "media_sha256": sha256_file(media_path),
    }
    temporary_provenance = provenance_path.with_name(f".{provenance_path.name}.{uuid.uuid4().hex}.tmp")
    temporary_provenance.write_text(json.dumps(provenance, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary_provenance, provenance_path)
    if not emit_srt:
        srt_path.unlink(missing_ok=True)
    return {
        "ok": True,
        "edit_plan_id": validated["edit_plan_id"],
        "batch_id": validated["batch_id"],
        "edit_plan_digest": plan_digest,
        "media_path": str(media_path),
        "srt_path": str(srt_path) if emit_srt else None,
        "provenance_path": str(provenance_path),
        "staging_dir": str(stage),
        "expected_timeline_duration_sec": timeline,
        "media_sha256": provenance["media_sha256"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", required=True, type=Path)
    parser.add_argument("--edit-plan", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        result = assemble_video(args.project_root, args.edit_plan)
    except Exception as error:
        print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
