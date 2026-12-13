#!/usr/bin/env python3
"""Probe and decode-check a staged video delivery against its edit plan."""
from __future__ import annotations

import argparse
import json
import math
import os
import struct
import subprocess
import sys
import tempfile
import wave
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True

from assemble_video import (
    _probe,
    _run,
    ffmpeg_version,
    load_edit_plan,
    sha256_file,
    validate_edit_plan,
)


def _rate(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        if "/" in value:
            numerator, denominator = value.split("/", 1)
            result = float(numerator) / float(denominator)
        else:
            result = float(value)
    except (ValueError, ZeroDivisionError):
        return None
    return result if math.isfinite(result) and result > 0 else None


def _check(name: str, passed: bool, detail: str, *, measured: Any = None) -> dict[str, Any]:
    item: dict[str, Any] = {"name": name, "passed": bool(passed), "detail": detail}
    if measured is not None:
        item["measured"] = measured
    return item


def _audio_rms(path: Path, stage: Path) -> tuple[float, str | None]:
    descriptor, temporary_name = tempfile.mkstemp(prefix=".qc-audio-", suffix=".wav", dir=stage)
    os.close(descriptor)
    wav_path = Path(temporary_name)
    try:
        result = _run([
            "ffmpeg", "-hide_banner", "-nostdin", "-y", "-v", "error", "-i", str(path),
            "-vn", "-ac", "1", "-ar", "8000", "-c:a", "pcm_s16le", str(wav_path),
        ])
        if result.returncode:
            return 0.0, result.stderr.decode("utf-8", "replace").strip() or "FFmpeg could not decode the audio stream"
        with wave.open(str(wav_path), "rb") as stream:
            sample_width = stream.getsampwidth()
            if sample_width != 2:
                return 0.0, f"Expected 16-bit PCM, got {sample_width * 8}-bit PCM"
            total = 0
            sum_squares = 0
            while True:
                raw = stream.readframes(65536)
                if not raw:
                    break
                sample_count = len(raw) // 2
                values = struct.unpack("<" + "h" * sample_count, raw[:sample_count * 2])
                total += sample_count
                sum_squares += sum(value * value for value in values)
        rms = math.sqrt(sum_squares / total) if total else 0.0
        return rms, None
    except (OSError, wave.Error, struct.error) as error:
        return 0.0, str(error)
    finally:
        wav_path.unlink(missing_ok=True)


def run_delivery_qc(
    project_root: str | Path,
    edit_plan_path: str | Path,
    media_path: str | Path | None = None,
    *,
    duration_tolerance_sec: float | None = None,
) -> dict[str, Any]:
    root = Path(project_root).resolve(strict=True)
    plan, plan_path, plan_digest = load_edit_plan(edit_plan_path)
    plan_errors: list[str] = []
    validated: dict[str, Any] | None = None
    try:
        validated = validate_edit_plan(plan, root)
    except Exception as error:
        plan_errors.append(str(error))
    edit_plan_id = plan.get("edit_plan_id") if isinstance(plan, dict) else None
    if media_path is None:
        if not isinstance(edit_plan_id, str):
            raise ValueError("Cannot infer staged media path without edit_plan_id")
        media = root / ".codex" / "staging" / edit_plan_id / "delivery.mp4"
    else:
        media = Path(media_path).expanduser()
        if not media.is_absolute():
            media = root / media
    media = media.resolve()
    stage = media.parent
    report_path = stage / "delivery-qc-report.json"
    checks: list[dict[str, Any]] = []
    measured: dict[str, Any] = {}

    checks.append(_check("edit_plan_valid", not plan_errors, "; ".join(plan_errors) if plan_errors else "Edit plan structure, paths, and cue bounds are valid"))
    media_exists = media.is_file()
    checks.append(_check("media_exists", media_exists, str(media) if media_exists else f"Rendered MP4 is missing: {media}"))
    media_digest = sha256_file(media) if media_exists else None
    measured["media_path"] = str(media)
    measured["media_size_bytes"] = media.stat().st_size if media_exists else None
    measured["media_duration_sec"] = None
    measured["video"] = None
    measured["audio"] = None
    measured["voice_cue_count"] = len(validated["voice_cues"]) if validated else None

    target_profile = validated["output_profile"] if validated else None
    expected_duration = validated["timeline_duration_sec"] if validated else None
    measured["expected_timeline_duration_sec"] = expected_duration
    measured["target_profile"] = target_profile
    try:
        version = ffmpeg_version()
    except Exception as error:
        version = f"unavailable: {error}"
        checks.append(_check("ffmpeg_available", False, str(error)))
    else:
        checks.append(_check("ffmpeg_available", True, version))

    metadata: dict[str, Any] | None = None
    if media_exists:
        try:
            metadata = _probe(media)
        except Exception as error:
            checks.append(_check("ffprobe", False, str(error)))
        else:
            checks.append(_check("ffprobe", True, "ffprobe returned media metadata"))
    else:
        checks.append(_check("ffprobe", False, "Media file does not exist"))

    decode_ok = False
    decode_detail = "Media file does not exist"
    if media_exists:
        try:
            result = _run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-i", str(media), "-f", "null", "-"])
            decode_detail = result.stderr.decode("utf-8", "replace").strip()
            decode_ok = result.returncode == 0 and not decode_detail
            if not decode_detail:
                decode_detail = "Full FFmpeg decode completed without errors" if decode_ok else f"FFmpeg decode exited with {result.returncode}"
        except Exception as error:
            decode_detail = str(error)
        checks.append(_check("decode_clean", decode_ok, decode_detail))
    else:
        checks.append(_check("decode_clean", False, decode_detail))

    video: dict[str, Any] | None = None
    audio: dict[str, Any] | None = None
    duration: float | None = None
    if metadata:
        streams = metadata.get("streams", [])
        videos = [item for item in streams if item.get("codec_type") == "video"]
        audios = [item for item in streams if item.get("codec_type") == "audio"]
        video = videos[0] if videos else None
        audio = audios[0] if audios else None
        measured["video"] = video
        measured["audio"] = audio
        try:
            duration = float(metadata.get("format", {}).get("duration"))
            if not math.isfinite(duration):
                duration = None
        except (TypeError, ValueError):
            duration = None
        measured["media_duration_sec"] = duration
        checks.append(_check("video_stream_present", video is not None, "Video stream present" if video else "No video stream"))
        checks.append(_check("audio_stream_present", audio is not None, "Audio stream present" if audio else "No audio stream"))
        if target_profile:
            checks.append(_check("video_codec_h264", bool(video and video.get("codec_name") == "h264"), f"Expected h264; got {video.get('codec_name') if video else None}"))
            checks.append(_check("audio_codec_aac", bool(audio and audio.get("codec_name") == "aac"), f"Expected aac; got {audio.get('codec_name') if audio else None}"))
            checks.append(_check("pixel_format_yuv420p", bool(video and video.get("pix_fmt") == "yuv420p"), f"Expected yuv420p; got {video.get('pix_fmt') if video else None}"))
            dimensions_ok = bool(video and video.get("width") == target_profile["width"] and video.get("height") == target_profile["height"])
            checks.append(_check("dimensions", dimensions_ok, f"Expected {target_profile['width']}x{target_profile['height']}; got {video.get('width')}x{video.get('height')}" if video else "Video stream missing"))
            measured_fps = _rate((video or {}).get("avg_frame_rate")) or _rate((video or {}).get("r_frame_rate"))
            measured["fps"] = measured_fps
            fps_ok = measured_fps is not None and abs(measured_fps - target_profile["fps"]) <= 0.1
            checks.append(_check("frame_rate", fps_ok, f"Expected {target_profile['fps']} fps within 0.1; got {measured_fps}"))
            tolerance = duration_tolerance_sec if duration_tolerance_sec is not None else 1.0 / target_profile["fps"] + 0.02
            if not math.isfinite(tolerance) or tolerance < 0:
                raise ValueError("duration_tolerance_sec must be a finite non-negative number")
            duration_ok = duration is not None and expected_duration is not None and abs(duration - expected_duration) <= tolerance
            checks.append(_check("duration", duration_ok, f"Expected {expected_duration:.6f}s ± {tolerance:.6f}s; got {duration}", measured={"expected_sec": expected_duration, "actual_sec": duration, "tolerance_sec": tolerance}))
            if validated:
                bounds = [
                    cue["start_sec"] + cue["duration_sec"] <= expected_duration + 1e-9
                    and duration is not None
                    and cue["start_sec"] + cue["duration_sec"] <= duration + tolerance
                    for cue in validated["voice_cues"]
                ]
                checks.append(_check("voice_cue_bounds", all(bounds), "All voice cues fit inside the edit and rendered timeline" if all(bounds) else "A voice cue extends beyond the edit or rendered timeline", measured=bounds))
                if validated["voice_cues"]:
                    if media_exists and stage.is_dir():
                        rms, rms_error = _audio_rms(media, stage)
                    else:
                        rms, rms_error = 0.0, "No media or staging directory for PCM inspection"
                    measured["audio_rms_pcm16"] = rms
                    audible = rms > 20 and rms_error is None
                    checks.append(_check("voice_audio_non_silent", audible, rms_error or f"PCM RMS {rms:.2f}; expected greater than 20", measured=rms))

    try:
        ffmpeg_version_text = version
    except UnboundLocalError:
        ffmpeg_version_text = "unavailable"
    report = {
        "schema_version": 1,
        "edit_plan_id": edit_plan_id,
        "edit_plan_digest": plan_digest,
        "edit_plan_path": str(plan_path),
        "media_path": str(media),
        "media_sha256": media_digest,
        "ffmpeg_version": ffmpeg_version_text,
        "qc_passed": all(item["passed"] for item in checks),
        "checks": checks,
        "measured": measured,
    }
    report_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = report_path.with_name(f".{report_path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, report_path)
    report["report_path"] = str(report_path)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", required=True, type=Path)
    parser.add_argument("--edit-plan", required=True, type=Path)
    parser.add_argument("--media", type=Path)
    parser.add_argument("--duration-tolerance-sec", type=float)
    args = parser.parse_args(argv)
    try:
        report = run_delivery_qc(args.project_root, args.edit_plan, args.media, duration_tolerance_sec=args.duration_tolerance_sec)
    except Exception as error:
        print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False))
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["qc_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
