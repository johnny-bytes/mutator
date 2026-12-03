import errno
import os
from pathlib import Path

import pytest

from mutator.workers import delete_tree


def test_delete_tree_retries_when_a_directory_gains_a_file(tmp_path, monkeypatch):
    tree = tmp_path / "worker"
    tree.mkdir()
    (tree / "old-report.xml").write_text("done", encoding="utf-8")
    injected = {"count": 0}
    original_rmdir = Path.rmdir

    def rmdir(self):
        if self == tree and injected["count"] == 0:
            injected["count"] += 1
            (self / "late-report.xml").write_text("flushed", encoding="utf-8")
            raise OSError(errno.ENOTEMPTY, "Directory not empty")
        return original_rmdir(self)

    monkeypatch.setattr(Path, "rmdir", rmdir)
    delete_tree(tree, attempts=3, sleep=lambda _: None)
    assert not tree.exists()
    assert injected["count"] == 1


def test_delete_tree_tolerates_a_file_that_vanishes(tmp_path, monkeypatch):
    tree = tmp_path / "worker"
    tree.mkdir()
    vanishing = tree / "report.xml"
    vanishing.write_text("temp", encoding="utf-8")
    original_unlink = Path.unlink

    def unlink(self, *args, **kwargs):
        if self == vanishing and vanishing.exists():
            original_unlink(self)
        return original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    delete_tree(tree, attempts=1, sleep=lambda _: None)
    assert not tree.exists()


def test_delete_tree_ignores_a_missing_path(tmp_path):
    missing = tmp_path / "already-gone"
    delete_tree(missing, attempts=1, sleep=lambda _: None)
    assert not missing.exists()


def test_delete_tree_removes_a_regular_file(tmp_path):
    path = tmp_path / "worker-file"
    path.write_text("x", encoding="utf-8")
    delete_tree(path, attempts=1, sleep=lambda _: None)
    assert not path.exists()


def test_delete_tree_unlinks_a_symlink_without_following_it(tmp_path):
    real = tmp_path / "project"
    real.mkdir()
    kept = real / "important.txt"
    kept.write_text("keep", encoding="utf-8")
    tree = tmp_path / "worker"
    tree.mkdir()
    (tree / "src").symlink_to(real)
    link_root = tmp_path / "worker-link"
    link_root.symlink_to(real)
    delete_tree(tree, attempts=1, sleep=lambda _: None)
    delete_tree(link_root, attempts=1, sleep=lambda _: None)
    assert not tree.exists()
    assert not link_root.exists()
    assert kept.read_text(encoding="utf-8") == "keep"


def test_delete_tree_unlinks_a_symlink_that_vanishes(tmp_path, monkeypatch):
    real = tmp_path / "project"
    real.mkdir()
    kept = real / "important.txt"
    kept.write_text("keep", encoding="utf-8")
    link = tmp_path / "worker-link"
    link.symlink_to(real)
    original_unlink = Path.unlink

    def unlink(self, *args, **kwargs):
        if self == link and link.is_symlink():
            original_unlink(self)
        return original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    delete_tree(link, attempts=1, sleep=lambda _: None)
    assert not link.exists()
    assert kept.read_text(encoding="utf-8") == "keep"


def test_symlink_replaces_a_file_and_creates_a_missing_parent(tmp_path):
    from mutator.workers import symlink

    target = tmp_path / "real.txt"
    target.write_text("keep", encoding="utf-8")
    link = tmp_path / "nested" / "link.txt"
    link.parent.mkdir()
    link.write_text("old", encoding="utf-8")
    symlink(link, target)
    other = tmp_path / "deep" / "child" / "link.txt"
    symlink(other, target)
    assert link.is_symlink()
    assert link.read_text(encoding="utf-8") == "keep"
    assert other.is_symlink()
    assert other.read_text(encoding="utf-8") == "keep"
    assert target.read_text(encoding="utf-8") == "keep"


def test_delete_tree_reraises_after_the_attempts_are_exhausted(tmp_path, monkeypatch):
    tree = tmp_path / "worker"
    tree.mkdir()
    (tree / "stuck.txt").write_text("x", encoding="utf-8")

    def rmdir(self):
        raise OSError(errno.ENOTEMPTY, "Directory not empty")

    monkeypatch.setattr(Path, "rmdir", rmdir)
    sleeps: list[float] = []
    with pytest.raises(OSError) as caught:
        delete_tree(tree, attempts=3, sleep=sleeps.append)
    assert caught.value.errno == errno.ENOTEMPTY
    assert sleeps == [0.25, 0.5]
    assert tree.exists()


PUB = {
    "pubspec.yaml": "name: mono\nworkspace:\n  - packages/app\n",
    ".dart_tool/package_config.json": '{"configVersion": 2, "packages": []}\n',
    ".dart_tool/package_graph.json": "{}\n",
    "pubspec.lock": "packages: {}\n",
    "packages/app/pubspec.yaml": "name: app\nresolution: workspace\n",
    "packages/app/.dart_tool/pub/workspace_ref.json": '{"workspaceRoot": "../../.."}\n',
    "packages/app/.dart_tool/version": "3.50.0\n",
    "packages/app/.dart_tool/test/incremental_kernel": "cache",
    "packages/app/.dart_tool/flutter_build/stamp": "cache",
    "packages/app/build/unit_test_assets/AssetManifest.bin": "cache",
    "packages/app/lib/board.dart": "int one() => 1;\n",
    "packages/app/test/board_test.dart": "void main() {}\n",
}


def test_a_dart_worker_keeps_its_own_dart_tool_and_a_private_pub_resolution(tmp_path):
    from mutator.workers import SKIP_LINK, create_workers, new_run_dir

    assert {".dart_tool", "build"} <= SKIP_LINK
    for relative, text in PUB.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        os.utime(path, (1_000_000, 1_000_000))
    source = tmp_path / "packages" / "app" / "lib" / "board.dart"
    worker = create_workers(
        new_run_dir(tmp_path), tmp_path, "packages/app/lib/board.dart", source.read_bytes(), 1
    )[0]
    for relative in (
        ".dart_tool/package_config.json",
        ".dart_tool/package_graph.json",
        "pubspec.lock",
        "packages/app/.dart_tool/pub/workspace_ref.json",
        "packages/app/.dart_tool/version",
    ):
        parts = Path(relative).parts
        for index in range(1, len(parts) + 1):
            assert not worker.joinpath(*parts[:index]).is_symlink(), relative
        assert (worker / relative).stat().st_mtime == 1_000_000, relative
    app = worker / "packages" / "app"
    assert not (app / ".dart_tool" / "test").exists()
    assert not (app / ".dart_tool" / "flutter_build").exists()
    assert not (app / "build").exists()
    assert (app / "pubspec.yaml").is_symlink()
    assert (app / "test").is_symlink()
