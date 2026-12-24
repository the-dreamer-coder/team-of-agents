"""Atomic JSON/JSONL persistence, optimistic locking, blob:// store, and Tier 1 cache."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

from .schemas import assert_valid

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
BLOB_PREFIX = "blob://"


class VersionConflictError(RuntimeError):
    """Raised when optimistic locking expected_version does not match state."""

    def __init__(self, expected: int, actual: int) -> None:
        self.expected = expected
        self.actual = actual
        super().__init__(
            f"CONFLICT: expected_version={expected}, actual_version={actual}"
        )


class UnsafeArtifactURIError(ValueError):
    """Raised when an artifact URI is malformed or attempts path traversal."""


class ArtifactIntegrityError(RuntimeError):
    """Raised when a stored artifact fails its SHA-256 integrity check."""


def utc_now_iso() -> str:
    """Return current UTC timestamp in RFC 3339 format."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def now_ms() -> int:
    """Return current Unix epoch time in milliseconds."""
    return int(time.time() * 1000)


def validate_safe_id(identifier: str, label: str = "identifier") -> str:
    """Ensure run IDs and filenames cannot traverse directories."""
    if not _SAFE_ID_RE.match(identifier):
        raise ValueError(
            f"Invalid {label} '{identifier}': must match {_SAFE_ID_RE.pattern}"
        )
    return identifier


def sha256_bytes(data: bytes) -> str:
    """Return lowercase hex SHA-256 digest of bytes."""
    return hashlib.sha256(data).hexdigest()


def _fingerprint_dir(root: Path) -> str:
    """Hash every file's relative path and content, ignoring VCS and run state."""
    skip = {".git", ".toa", "__pycache__"}
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if path.is_file() and not skip.intersection(rel.parts):
            digest.update(f"{rel.as_posix()}\0{sha256_bytes(path.read_bytes())}\n".encode())
    return digest.hexdigest()


def fingerprint_inputs(
    input_refs: list[str] | None = None,
    *,
    artifact_store: "ArtifactStore | None" = None,
    base_dir: Path | None = None,
) -> dict[str, str]:
    """Compute content SHA-256 fingerprints for local files and blob:// inputs.

    Symbolic refs (not matching a file or blob:// artifact) map to "symbolic".
    Missing previously-fingerprinted files map to "missing" so caches invalidate cleanly.
    """
    fingerprints: dict[str, str] = {}
    for raw in sorted({r.strip() for r in (input_refs or []) if r.strip()}):
        if raw.startswith(BLOB_PREFIX):
            if artifact_store is not None:
                try:
                    data = artifact_store.get_bytes(raw, verify_integrity=False)
                    fingerprints[raw] = sha256_bytes(data)
                    continue
                except (FileNotFoundError, UnsafeArtifactURIError):
                    fingerprints[raw] = "missing"
                    continue
            fingerprints[raw] = "symbolic"
            continue

        candidate = Path(raw)
        if not candidate.is_absolute() and base_dir is not None:
            candidate = base_dir / candidate
        if candidate.is_dir():
            fingerprints[raw] = _fingerprint_dir(candidate)
        elif candidate.is_file():
            fingerprints[raw] = sha256_bytes(candidate.read_bytes())
        else:
            fingerprints[raw] = "symbolic"
    return fingerprints


def _fingerprints_match(
    stored: dict[str, str] | None,
    current: dict[str, str] | None,
) -> bool:
    """Return False if any previously hashed real file/blob changed or vanished."""
    if not stored:
        return True
    curr = current or {}
    for ref, old_fp in stored.items():
        if old_fp == "symbolic":
            continue
        if curr.get(ref) != old_fp:
            return False
    return True


def canonical_cache_key(
    goal: str,
    constraints: list[str] | None = None,
    input_refs: list[str] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Compute exact canonical JSON + SHA-256 key for Tier 1 cache lookup."""
    normalized_goal = " ".join(goal.strip().casefold().split())
    normalized_constraints = sorted(
        {c.strip() for c in (constraints or []) if c.strip()}
    )
    normalized_refs = sorted({r.strip() for r in (input_refs or []) if r.strip()})
    payload = {
        "goal": normalized_goal,
        "constraints": normalized_constraints,
        "input_refs": normalized_refs,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return sha256_bytes(canonical.encode("utf-8")), payload


def canonical_subtask_key(
    description: str,
    *,
    constraints: list[str] | None = None,
    input_refs: list[str] | None = None,
    evidence_refs: list[str] | None = None,
    input_fingerprints: dict[str, str] | None = None,
    dep_hashes: dict[str, str] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Compute canonical SHA-256 key for reusing an individual verified subtask."""
    normalized_desc = " ".join(description.strip().casefold().split())
    payload = {
        "description": normalized_desc,
        "constraints": sorted({c.strip() for c in (constraints or []) if c.strip()}),
        "input_refs": sorted({r.strip() for r in (input_refs or []) if r.strip()}),
        "evidence_refs": sorted({e.strip() for e in (evidence_refs or []) if e.strip()}),
        "input_fingerprints": dict(sorted((input_fingerprints or {}).items())),
        "dep_hashes": dict(sorted((dep_hashes or {}).items())),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return sha256_bytes(canonical.encode("utf-8")), payload


@contextmanager
def file_lock(lock_path: Path) -> Iterator[None]:
    """Advisory file lock with automatic release (POSIX fcntl when available)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as fh:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Atomically write bytes via temp file + fsync + replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".toa_", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def atomic_write_json(path: Path, data: Any) -> None:
    """Atomically serialize JSON to disk."""
    encoded = (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")
    atomic_write_bytes(path, encoded)


def read_json(path: Path) -> Any:
    """Read and parse a JSON file."""
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def _append_jsonl_unlocked(path: Path, record: dict[str, Any]) -> None:
    """Append one compact JSON line (caller must already hold the matching lock)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())


def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    """Append one compact JSON object line safely with flush + fsync."""
    with file_lock(path.with_suffix(path.suffix + ".lock")):
        _append_jsonl_unlocked(path, record)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Read all records from a JSONL file (empty list if missing)."""
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            stripped = line.strip()
            if stripped:
                records.append(json.loads(stripped))
    return records


def resolve_blob_path(artifacts_root: Path, uri: str) -> Path:
    """Safely resolve a blob:// URI under artifacts_root, blocking traversal."""
    if not uri.startswith(BLOB_PREFIX):
        raise UnsafeArtifactURIError(
            f"Artifact URI must start with '{BLOB_PREFIX}': {uri!r}"
        )
    rel = uri[len(BLOB_PREFIX) :]
    if not rel or "\x00" in rel or "\\" in rel or rel.startswith("/"):
        raise UnsafeArtifactURIError(f"Unsafe or empty blob URI: {uri!r}")

    parts = rel.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise UnsafeArtifactURIError(f"Invalid path segment in blob URI: {uri!r}")

    root_resolved = artifacts_root.resolve()
    target = (root_resolved / rel).resolve()
    try:
        target.relative_to(root_resolved)
    except ValueError as exc:
        raise UnsafeArtifactURIError(
            f"Blob URI escapes artifacts root: {uri!r}"
        ) from exc
    return target


class ArtifactStore:
    """Run-scoped path-safe blob:// store with SHA-256 integrity verification."""

    def __init__(self, run_dir: Path) -> None:
        self.artifacts_root = run_dir / "artifacts"
        self.index_path = run_dir / "artifacts_index.json"
        self.lock_path = run_dir / ".artifacts.lock"

    def _load_index(self) -> dict[str, dict[str, Any]]:
        if not self.index_path.exists():
            return {}
        return read_json(self.index_path)

    def put_bytes(self, uri: str, content: bytes) -> dict[str, Any]:
        target = resolve_blob_path(self.artifacts_root, uri)
        digest = sha256_bytes(content)
        with file_lock(self.lock_path):
            atomic_write_bytes(target, content)
            index = self._load_index()
            entry = {
                "uri": uri,
                "sha256": digest,
                "size_bytes": len(content),
                "stored_at": utc_now_iso(),
            }
            index[uri] = entry
            atomic_write_json(self.index_path, index)
        return entry

    def put_text(self, uri: str, text: str) -> dict[str, Any]:
        return self.put_bytes(uri, text.encode("utf-8"))

    def get_bytes(self, uri: str, verify_integrity: bool = True) -> bytes:
        target = resolve_blob_path(self.artifacts_root, uri)
        if not target.exists():
            raise FileNotFoundError(f"Artifact not found for URI: {uri}")
        data = target.read_bytes()
        if verify_integrity:
            index = self._load_index()
            meta = index.get(uri)
            if meta is None:
                raise ArtifactIntegrityError(
                    f"Missing integrity index entry for URI: {uri}"
                )
            actual = sha256_bytes(data)
            if actual != meta["sha256"]:
                raise ArtifactIntegrityError(
                    f"SHA-256 mismatch for {uri}: expected {meta['sha256']}, got {actual}"
                )
        return data

    def get_text(self, uri: str, verify_integrity: bool = True) -> str:
        return self.get_bytes(uri, verify_integrity=verify_integrity).decode("utf-8")


class Tier1Cache:
    """Shared exact-match SHA-256 cache with TTL expiry and file-change detection."""

    def __init__(self, state_root: Path) -> None:
        self.cache_dir = state_root / "cache"

    def _entry_path(self, cache_key: str) -> Path:
        return self.cache_dir / f"{cache_key}.json"

    def get(
        self,
        goal: str,
        constraints: list[str] | None = None,
        input_refs: list[str] | None = None,
        *,
        input_fingerprints: dict[str, str] | None = None,
        current_time_ms: int | None = None,
    ) -> dict[str, Any] | None:
        key, _ = canonical_cache_key(goal, constraints, input_refs)
        path = self._entry_path(key)
        if not path.exists():
            return None
        entry = read_json(path)
        expires_at = entry.get("expires_at_ms")
        ts = current_time_ms if current_time_ms is not None else now_ms()
        if expires_at is not None and ts >= int(expires_at):
            return None
        stored_fp = entry.get("input_fingerprints")
        if stored_fp:
            current_fp = (
                input_fingerprints
                if input_fingerprints is not None
                else fingerprint_inputs(input_refs)
            )
            if not _fingerprints_match(stored_fp, current_fp):
                return None
        return entry

    def put(
        self,
        goal: str,
        result: Any,
        *,
        constraints: list[str] | None = None,
        input_refs: list[str] | None = None,
        input_fingerprints: dict[str, str] | None = None,
        ttl_ms: int | None = None,
        source_run_id: str | None = None,
        current_time_ms: int | None = None,
    ) -> dict[str, Any]:
        key, normalized = canonical_cache_key(goal, constraints, input_refs)
        ts = current_time_ms if current_time_ms is not None else now_ms()
        fps = (
            input_fingerprints
            if input_fingerprints is not None
            else fingerprint_inputs(input_refs)
        )
        entry = {
            "cache_key": key,
            "normalized_request": normalized,
            "input_fingerprints": fps,
            "result": result,
            "source_run_id": source_run_id,
            "stored_at": utc_now_iso(),
            "stored_at_ms": ts,
            "expires_at_ms": (ts + ttl_ms) if ttl_ms is not None else None,
        }
        atomic_write_json(self._entry_path(key), entry)
        return entry


class SubtaskCache:
    """Partial cache storing verified individual subtask artifacts for reuse."""

    def __init__(self, state_root: Path) -> None:
        self.cache_dir = state_root / "subtask_cache"

    def _meta_path(self, key: str) -> Path:
        return self.cache_dir / f"{key}.json"

    def _blob_path(self, key: str) -> Path:
        return self.cache_dir / f"{key}.blob"

    def get(
        self,
        description: str,
        *,
        constraints: list[str] | None = None,
        input_refs: list[str] | None = None,
        evidence_refs: list[str] | None = None,
        input_fingerprints: dict[str, str] | None = None,
        dep_hashes: dict[str, str] | None = None,
        current_time_ms: int | None = None,
    ) -> tuple[dict[str, Any], bytes] | None:
        key, _ = canonical_subtask_key(
            description,
            constraints=constraints,
            input_refs=input_refs,
            evidence_refs=evidence_refs,
            input_fingerprints=input_fingerprints,
            dep_hashes=dep_hashes,
        )
        meta_path = self._meta_path(key)
        blob_path = self._blob_path(key)
        if not meta_path.exists() or not blob_path.exists():
            return None
        meta = read_json(meta_path)
        expires_at = meta.get("expires_at_ms")
        ts = current_time_ms if current_time_ms is not None else now_ms()
        if expires_at is not None and ts >= int(expires_at):
            return None
        data = blob_path.read_bytes()
        if sha256_bytes(data) != meta.get("sha256"):
            return None
        if not _fingerprints_match(meta.get("input_fingerprints"), input_fingerprints):
            return None
        return meta, data

    def put(
        self,
        description: str,
        content: bytes,
        *,
        constraints: list[str] | None = None,
        input_refs: list[str] | None = None,
        evidence_refs: list[str] | None = None,
        input_fingerprints: dict[str, str] | None = None,
        dep_hashes: dict[str, str] | None = None,
        score: float = 1.0,
        estimated_tokens_saved: int = 0,
        artifact_suffix: str = ".out",
        ttl_ms: int | None = None,
        source_run_id: str | None = None,
        source_task_id: str | None = None,
        current_time_ms: int | None = None,
    ) -> dict[str, Any]:
        key, normalized = canonical_subtask_key(
            description,
            constraints=constraints,
            input_refs=input_refs,
            evidence_refs=evidence_refs,
            input_fingerprints=input_fingerprints,
            dep_hashes=dep_hashes,
        )
        ts = current_time_ms if current_time_ms is not None else now_ms()
        digest = sha256_bytes(content)
        meta = {
            "subtask_key": key,
            "normalized_task": normalized,
            "input_fingerprints": dict(sorted((input_fingerprints or {}).items())),
            "dep_hashes": dict(sorted((dep_hashes or {}).items())),
            "sha256": digest,
            "size_bytes": len(content),
            "artifact_suffix": artifact_suffix,
            "score": score,
            "estimated_tokens_saved": int(estimated_tokens_saved),
            "source_run_id": source_run_id,
            "source_task_id": source_task_id,
            "stored_at": utc_now_iso(),
            "stored_at_ms": ts,
            "expires_at_ms": (ts + ttl_ms) if ttl_ms is not None else None,
        }
        atomic_write_bytes(self._blob_path(key), content)
        atomic_write_json(self._meta_path(key), meta)
        return meta


class RunStore:
    """Manages state, envelopes, append-only events, artifacts, and DLQ for one run."""

    def __init__(self, state_root: Path, correlation_id: str) -> None:
        validate_safe_id(correlation_id, "correlation_id")
        self.state_root = state_root
        self.correlation_id = correlation_id
        self.run_dir = state_root / "runs" / correlation_id
        self.state_path = self.run_dir / "state.json"
        self.state_lock_path = self.run_dir / ".state.lock"
        self.events_path = self.run_dir / "events.jsonl"
        self.messages_path = self.run_dir / "messages.jsonl"
        self.dlq_path = self.run_dir / "dlq.jsonl"
        self.artifacts = ArtifactStore(self.run_dir)
        self.cache = Tier1Cache(state_root)
        self.subtask_cache = SubtaskCache(state_root)

    def exists(self) -> bool:
        return self.state_path.exists()

    def load_state(self) -> dict[str, Any]:
        if not self.state_path.exists():
            raise FileNotFoundError(f"Run '{self.correlation_id}' not found")
        return read_json(self.state_path)

    def assert_version(self, expected_version: int | None) -> None:
        """Raise VersionConflictError early before appending audit logs or DLQ entries."""
        if expected_version is None or not self.state_path.exists():
            return
        with file_lock(self.state_lock_path):
            current = read_json(self.state_path)
            actual = int(current.get("version", 0))
            if actual != expected_version:
                raise VersionConflictError(expected_version, actual)

    def save_state(
        self, state: dict[str, Any], *, expected_version: int | None = None
    ) -> dict[str, Any]:
        with file_lock(self.state_lock_path):
            if expected_version is not None and self.state_path.exists():
                current = read_json(self.state_path)
                actual = int(current.get("version", 0))
                if actual != expected_version:
                    raise VersionConflictError(expected_version, actual)
                state["version"] = actual + 1
            elif self.state_path.exists():
                current = read_json(self.state_path)
                state["version"] = int(current.get("version", 0)) + 1
            else:
                state["version"] = int(state.get("version", 0))
            state["updated_at"] = utc_now_iso()
            atomic_write_json(self.state_path, state)
        return state

    def append_event(
        self,
        event_type: str,
        actor: str,
        data: dict[str, Any] | None = None,
        *,
        task_id: str | None = None,
        causation_id: str | None = None,
        event_id: str | None = None,
    ) -> dict[str, Any]:
        with file_lock(self.events_path.with_suffix(self.events_path.suffix + ".lock")):
            events = read_jsonl(self.events_path)
            record = {
                "event_id": event_id or f"evt_{len(events) + 1:04d}",
                "correlation_id": self.correlation_id,
                "event_type": event_type,
                "task_id": task_id,
                "timestamp": utc_now_iso(),
                "actor": actor,
                "causation_id": causation_id,
                "data": data or {},
            }
            assert_valid("event", record)
            _append_jsonl_unlocked(self.events_path, record)
        return record

    def append_message(
        self,
        *,
        sender: str,
        recipient: str,
        msg_type: str,
        payload: dict[str, Any],
        idempotency_key: str,
        expected_version: int,
        causation_id: str | None = None,
        ttl_ms: int = 30000,
        dedupe_idempotency: bool = True,
    ) -> dict[str, Any]:
        with file_lock(self.messages_path.with_suffix(self.messages_path.suffix + ".lock")):
            messages = read_jsonl(self.messages_path)
            if dedupe_idempotency:
                for existing in messages:
                    if existing.get("idempotency_key") == idempotency_key:
                        return existing
            envelope = {
                "protocol_version": "1.0",
                "message_id": f"msg_{len(messages) + 1:04d}",
                "correlation_id": self.correlation_id,
                "causation_id": causation_id,
                "sender": sender,
                "recipient": recipient,
                "type": msg_type,
                "timestamp": utc_now_iso(),
                "ttl_ms": ttl_ms,
                "idempotency_key": idempotency_key,
                "expected_version": expected_version,
                "payload": payload,
            }
            assert_valid("envelope", envelope)
            _append_jsonl_unlocked(self.messages_path, envelope)
        return envelope

    def causation_trace(self, message_id: str | None) -> list[dict[str, Any]]:
        """Walk causation_id links backwards to assemble full message trace."""
        if not message_id:
            return []
        by_id = {m["message_id"]: m for m in read_jsonl(self.messages_path)}
        trace: list[dict[str, Any]] = []
        seen: set[str] = set()
        curr: str | None = message_id
        while curr and curr not in seen and curr in by_id:
            seen.add(curr)
            msg = by_id[curr]
            trace.append(msg)
            curr = msg.get("causation_id")
        trace.reverse()
        return trace

    def append_dlq(
        self,
        *,
        task_id: str | None,
        agent_id: str,
        error_frame: dict[str, Any],
        last_message_id: str | None,
        reason: str,
    ) -> dict[str, Any]:
        trace = self.causation_trace(last_message_id)
        with file_lock(self.dlq_path.with_suffix(self.dlq_path.suffix + ".lock")):
            existing = read_jsonl(self.dlq_path)
            entry = {
                "dlq_id": f"dlq_{len(existing) + 1:04d}",
                "correlation_id": self.correlation_id,
                "timestamp": utc_now_iso(),
                "task_id": task_id,
                "agent_id": agent_id,
                "reason": reason,
                "error_frame": error_frame,
                "causation_trace": trace,
            }
            _append_jsonl_unlocked(self.dlq_path, entry)
        return entry
