import os
import subprocess

import pytest
from fastapi import HTTPException

from app.routes import api_browse


def test_create_directory_route_is_registered_on_full_app():
    from app.main import app

    # FastAPI keeps included routers lazy in current releases, so inspecting
    # app.routes directly does not expose their individual paths.
    assert str(app.url_path_for("create_directory")) == "/api/browse/directory"
    route = next(
        route
        for route in api_browse.router.routes
        if getattr(route, "name", None) == "create_directory"
    )
    assert "POST" in route.methods


def test_pcloud_crypto_folder_is_hidden_from_remote_browser(monkeypatch):
    monkeypatch.setattr(api_browse, "_rclone_remotes", lambda: ["pcloud:"])
    monkeypatch.setattr(
        api_browse,
        "_rclone_directories",
        lambda _path: (["Crypto Folder", "Photos", "RcloneVault"], False),
    )
    monkeypatch.setattr(
        api_browse,
        "_hidden_remote_paths",
        lambda: {"pcloud:/crypto folder"},
    )

    result = api_browse.browse_rclone("pcloud:")

    assert [entry["name"] for entry in result["entries"]] == [
        "Photos",
        "RcloneVault",
    ]


def test_hidden_remote_path_cannot_be_opened_directly(monkeypatch):
    monkeypatch.setattr(api_browse, "_rclone_remotes", lambda: ["pcloud:"])
    monkeypatch.setattr(
        api_browse,
        "_hidden_remote_paths",
        lambda: {"pcloud:/crypto folder"},
    )

    with pytest.raises(HTTPException) as exc:
        api_browse.browse_rclone("pcloud:/Crypto Folder")

    assert exc.value.status_code == 403


def test_dot_segments_cannot_bypass_hidden_path(monkeypatch):
    monkeypatch.setattr(api_browse, "_rclone_remotes", lambda: ["pcloud:"])
    monkeypatch.setattr(
        api_browse,
        "_hidden_remote_paths",
        lambda: {"pcloud:/crypto folder"},
    )
    for path in ("pcloud:/./Crypto Folder", "pcloud://Crypto Folder"):
        with pytest.raises(HTTPException) as excinfo:
            api_browse.browse_rclone(path)
        assert excinfo.value.status_code == 403
    with pytest.raises(HTTPException) as excinfo:
        api_browse.browse_rclone("pcloud:/Fotos/../Crypto Folder")
    assert excinfo.value.status_code == 400


@pytest.mark.parametrize(
    "path",
    (
        "pcloud:../secret",
        "pcloud:/../secret",
        "pcloud:folder/../../secret",
        "pcloud:..",
    ),
)
def test_parent_segments_after_remote_separator_are_rejected(monkeypatch, path):
    monkeypatch.setattr(api_browse, "_rclone_remotes", lambda: ["pcloud:"])
    called = False

    def list_directories(_path):
        nonlocal called
        called = True
        return [], False

    monkeypatch.setattr(api_browse, "_rclone_directories", list_directories)

    with pytest.raises(HTTPException) as excinfo:
        api_browse.browse_rclone(path)

    assert excinfo.value.status_code == 400
    assert not called


@pytest.mark.skipif(os.name != "posix", reason="Anchored directory I/O requires POSIX")
def test_create_local_directory_stays_inside_configured_root(tmp_path, monkeypatch):
    monkeypatch.setattr(api_browse, "_browse_roots", lambda: [tmp_path.resolve()])

    result = api_browse.create_directory(
        api_browse.CreateDirectoryPayload(
            kind="local", parent=str(tmp_path), name="Neue Sicherung"
        )
    )

    created = tmp_path / "Neue Sicherung"
    assert created.is_dir()
    assert result == {"ok": True, "kind": "local", "path": str(created.resolve())}


def test_create_local_directory_rejects_parent_outside_root(tmp_path, monkeypatch):
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    monkeypatch.setattr(api_browse, "_browse_roots", lambda: [root.resolve()])

    with pytest.raises(HTTPException) as exc:
        api_browse.create_directory(
            api_browse.CreateDirectoryPayload(
                kind="local", parent=str(outside), name="Nicht erlaubt"
            )
        )

    assert exc.value.status_code == 403


@pytest.mark.parametrize("name", ("..", ".versteckt", "a/b", "a\\b", "  "))
def test_create_directory_rejects_unsafe_names(name):
    with pytest.raises((HTTPException, ValueError)):
        payload = api_browse.CreateDirectoryPayload(
            kind="local", parent="/mnt", name=name
        )
        api_browse.create_directory(payload)


def test_create_remote_directory_uses_argument_boundary(monkeypatch):
    monkeypatch.setattr(api_browse, "_rclone_remotes", lambda: ["pcloud:"])
    monkeypatch.setattr(api_browse, "_rclone_directories", lambda _path: ([], False))
    monkeypatch.setattr(api_browse, "_hidden_remote_paths", lambda: set())
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(api_browse.subprocess, "run", fake_run)

    result = api_browse.create_directory(
        api_browse.CreateDirectoryPayload(
            kind="remote", parent="pcloud:/Fotos", name="2026 Urlaub"
        )
    )

    assert result == {
        "ok": True,
        "kind": "remote",
        "path": "pcloud:/Fotos/2026 Urlaub",
    }
    assert calls[0][0] == [
        "rclone",
        "mkdir",
        "--",
        "pcloud:/Fotos/2026 Urlaub",
    ]
    assert calls[0][1]["stdin"] is subprocess.DEVNULL


def test_create_remote_directory_rejects_existing_name(monkeypatch):
    monkeypatch.setattr(api_browse, "_rclone_remotes", lambda: ["pcloud:"])
    monkeypatch.setattr(
        api_browse, "_rclone_directories", lambda _path: (["Fotos"], False)
    )
    monkeypatch.setattr(api_browse, "_hidden_remote_paths", lambda: set())

    with pytest.raises(HTTPException) as exc:
        api_browse.create_directory(
            api_browse.CreateDirectoryPayload(
                kind="remote", parent="pcloud:", name="fotos"
            )
        )

    assert exc.value.status_code == 409


def test_create_remote_directory_cannot_enter_hidden_path(monkeypatch):
    monkeypatch.setattr(api_browse, "_rclone_remotes", lambda: ["pcloud:"])
    monkeypatch.setattr(
        api_browse, "_hidden_remote_paths", lambda: {"pcloud:/crypto folder"}
    )

    with pytest.raises(HTTPException) as exc:
        api_browse.create_directory(
            api_browse.CreateDirectoryPayload(
                kind="remote", parent="pcloud:", name="Crypto Folder"
            )
        )

    assert exc.value.status_code == 403


def test_rclone_directories_ignores_stderr_notices(monkeypatch):
    import io

    class FakeProc:
        args = ["rclone", "lsf"]
        returncode = 0

        def __init__(self, cmd, **kwargs):
            assert kwargs.get("stderr") == subprocess.PIPE
            assert kwargs.get("env", {}).get("RCLONE_LOG_LEVEL") == "NOTICE"
            self.stdout = io.StringIO("Schoenmackers-main/\nBackups/\n")
            self.stderr = io.StringIO(
                "2026/11/12 16:05:28 NOTICE: gdrive: shared Google Drive client_id\n"
            )

        def terminate(self):
            pass

        def kill(self):
            pass

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(api_browse.subprocess, "Popen", FakeProc)
    names, truncated = api_browse._rclone_directories("gdrive:")
    assert names == ["Backups", "Schoenmackers-main"]
    assert truncated is False


def test_remote_folder_search_reads_past_initial_result_limit(monkeypatch):
    import io

    class FakeProc:
        args = ["rclone", "lsf"]
        returncode = 0

        def __init__(self, _cmd, **_kwargs):
            self.stdout = io.StringIO(
                "Archiv-A/\nArchiv-B/\nSecure Folder/\nPrivate Folder/\n"
            )
            self.stderr = io.StringIO()

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(api_browse, "_MAX_ENTRIES", 1)
    monkeypatch.setattr(api_browse.subprocess, "Popen", FakeProc)
    names, truncated = api_browse._rclone_directories(
        "cloud:", query="folder", hidden={"cloud:/private folder"}
    )
    assert names == ["Secure Folder"]
    assert truncated is False


def test_local_folder_search_applies_before_result_limit(tmp_path, monkeypatch):
    for name in ("Archiv A", "Archiv B", "Zielordner"):
        (tmp_path / name).mkdir()
    monkeypatch.setattr(api_browse, "_browse_roots", lambda: [tmp_path])
    monkeypatch.setattr(api_browse, "_MAX_ENTRIES", 1)

    initial = api_browse.browse_local(str(tmp_path))
    result = api_browse.browse_local(str(tmp_path), q="ziel")

    assert initial["truncated"] is True
    assert result["truncated"] is False
    assert [entry["name"] for entry in result["entries"]] == ["Zielordner"]
