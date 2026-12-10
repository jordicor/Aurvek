"""Static asset hashes exclude only the top-level media trees."""
import hashlib
import os

import pytest

import common


@pytest.fixture
def static_tree(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(common, "CACHE_BUSTING", True)
    monkeypatch.setattr(common, "_static_hashes", {})
    root = tmp_path / "data" / "static"
    for relative, content in {
        "css/main.css": b"main",
        "css/audio/kept.CSS": b"nested",
        "audio/deep/ignored.js": b"audio",
        "video/ignored.js": b"video",
        "files/ignored.png": b"files",
        "js/notes.txt": b"unsupported",
    }.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return root


def test_hashes_keep_nested_assets_and_refresh_versions(static_tree):
    common.compute_static_hashes()
    assert common._static_hashes == {
        "/static/css/main.css": hashlib.sha256(b"main").hexdigest()[:8],
        "/static/css/audio/kept.CSS": hashlib.sha256(b"nested").hexdigest()[:8],
    }
    (static_tree / "css/main.css").write_bytes(b"changed")
    common.compute_static_hashes()
    assert common.get_asset_version("/static/css/main.css") == hashlib.sha256(b"changed").hexdigest()[:8]


def test_disabled_cache_busting_clears_old_hashes(static_tree, monkeypatch):
    common.compute_static_hashes()
    monkeypatch.setattr(common, "CACHE_BUSTING", False)
    common.compute_static_hashes()
    assert common._static_hashes == {}


def test_directory_symlinks_are_not_walked_but_file_symlinks_are_hashed(static_tree):
    try:
        os.symlink(static_tree / "css", static_tree / "linked-dir", target_is_directory=True)
        os.symlink(static_tree / "css/main.css", static_tree / "linked-file.css")
    except OSError as exc:
        pytest.skip(f"Symlink creation unavailable: {exc}")
    common.compute_static_hashes()
    assert "/static/linked-file.css" in common._static_hashes
    assert not any(key.startswith("/static/linked-dir/") for key in common._static_hashes)
