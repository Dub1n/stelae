import json
from pathlib import Path

import pytest

from stelae_lib.catalog.drift_log import DriftLogError, append_drift_log


def test_repeated_drift_appends_preserve_json_records_and_retention(tmp_path: Path) -> None:
    path = tmp_path / "live_catalog_drift.log"
    path.write_text("".join(f"legacy-{index}\n" for index in range(202)), encoding="utf-8")

    append_drift_log(path, "new-first")
    append_drift_log(path, "new-second")

    entries = json.loads(path.read_text(encoding="utf-8"))
    assert entries[:-2] == [f"legacy-{index}" for index in range(4, 202)]
    assert entries[-2].endswith("new-first")
    assert entries[-1].endswith("new-second")


@pytest.mark.parametrize("original", [b'["unfinished JSON array"', b"x" * (1024 * 1024 + 1)])
def test_invalid_drift_journal_is_refused_without_changing_bytes(tmp_path: Path, original: bytes) -> None:
    path = tmp_path / "live_catalog_drift.log"
    path.write_bytes(original)

    with pytest.raises(DriftLogError):
        append_drift_log(path, "new-summary")

    assert path.read_bytes() == original


def test_oversized_append_leaves_the_existing_journal_intact(tmp_path: Path) -> None:
    path = tmp_path / "live_catalog_drift.log"
    original = b'["previous"]\n'
    path.write_bytes(original)

    with pytest.raises(DriftLogError, match="updated journal would exceed"):
        append_drift_log(path, "å" * (512 * 1024))

    assert path.read_bytes() == original
