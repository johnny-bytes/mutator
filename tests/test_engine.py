import os
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

from mutator.engine import _backup, _drop_bytecode, mutate_file, restore_backups, scan_file
from mutator.runner import CommandResult, CommandRunner
from mutator.edn import dumps, loads
from mutator.functions import form_digests
from mutator.metrics import snapshot_path
from mutator.workers import create_workers, delete_tree, importers_of, new_run_dir, worker_count


class FakeRunner:
    def __init__(self):
        self.verbose = False
        self.calls = 0
        self._lock = threading.Lock()

    def run(self, command, cwd, timeout):
        with self._lock:
            self.calls += 1
        text = (cwd / "src" / "demo.py").read_text(encoding="utf-8")
        namespace: dict = {}
        exec(text, namespace)
        ok = namespace["add"](1, 2) == 3
        return CommandResult(code=0 if ok else 1, timed_out=False, seconds=0.01, output="")


SOURCE = """def add(a, b):
    if a > 0:
        return a + b
    return a + b
"""


def test_mutants_are_killed_or_kept_and_the_snapshot_is_differential(tmp_path):
    path = tmp_path / "src" / "demo.py"
    path.parent.mkdir()
    path.write_text(SOURCE, encoding="utf-8")
    original = path.read_bytes()
    runner = FakeRunner()
    first = mutate_file(
        path,
        tmp_path,
        runner=runner,
        covered_lines=None,
        ignore_coverage=True,
        mutate_all=True,
        lines=None,
        test_command="fake",
        timeout_factor=10,
        mutation_warning=50,
        baselines={},
    )
    assert path.read_bytes() == original
    assert first.baseline_failed is False
    form = first.forms[0]
    assert form.id == "defn/add"
    assert form.namespace == "demo"
    # `>` and the unexecuted `+` survive. The executed `+` is killed. `0` -> `1`
    # still returns 3 for add(1, 2).
    assert form.killed == 1
    assert form.survived == 3
    assert form.sites == 4
    assert form.killed + form.survived + form.uncovered == form.sites
    data = loads(snapshot_path(tmp_path, "demo").read_text(encoding="utf-8"))
    assert data["namespace"] == "demo"
    assert data["forms"][0]["id"] == "defn/add"
    assert data["forms"][0]["killed"] == 1
    assert data["forms"][0]["survived"] == 3
    first_calls = runner.calls

    second = mutate_file(
        path,
        tmp_path,
        runner=runner,
        covered_lines=None,
        ignore_coverage=True,
        mutate_all=False,
        lines=None,
        test_command="fake",
        timeout_factor=10,
        mutation_warning=50,
        baselines={},
    )
    assert second.forms[0].killed == 1
    assert second.forms[0].survived == 3
    # Baseline, the unmutated worker, and the three survivors.
    # The killed mutant stays in the snapshot and is not run again.
    assert first_calls == 6
    assert runner.calls - first_calls == 5


def test_uncovered_sites_are_not_executed(tmp_path):
    path = tmp_path / "src" / "demo.py"
    path.parent.mkdir()
    path.write_text(SOURCE, encoding="utf-8")
    runner = FakeRunner()
    result = mutate_file(
        path,
        tmp_path,
        runner=runner,
        covered_lines=set(),
        ignore_coverage=False,
        mutate_all=True,
        lines=None,
        test_command="fake",
        timeout_factor=10,
        mutation_warning=50,
        baselines={},
    )
    assert runner.calls == 0
    assert result.forms[0].uncovered == 4
    assert result.forms[0].killed == 0
    assert result.forms[0].sites == 4


def test_a_site_inside_a_covered_multi_line_statement_is_run(tmp_path):
    # LCOV marks only the line a statement starts on.
    path = tmp_path / "src" / "demo.py"
    path.parent.mkdir()
    path.write_text("def add(a, b):\n    return (a\n            + b)\n", encoding="utf-8")
    runner = FakeRunner()
    result = mutate_file(
        path,
        tmp_path,
        runner=runner,
        covered_lines={2},
        ignore_coverage=False,
        mutate_all=True,
        lines=None,
        test_command="fake",
        timeout_factor=10,
        mutation_warning=50,
        baselines={},
    )
    assert result.forms[0].uncovered == 0
    assert result.forms[0].killed == 1


def test_a_failed_baseline_does_not_rewrite_metrics(tmp_path):
    path = tmp_path / "src" / "demo.py"
    path.parent.mkdir()
    path.write_text(SOURCE, encoding="utf-8")

    class Red:
        verbose = False

        def run(self, command, cwd, timeout):
            return CommandResult(code=1, timed_out=False, seconds=0.01, output="nope")

    result = mutate_file(
        path,
        tmp_path,
        runner=Red(),
        covered_lines=None,
        ignore_coverage=True,
        mutate_all=True,
        lines=None,
        test_command="fake",
        timeout_factor=10,
        mutation_warning=50,
        baselines={},
    )
    assert result.baseline_failed
    assert not snapshot_path(tmp_path, "demo").exists()


def test_worker_count_follows_sites_cores_and_the_requested_cap():
    cores = os.cpu_count() or 1
    assert worker_count(10, None) == min(10, cores)
    assert worker_count(10, 3) == min(3, cores)
    assert worker_count(2, 8) == min(2, cores)


def test_workers_keep_a_private_copy_and_link_the_rest(tmp_path):
    source = tmp_path / "src" / "demo.py"
    source.parent.mkdir()
    source.write_text("def place(x):\n    return x > 0\n", encoding="utf-8")
    sibling = tmp_path / "src" / "other.py"
    sibling.write_text("kept = True\n", encoding="utf-8")
    marker = tmp_path / "tests" / "keep.txt"
    marker.parent.mkdir()
    marker.write_text("keep", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    original = source.read_bytes()

    base = new_run_dir(tmp_path)
    try:
        workers = create_workers(base, tmp_path, "src/demo.py", original, 2)
        assert len(workers) == 2
        for worker in workers:
            private = worker / "src" / "demo.py"
            assert private.is_file()
            assert not private.is_symlink()
            assert private.read_bytes() == original
            assert (worker / "src" / "other.py").is_symlink()
            assert (worker / "tests").is_symlink()
            assert (worker / "tests" / "keep.txt").read_text(encoding="utf-8") == "keep"
            assert (worker / "pyproject.toml").is_file()
            assert not (worker / "pyproject.toml").is_symlink()
        (workers[0] / "src" / "demo.py").write_text("changed\n", encoding="utf-8")
        assert workers[1].joinpath("src/demo.py").read_bytes() == original
        assert source.read_bytes() == original
    finally:
        delete_tree(base)

    assert source.read_bytes() == original
    assert sibling.read_text(encoding="utf-8") == "kept = True\n"
    assert marker.read_text(encoding="utf-8") == "keep"
    assert not base.exists()


def test_node_imports_the_worker_copy_through_a_relative_specifier(tmp_path):
    source = tmp_path / "src" / "find.mjs"
    source.parent.mkdir()
    source.write_text('export const value = "real"\n', encoding="utf-8")
    beside = tmp_path / "src" / "find.test.mjs"
    beside.write_text('import { value } from "./find.mjs";\nconsole.log(value)\n', encoding="utf-8")
    (tmp_path / "src" / "notes.mjs").write_text("export const notes = 1\n", encoding="utf-8")
    main = tmp_path / "src" / "main.mjs"
    main.write_text('import { value } from "./find.mjs";\nexport const main = value\n', encoding="utf-8")
    (tmp_path / "src" / "app.test.mjs").write_text('import { main } from "./main.mjs";\n', encoding="utf-8")
    distant = tmp_path / "tests" / "use.mjs"
    distant.parent.mkdir()
    distant.write_text('import { value } from "../src/find.mjs";\nconsole.log(value)\n', encoding="utf-8")
    (tmp_path / "tests" / "other.test.mjs").write_text("export const n = 1\n", encoding="utf-8")

    base = new_run_dir(tmp_path)
    try:
        worker = create_workers(base, tmp_path, "src/find.mjs", source.read_bytes(), 1)[0]
        private = worker / "src" / "find.mjs"
        private.write_text('export const value = "worker"\n', encoding="utf-8")
        for relative in ("src/find.test.mjs", "src/main.mjs", "src/app.test.mjs", "tests/use.mjs"):
            copied = worker / relative
            assert copied.is_file()
            assert not copied.is_symlink()
        assert (worker / "src" / "notes.mjs").is_symlink()
        assert not (worker / "tests").is_symlink()
        assert (worker / "tests" / "other.test.mjs").is_symlink()
        if shutil.which("node"):
            for script in ("src/find.test.mjs", "tests/use.mjs"):
                completed = subprocess.run(
                    ["node", script],
                    cwd=worker,
                    check=False,
                    capture_output=True,
                    text=True,
                )
                assert completed.returncode == 0
                assert completed.stdout.strip() == "worker"
    finally:
        delete_tree(base)

    assert beside.read_text(encoding="utf-8").startswith("import")
    assert distant.read_text(encoding="utf-8").startswith("import")
    assert source.read_text(encoding="utf-8") == 'export const value = "real"\n'


COMPOSER_FILES = {
    "composer.json": '{"autoload": {"psr-4": {"App\\\\": "app/"}}}\n',
    "phpunit.xml": "<phpunit/>\n",
    "vendor/autoload.php": "<?php\nrequire_once __DIR__ . '/composer/autoload_real.php';\n",
    "vendor/composer/autoload_psr4.php": (
        "<?php\n"
        "$vendorDir = dirname(__DIR__);\n"
        "$baseDir = dirname($vendorDir);\n"
        "return array('App\\\\' => array($baseDir . '/app'));\n"
    ),
    "vendor/composer/autoload_real.php": (
        "<?php\n"
        "foreach (require __DIR__ . '/autoload_psr4.php' as $prefix => $dirs) {\n"
        "    spl_autoload_register(function ($class) use ($prefix, $dirs) {\n"
        "        if (strncmp($class, $prefix, strlen($prefix)) === 0) {\n"
        "            require $dirs[0] . '/' . str_replace('\\\\', '/', substr($class, strlen($prefix))) . '.php';\n"
        "        }\n"
        "    });\n"
        "}\n"
    ),
    "vendor/bin/phpunit": (
        "#!/usr/bin/env php\n"
        "<?php\n"
        "$GLOBALS['_composer_autoload_path'] = __DIR__ . '/..'.'/autoload.php';\n"
        "include __DIR__ . '/..'.'/phpunit/phpunit/phpunit';\n"
    ),
    "vendor/phpunit/phpunit/phpunit": (
        "<?php\n"
        "require $GLOBALS['_composer_autoload_path'];\n"
        "exit(require getcwd() . '/tests/BoardTest.php');\n"
    ),
    "tests/BoardTest.php": (
        "<?php\n"
        "use App\\Board;\n"
        "return Board::positive(1) === true && Board::positive(0) === false ? 0 : 1;\n"
    ),
    "app/Board.php": (
        "<?php\n"
        "namespace App;\n"
        "\n"
        "class Board\n"
        "{\n"
        "    public static function positive($x)\n"
        "    {\n"
        "        return $x > 0;\n"
        "    }\n"
        "\n"
        "    public static function label()\n"
        "    {\n"
        "        return 1;\n"
        "    }\n"
        "}\n"
    ),
}


def _composer_project(root):
    for relative, text in COMPOSER_FILES.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    (root / "vendor" / "bin" / "phpunit").chmod(0o755)
    return root / "app" / "Board.php"


def test_composer_autoload_files_are_real_files_in_the_worker(tmp_path):
    source = _composer_project(tmp_path)
    (tmp_path / ".phpunit.cache").mkdir()
    base = new_run_dir(tmp_path)
    try:
        worker = create_workers(base, tmp_path, "app/Board.php", source.read_bytes(), 1)[0]
        for relative in (
            "phpunit.xml",
            "vendor/autoload.php",
            "vendor/composer/autoload_psr4.php",
            "vendor/composer/autoload_real.php",
            "vendor/bin/phpunit",
        ):
            parts = (worker / relative).relative_to(worker).parts
            for index in range(1, len(parts) + 1):
                assert not worker.joinpath(*parts[:index]).is_symlink(), relative
        assert os.access(worker / "vendor" / "bin" / "phpunit", os.X_OK)
        assert (worker / "vendor" / "phpunit").is_symlink()
        assert (worker / "tests").is_symlink()
        assert not (worker / ".phpunit.cache").exists()
    finally:
        delete_tree(base)
    assert (tmp_path / "vendor" / "composer" / "autoload_real.php").is_file()


@pytest.mark.skipif(shutil.which("php") is None, reason="php is not installed")
def test_a_php_mutant_is_killed_through_the_composer_autoloader(tmp_path):
    source = _composer_project(tmp_path)
    original = source.read_bytes()
    result = mutate_file(
        source,
        tmp_path,
        runner=CommandRunner(),
        covered_lines=None,
        ignore_coverage=True,
        mutate_all=True,
        lines=None,
        test_command=None,
        timeout_factor=10,
        mutation_warning=50,
        baselines={},
        max_workers=2,
    )
    assert result.baseline_failed is False
    assert {(form.name, form.killed, form.survived) for form in result.forms} == {
        ("positive", 2, 0),
        ("label", 0, 1),
    }
    assert source.read_bytes() == original


# A stand-in for `flutter test`. Pub resolves `package:app` through the config
# in `.dart_tool`, relative to the package, and an implicit `pub get` rewrites
# `pubspec.lock`.
_FLUTTER = """#!/usr/bin/env python3
import os
import sys
from pathlib import Path

config = Path(".dart_tool/package_config.json")
if sys.argv[1:] != ["test"] or config.is_symlink() or not config.is_file():
    sys.exit(2)
with open("pubspec.lock", "a", encoding="utf-8") as lock:
    lock.write(os.getcwd() + "\\n")
text = Path("lib/board.dart").read_text(encoding="utf-8")
sys.exit(0 if "x > 0" in text else 1)
"""

PUB_FILES = {
    "pubspec.yaml": "name: app\ndependencies:\n  flutter:\n    sdk: flutter\n",
    "pubspec.lock": "packages: {}\n",
    ".dart_tool/package_config.json": '{"configVersion": 2, "packages": []}\n',
    "test/board_test.dart": "void main() {}\n",
    "lib/board.dart": "bool positive(int x) => x > 0;\n\nint label() => 1;\n",
}


def test_a_dart_mutant_runs_flutter_test_on_the_worker_copy(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "flutter").write_text(_FLUTTER, encoding="utf-8")
    (bin_dir / "flutter").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    root = tmp_path / "app"
    for relative, text in PUB_FILES.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    source = root / "lib" / "board.dart"
    original = source.read_bytes()
    result = mutate_file(
        source,
        root,
        runner=CommandRunner(),
        covered_lines=None,
        ignore_coverage=True,
        mutate_all=True,
        lines=None,
        test_command=None,
        timeout_factor=10,
        mutation_warning=50,
        baselines={},
        max_workers=2,
    )
    assert result.baseline_failed is False
    assert {(form.name, form.killed, form.survived) for form in result.forms} == {
        ("positive", 2, 0),
        ("label", 0, 1),
    }
    assert source.read_bytes() == original
    assert "mutation-workers" not in (root / "pubspec.lock").read_text(encoding="utf-8")


def test_a_mutation_run_leaves_the_project_tree_unchanged(tmp_path):
    path = tmp_path / "src" / "demo.py"
    path.parent.mkdir()
    path.write_text("def place(x):\n    return x > 0\n", encoding="utf-8")
    original = path.read_text(encoding="utf-8")

    class Record:
        verbose = False

        def run(self, command, cwd, timeout):
            if timeout is not None:
                assert "mutation-workers" in cwd.as_posix()
                assert (cwd / "src" / "demo.py").read_text(encoding="utf-8") != original
            return CommandResult(code=0 if timeout is None else 1, timed_out=False, seconds=0.01, output="")

    mutate_file(
        path,
        tmp_path,
        runner=Record(),
        covered_lines=None,
        ignore_coverage=True,
        mutate_all=True,
        lines=None,
        test_command="fake",
        timeout_factor=10,
        mutation_warning=50,
        baselines={},
        max_workers=2,
    )
    assert path.read_text(encoding="utf-8") == original
    assert [item for item in (tmp_path / "target").rglob("*") if item.is_file()] == []


def test_the_mutant_timeout_follows_a_slower_unmutated_worker(tmp_path):
    path = tmp_path / "src" / "demo.py"
    path.parent.mkdir()
    path.write_text("def place(x):\n    return x > 0\n", encoding="utf-8")

    class Cold:
        verbose = False
        timeouts: list = []

        def run(self, command, cwd, timeout):
            self.timeouts.append(timeout)
            seconds = 3.0 if "mutation-workers" in cwd.as_posix() else 0.5
            return CommandResult(code=0, timed_out=False, seconds=seconds, output="")

    runner = Cold()
    mutate_file(
        path,
        tmp_path,
        runner=runner,
        covered_lines=None,
        ignore_coverage=True,
        mutate_all=True,
        lines=None,
        test_command="fake",
        timeout_factor=10,
        mutation_warning=50,
        baselines={},
        max_workers=1,
    )
    assert runner.timeouts[:2] == [None, None]
    assert set(runner.timeouts[2:]) == {30.0}


def test_restore_backups_puts_an_interrupted_mutant_back(tmp_path):
    source = tmp_path / "src" / "demo.py"
    source.parent.mkdir()
    source.write_text("original\n", encoding="utf-8")
    backup = tmp_path / "target" / "mutator-backup" / "src" / "demo.py"
    backup.parent.mkdir(parents=True)
    backup.write_text("original\n", encoding="utf-8")
    source.write_text("mutated\n", encoding="utf-8")
    restored = restore_backups(tmp_path)
    assert restored == [source]
    assert source.read_text(encoding="utf-8") == "original\n"
    assert not backup.exists()


def test_worker_count_is_one_when_the_processor_count_is_unknown(monkeypatch):
    monkeypatch.setattr(os, "cpu_count", lambda: None)
    assert worker_count(4, None) == 1
    assert worker_count(4, 3) == 1


def test_workers_can_be_created_twice_and_under_a_missing_directory(tmp_path):
    source = tmp_path / "src" / "demo.py"
    source.parent.mkdir()
    source.write_text("def place(x):\n    return x > 0\n", encoding="utf-8")
    original = source.read_bytes()
    base = tmp_path / "fresh" / "run"
    first = create_workers(base, tmp_path, "src/demo.py", original, 1)
    second = create_workers(base, tmp_path, "src/demo.py", original, 1)
    assert first[0] == second[0]
    assert (second[0] / "src" / "demo.py").read_bytes() == original
    assert source.read_bytes() == original


def test_a_module_is_not_listed_as_its_own_importer(tmp_path):
    source = tmp_path / "src" / "find.mjs"
    source.parent.mkdir()
    source.write_text(
        'import { value } from "./find.mjs";\nexport const value = 1\n',
        encoding="utf-8",
    )
    assert importers_of(tmp_path, "src/find.mjs") == set()


def test_importers_keep_queries_hashes_bare_specifiers_and_nesting(tmp_path):
    source = tmp_path / "src" / "find.mjs"
    source.parent.mkdir()
    source.write_text('export const value = "real"\n', encoding="utf-8")
    plain = tmp_path / "src" / "plain.mjs"
    plain.write_text('import { value } from "./find";\n', encoding="utf-8")
    typed = tmp_path / "src" / "typed.mjs"
    typed.write_text('import { value } from "./find.js";\n', encoding="utf-8")
    query = tmp_path / "src" / "query.mjs"
    query.write_text('import { value } from "./find.mjs?raw";\n', encoding="utf-8")
    hashed = tmp_path / "src" / "hashed.mjs"
    hashed.write_text('import { value } from "./find.mjs#part";\n', encoding="utf-8")
    nested = tmp_path / "src" / "nested" / "use.mjs"
    nested.parent.mkdir()
    nested.write_text('import { value } from "../find.mjs";\n', encoding="utf-8")
    escape = tmp_path / "src" / "escape.mjs"
    escape.write_text('import x from "../../outside.js";\n', encoding="utf-8")
    git_hook = tmp_path / ".git" / "hook.mjs"
    git_hook.parent.mkdir()
    git_hook.write_text('import { value } from "../src/find.mjs";\n', encoding="utf-8")
    original = source.read_bytes()
    base = new_run_dir(tmp_path)
    try:
        worker = create_workers(base, tmp_path, "src/find.mjs", original, 1)[0]
        nested_dir = worker / "src" / "nested"
        assert nested_dir.is_dir() and not nested_dir.is_symlink()
        for relative in (
            "src/plain.mjs",
            "src/typed.mjs",
            "src/query.mjs",
            "src/hashed.mjs",
            "src/nested/use.mjs",
        ):
            copied = worker / relative
            assert copied.is_file()
            assert not copied.is_symlink()
        assert not (worker / ".git").exists()
        assert escape.read_text(encoding="utf-8").startswith("import")
    finally:
        delete_tree(base)
    assert source.read_bytes() == original
    assert nested.read_text(encoding="utf-8").startswith("import")


def test_the_first_backup_creates_a_nested_directory(tmp_path):
    path = tmp_path / "src" / "demo.py"
    path.parent.mkdir()
    path.write_bytes(b"original")
    saved = _backup(tmp_path, path, b"original")
    assert saved == tmp_path / "target" / "mutator-backup" / "src" / "demo.py"
    assert saved.read_bytes() == b"original"
    assert path.read_bytes() == b"original"


def test_dropping_bytecode_ignores_a_pyc_that_vanishes(tmp_path, monkeypatch):
    path = tmp_path / "src" / "demo.py"
    path.parent.mkdir()
    path.write_text("x", encoding="utf-8")
    missing = path.parent / "__pycache__" / "demo.cpython-314.pyc"
    missing.parent.mkdir()

    def glob(self, pattern):
        if self == missing.parent and pattern.startswith("demo."):
            return [missing]
        return []

    monkeypatch.setattr(Path, "glob", glob)
    _drop_bytecode(path)
    assert not missing.exists()


def test_a_scan_without_coverage_does_not_call_a_site_uncovered(tmp_path):
    path = tmp_path / "src" / "demo.py"
    path.parent.mkdir()
    path.write_text("def place(x):\n    return x > 0\n", encoding="utf-8")
    text = scan_file(path, tmp_path, covered_lines=None, ignore_coverage=False, lines=None)
    assert "uncovered" not in text
    assert "> -> >=" in text


def test_a_scan_marks_a_function_whose_recorded_text_changed(tmp_path):
    path = tmp_path / "src" / "demo.py"
    path.parent.mkdir()
    source = "def place(x):\n    return x > 0\n"
    path.write_text(source, encoding="utf-8")
    digests = form_digests(source, path, tmp_path)
    (namespace, form_id), _digest = next(iter(digests.items()))
    snapshot = snapshot_path(tmp_path, namespace)
    snapshot.parent.mkdir(parents=True)
    snapshot.write_text(
        dumps(
            {
                "namespace": namespace,
                "source": "src/demo.py",
                "forms": [{"id": form_id, "hash": "stale", "file": "src/demo.py"}],
                "outcomes": {},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    text = scan_file(path, tmp_path, covered_lines=None, ignore_coverage=True, lines=None)
    assert "whose text changed" in text
    assert any(line.startswith("* ") for line in text.splitlines())


class NoTests:
    verbose = False

    def run(self, command, cwd, timeout):
        raise AssertionError(f"ran {command} in {cwd}")


def _mutate_dart(source, root):
    return mutate_file(
        source,
        root,
        runner=NoTests(),
        covered_lines=None,
        ignore_coverage=True,
        mutate_all=True,
        lines=None,
        test_command=None,
        timeout_factor=10,
        mutation_warning=50,
        baselines={},
    )


def _pub_package(package: Path, pubspec: str) -> Path:
    for relative, text in {**PUB_FILES, "pubspec.yaml": pubspec}.items():
        path = package / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return package / "lib" / "board.dart"


def test_a_workspace_member_root_stops_the_dart_file_before_any_test(tmp_path):
    (tmp_path / "pubspec.yaml").write_text("name: repo\nworkspace:\n  - app\n", encoding="utf-8")
    package = tmp_path / "app"
    source = _pub_package(package, "name: app\nresolution: workspace\n")
    result = _mutate_dart(source, package)
    assert result.baseline_failed is True
    assert result.baseline_message == (
        f"app is a pub workspace member; run mutator from the workspace root {tmp_path.resolve()}."
    )
    assert result.forms == []


def test_an_unusable_pinned_sdk_stops_the_dart_file_before_any_test(tmp_path, monkeypatch):
    monkeypatch.setattr("crapper.runners.shutil.which", lambda name: None)
    package = tmp_path / "app"
    source = _pub_package(package, PUB_FILES["pubspec.yaml"])
    (package / ".fvmrc").write_text('{"flutter": "3.47.8"}\n', encoding="utf-8")
    result = _mutate_dart(source, package)
    assert result.baseline_failed is True
    assert result.baseline_message == (
        f"{package.resolve()} pins Flutter 3.47.8 with FVM, but fvm is not installed. "
        "Install fvm. Dart coverage will score 0%."
    )
