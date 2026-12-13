#!/usr/bin/env python3
"""Durable, cross-platform helpers for voice workflow state."""
from __future__ import annotations

import hashlib
import errno
import json
import os
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


@contextmanager
def os_lock(path: Path) -> Iterator[None]:
    """Lock a persistent sibling lock file; the OS releases it on process exit."""
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = path.open("a+b", buffering=0)
    acquired = False
    try:
        if os.name == "nt":
            import msvcrt

            stream.seek(0, os.SEEK_END)
            if stream.tell() == 0:
                stream.write(b"\0")
                stream.flush()
            stream.seek(0)
            while True:
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError as error:
                    if error.errno not in {errno.EACCES, errno.EDEADLK, errno.EAGAIN}:
                        raise
                    time.sleep(0.1)
        else:
            import fcntl

            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        acquired = True
        yield
    finally:
        try:
            if acquired and os.name == "nt":
                import msvcrt

                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            elif acquired:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        finally:
            stream.close()


def lock_path(path: Path) -> Path:
    return path.with_suffix(path.suffix + ".lock")


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _fsync_directory(directory: Path) -> None:
    if os.name == "nt":
        return
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _atomic_replace_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        load_json(temporary)
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def write_json(path: Path, data: Any) -> None:
    """Atomically write JSON under the same OS lock used for mutations."""
    with os_lock(lock_path(path)):
        current_epoch = 0
        if path.exists():
            try:
                current = load_json(path)
                if isinstance(current, dict):
                    current_epoch = int(current.get("state_epoch", 0))
            except (OSError, ValueError, TypeError):
                current_epoch = 0
        if isinstance(data, dict):
            data = dict(data)
            data["state_epoch"] = max(int(data.get("state_epoch", 0)), current_epoch + int(path.exists()))
        _atomic_replace_json(path, data)


def atomic_write_json(path: Path, data: Any) -> None:
    """Atomically write a non-checkpoint JSON document under its OS lock."""
    with os_lock(lock_path(path)):
        _atomic_replace_json(path, data)


def mutate_document_json(path: Path, action: Callable[[Any], Any]) -> Any:
    """Lock and atomically transform a JSON document; dict checkpoints get an epoch."""
    with os_lock(lock_path(path)):
        data = load_json(path)
        result = action(data)
        if isinstance(data, dict):
            data["state_epoch"] = int(data.get("state_epoch", 0)) + 1
        _atomic_replace_json(path, data)
        return result


def mutate_json(path: Path, action: Callable[[dict[str, Any]], Any]) -> Any:
    """Lock, mutate, increment the checkpoint epoch, and atomically commit."""
    def require_object(data: Any) -> Any:
        if not isinstance(data, dict):
            raise ValueError(f"Workflow checkpoint must be a JSON object: {path}")
        return action(data)
    return mutate_document_json(path, require_object)


def submit_journal_path(project_root: Path) -> Path:
    path = project_root
    if path.name == "submit-intents.jsonl":
        return path
    return path.resolve() / ".codex" / "submit-intents.jsonl"


def _quarantine_torn_tail_locked(path: Path) -> str | None:
    if not path.exists():
        return None
    content = path.read_bytes()
    if not content or content.endswith(b"\n"):
        return None
    lines = content.splitlines(keepends=True)
    torn = lines[-1]
    quarantine = path.with_name(f"{path.name}.{uuid.uuid4().hex}.quarantine")
    with quarantine.open("xb") as stream:
        stream.write(torn)
        stream.flush()
        os.fsync(stream.fileno())
    _rewrite_journal(path, b"".join(lines[:-1]))
    return str(quarantine)


def _append_journal(path: Path, event: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    with os_lock(lock_path(path)):
        _quarantine_torn_tail_locked(path)
        with path.open("ab") as stream:
            stream.write(line)
            stream.flush()
            os.fsync(stream.fileno())
        _fsync_directory(path.parent)


def record_submit_intent(
    project_root: Path,
    *,
    stage: str,
    task_id: str | None = None,
    lease_id: str | None = None,
    input_revision: str | None = None,
    artifact_digest: str | None = None,
    batch_limit: int | None = None,
    intent_id: str | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Durably journal a paid-submit intent before any network submission."""
    event = {
        "event": "intent",
        "intent_id": intent_id or uuid.uuid4().hex,
        "stage": stage,
        "task_id": task_id,
        "lease_id": lease_id,
        "input_revision": input_revision,
        "artifact_digest": artifact_digest,
        "batch_limit": batch_limit,
        "details": details or {},
        "recorded_at": now(),
    }
    _append_journal(submit_journal_path(project_root), event)
    return event


def record_submit_outcome(
    project_root: Path,
    intent_id: str,
    outcome: str,
    *,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not outcome.strip():
        raise ValueError("Submit outcome must not be empty")
    replay = replay_submit_journal(project_root)
    if not any(item.get("intent_id") == intent_id for item in replay["intents"]):
        raise ValueError(f"Submit outcome has no recorded intent: {intent_id}")
    if any(item.get("intent_id") == intent_id for item in replay["outcomes"]):
        raise ValueError(f"Submit intent already has an outcome: {intent_id}")
    event = {
        "event": "outcome",
        "intent_id": intent_id,
        "outcome": outcome,
        "details": details or {},
        "recorded_at": now(),
    }
    _append_journal(submit_journal_path(project_root), event)
    return event


def _rewrite_journal(path: Path, content: bytes) -> None:
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def replay_submit_journal(project_root: Path) -> dict[str, Any]:
    """Replay intent/outcome records and quarantine an interrupted final line."""
    path = submit_journal_path(project_root)
    if not path.exists():
        return {"intents": [], "outcomes": [], "needs_reconciliation": [], "quarantined": None}
    with os_lock(lock_path(path)):
        content = path.read_bytes()
        quarantined = _quarantine_torn_tail_locked(path)
        if quarantined:
            content = path.read_bytes()

        intents: dict[str, dict[str, Any]] = {}
        outcomes: list[dict[str, Any]] = []
        for index, raw_line in enumerate(content.splitlines(), 1):
            try:
                event = json.loads(raw_line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise ValueError(f"Corrupt submit journal prefix at line {index}: {error}") from error
            if not isinstance(event, dict):
                raise ValueError(f"Corrupt submit journal prefix at line {index}: expected object")
            event_type = event.get("event")
            intent_id = event.get("intent_id")
            if event_type == "intent" and isinstance(intent_id, str) and intent_id:
                if intent_id in intents:
                    raise ValueError(f"Corrupt submit journal prefix at line {index}: duplicate intent {intent_id}")
                intents[intent_id] = event
            elif event_type == "outcome" and isinstance(intent_id, str) and intent_id:
                if intent_id not in intents:
                    raise ValueError(f"Corrupt submit journal prefix at line {index}: outcome has no intent {intent_id}")
                outcomes.append(event)
            else:
                raise ValueError(f"Corrupt submit journal prefix at line {index}: invalid record")
        completed = {event["intent_id"] for event in outcomes}
        return {
            "intents": list(intents.values()),
            "outcomes": outcomes,
            "needs_reconciliation": [event for key, event in intents.items() if key not in completed],
            "quarantined": quarantined,
        }


def reconcile_intent(
    project_root: Path,
    intent_id: str,
    outcome: str,
    *,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    replay = replay_submit_journal(project_root)
    if not any(item.get("intent_id") == intent_id for item in replay["needs_reconciliation"]):
        raise ValueError(f"Submit intent is not awaiting reconciliation: {intent_id}")
    return record_submit_outcome(
        project_root,
        intent_id,
        outcome,
        details={"reconciled": True, **(details or {})},
    )


def routing_profile(
    project_root: Path,
    allowlisted_roles: tuple[str, ...],
    *,
    forbid_high: bool = True,
) -> tuple[dict[str, dict[str, str]], str]:
    """Load a small role-to-model override map and identify its content revision."""
    path = project_root.resolve() / ".codex" / "routing_profile.json"
    if not path.exists():
        return {}, "default"
    raw = path.read_bytes()
    try:
        profile = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"Invalid routing_profile.json: {error}") from error
    if not isinstance(profile, dict):
        raise ValueError("routing_profile.json must map role names to model contracts")
    clean: dict[str, dict[str, str]] = {}
    for role, override in profile.items():
        if role not in allowlisted_roles:
            raise ValueError(f"routing_profile.json contains an unknown role: {role}")
        if not isinstance(override, dict) or set(override) != {"model", "reasoning_effort"}:
            raise ValueError(f"Invalid routing override for role: {role}")
        model = override.get("model")
        effort = override.get("reasoning_effort")
        if not isinstance(model, str) or not model.strip() or effort not in {"low", "medium", "high"}:
            raise ValueError(f"Invalid model or reasoning_effort for role: {role}")
        if forbid_high and effort == "high":
            raise ValueError("routing_profile.json cannot enable automatic high reasoning")
        if model == "gpt-5.6-sol" and effort != "medium":
            raise ValueError("gpt-5.6-sol routing must use medium reasoning")
        clean[role] = {"model": model, "reasoning_effort": effort}
    return clean, hashlib.sha256(raw).hexdigest()
