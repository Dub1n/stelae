from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Final

DEFAULT_DRIFT_LOG_MAX: Final = int(os.getenv("STELAE_DRIFT_LOG_MAX", "200"))
MAX_DRIFT_LOG_BYTES: Final = 1_048_576


@dataclass(frozen=True, slots=True)
class DriftLogError(RuntimeError):
    """Raised when the journal cannot be updated without losing data."""

    path: Path
    reason: str

    def __str__(self) -> str:
        return f"Refusing to append drift log {self.path}: {self.reason}; original file left unchanged"


def _existing_records(path: Path) -> list[str]:
    if not path.exists():
        return []
    if path.stat().st_size > MAX_DRIFT_LOG_BYTES:
        raise DriftLogError(path, f"file exceeds {MAX_DRIFT_LOG_BYTES} bytes")
    with path.open("rb") as drift_log:
        raw = drift_log.read(MAX_DRIFT_LOG_BYTES + 1)
    if len(raw) > MAX_DRIFT_LOG_BYTES:
        raise DriftLogError(path, f"file exceeds {MAX_DRIFT_LOG_BYTES} bytes")
    try:
        content = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DriftLogError(path, "invalid UTF-8") from exc
    if not content.lstrip().startswith(("[", "{")):
        return [line for line in content.splitlines() if line.strip()]
    try:
        records = json.loads(content)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise DriftLogError(path, "malformed JSON") from exc
    if not isinstance(records, list) or any(not isinstance(record, str) for record in records):
        raise DriftLogError(path, "expected a JSON array of strings")
    return records


def append_drift_log(path: Path, summary: str) -> None:
    """Append one record without re-encoding the journal as a record."""
    timestamp = datetime.now(timezone.utc).isoformat()
    records = [*_existing_records(path), f"{timestamp} {summary}"]
    if DEFAULT_DRIFT_LOG_MAX:
        records = records[-DEFAULT_DRIFT_LOG_MAX:]
    encoded = (json.dumps(records, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    if len(encoded) > MAX_DRIFT_LOG_BYTES:
        raise DriftLogError(path, f"updated journal would exceed {MAX_DRIFT_LOG_BYTES} bytes")
    path.write_bytes(encoded)
