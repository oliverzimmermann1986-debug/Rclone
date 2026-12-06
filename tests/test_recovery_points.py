from __future__ import annotations

import hashlib
import json
from pathlib import Path

from app import recovery_points
from app.recovery_points import browse_point, compare_points, list_points, point_target


def _fixture(tmp_path: Path) -> tuple[dict, dict, Path]:
    current = tmp_path / "current"
    versions = tmp_path / "versions"
    old = versions / "2026-08-20T03-00-00"
    newer = versions / "2026-08-27T03-00-00"
    for directory in (current, old, newer):
        directory.mkdir(parents=True)
    (old / "kept.txt").write_text("old", encoding="utf-8")
    (old / "removed.txt").write_text("gone", encoding="utf-8")
    (newer / "kept.txt").write_text("newer", encoding="utf-8")
    (current / "kept.txt").write_text("current-value", encoding="utf-8")
    (current / "added.txt").write_text("new", encoding="utf-8")
    pair = {
        "id": "documents",
        "name": "Dokumente",
        "direction": "pull",
        "local": str(current),
        "remote": "cloud:/Dokumente",
        "backup_dir": str(versions / "{date}"),
    }
    return (
        {
            "backup": {"timezone": "Europe/Berlin"},
            "paths": {"data_dir": str(tmp_path / "data")},
        },
        pair,
        versions,
    )


def test_lists_and_resolves_version_points(tmp_path: Path):
    config, pair, versions = _fixture(tmp_path)

    points = list_points(config, pair)

    assert [item["id"] for item in points] == [
        "current",
        "2026-08-27T03-00-00",
        "2026-08-20T03-00-00",
    ]
    assert points[-1]["label"] == "20.08.2026 · 03:00"
    assert point_target(config, pair, "2026-08-20T03-00-00") == str(
        versions / "2026-08-20T03-00-00"
    )


def test_browse_and_diff_historical_point(tmp_path: Path):
    config, pair, _versions = _fixture(tmp_path)

    listing = browse_point(config, pair, "2026-08-20T03-00-00", "")
    comparison = compare_points(config, pair, "2026-08-20T03-00-00", "current")

    assert {item["name"] for item in listing["items"]} == {"kept.txt", "removed.txt"}
    assert comparison["counts"] == {"added": 1, "removed": 1, "changed": 1}
    assert comparison["changed"][0]["path"] == "kept.txt"


def test_search_reads_current_and_archived_cloud_files_and_reports_page_limits(
    tmp_path: Path, monkeypatch
):
    config, pair, _ = _fixture(tmp_path)
    pair.update(direction="push", backup_dir="cloud:/versions/{date}")
    monkeypatch.setattr(recovery_points, "SEARCH_POINT_LIMIT", 1)
    monkeypatch.setattr(recovery_points, "SEARCH_FILE_LIMIT", 3)
    calls = []

    def chunks(command, *, deadline):
        assert deadline > recovery_points.time.monotonic()
        calls.append(command[-1])
        if command[1] == "lsf":
            yield b"2026-08-20T03-00-00/\n"
        elif command[-1] == "cloud:/Dokumente":
            assert "--recursive" in command and "--files-only" in command
            yield json.dumps(
                [
                    {"Path": "Unterordner/Ältere Rechnung.pdf", "Size": 34},
                    {"Path": "../Rechnung.pdf", "Size": 1},
                    {"Path": ".rclone-versions/Rechnung.pdf", "Size": 10},
                    {"Path": "Rechnung-alt.pdf", "Size": 22},
                ]
            ).encode("utf-8")
        else:
            yield b'[{"Path":"Rechnung.pdf","Size":20}]'

    monkeypatch.setattr(recovery_points, "_remote_chunks", chunks)
    first = recovery_points.search_points(config, pair, "rechnung", offset=0, limit=10)

    assert [row["path"] for row in first["results"]] == [
        "Unterordner/Ältere Rechnung.pdf"
    ]
    assert first["coverage"]["partial_points"] == 1
    assert first["coverage"]["next_offset"] == 1
    assert calls == ["cloud:/versions", "cloud:/Dokumente"]

    calls.clear()
    next_page = recovery_points.search_points(
        config, pair, "rechnung", offset=1, limit=10
    )
    assert [row["point_id"] for row in next_page["results"]] == ["2026-08-20T03-00-00"]
    assert next_page["coverage"]["complete_points"] == 1
    assert next_page["coverage"]["next_offset"] is None
    assert calls == ["cloud:/versions", "cloud:/versions/2026-08-20T03-00-00"]


def test_failed_cloud_catalog_marks_coverage_and_preserves_the_live_search(
    tmp_path: Path, monkeypatch
):
    config, pair, _ = _fixture(tmp_path)
    pair["backup_dir"] = "cloud:/versions/{date}"

    def denied(*args, **kwargs):
        raise recovery_points.RecoveryPointError("nicht lesbar")

    monkeypatch.setattr(recovery_points, "_remote_directories", denied)
    result = recovery_points.search_points(config, pair, "kept", offset=0, limit=10)
    assert [row["point_id"] for row in result["results"]] == ["current"]
    assert result["coverage"]["issues"] == ["version_catalog"]


def test_search_can_continue_inside_a_recovery_point(tmp_path: Path):
    config, pair, versions = _fixture(tmp_path)
    for filename in ("Bericht-C.txt", "Bericht-A.txt", "Bericht-B.txt"):
        (versions / "2026-08-20T03-00-00" / filename).write_text(
            "Inhalt", encoding="utf-8"
        )

    first = recovery_points.search_points(config, pair, "bericht", offset=0, limit=2)
    cursor = first["coverage"]["next_cursor"]

    assert [row["path"] for row in first["results"]] == [
        "Bericht-A.txt",
        "Bericht-B.txt",
    ]
    assert cursor == {
        "point_id": "2026-08-20T03-00-00",
        "after": hashlib.sha256(b"Bericht-B.txt").hexdigest(),
    }
    assert first["coverage"]["partial_points"] == 1

    last = recovery_points.search_points(
        config,
        pair,
        "bericht",
        offset=0,
        limit=2,
        cursor_point=cursor["point_id"],
        after=cursor["after"],
    )
    assert [row["path"] for row in last["results"]] == ["Bericht-C.txt"]
    assert last["coverage"]["complete_points"] == 1
    assert last["coverage"]["next_cursor"] is None
