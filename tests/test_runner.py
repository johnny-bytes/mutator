import subprocess
import sys

from mutator.runner import (
    CommandRunner,
    _clojure_command,
    _python_command,
    nearest,
    pub_workspace_problem,
)
from mutator.runner import test_plan as plan_command


def test_nearest_walks_up_to_the_marker(tmp_path):
    root = tmp_path / "proj"
    nested = root / "src" / "demo"
    nested.mkdir(parents=True)
    (root / "pyproject.toml").write_text("", encoding="utf-8")
    source = nested / "app.py"
    source.write_text("x = 1\n", encoding="utf-8")
    assert nearest(source, "pyproject.toml", root) == root
    assert nearest(nested, "pyproject.toml", root) == root
    assert nearest(source, "missing.toml", root) is None


def test_clojure_commands(tmp_path):
    bb = tmp_path / "bb-spec"
    bb.mkdir()
    (bb / "bb.edn").write_text('{:tasks {spec "spec"}}', encoding="utf-8")
    assert _clojure_command(bb) == ["bb", "spec", "--tag", "~no-mutate"]

    bb_test = tmp_path / "bb-test"
    bb_test.mkdir()
    (bb_test / "bb.edn").write_text("{:tasks {test (clojure \"-M:test\")}}", encoding="utf-8")
    assert _clojure_command(bb_test) == ["bb", "test"]

    spec = tmp_path / "spec"
    spec.mkdir()
    (spec / "deps.edn").write_text(
        "{:aliases {:spec {:extra-deps {speclj/speclj {}}}}}", encoding="utf-8"
    )
    assert _clojure_command(spec) == ["clj", "-M:spec", "--tag", "~no-mutate"]

    spec_only = tmp_path / "spec-only"
    spec_only.mkdir()
    (spec_only / "deps.edn").write_text("{:aliases {:spec {}}}", encoding="utf-8")
    assert _clojure_command(spec_only) == ["clj", "-M:spec"]

    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "deps.edn").write_text("{:deps {}}", encoding="utf-8")
    assert _clojure_command(plain) == ["clj", "-M:test"]


def _executable(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    path.chmod(0o755)


def test_python_command_uses_an_absolute_project_interpreter(tmp_path):
    project = tmp_path / "proj"
    dot = project / ".venv" / "bin" / "python"
    _executable(dot)
    (project / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    assert _python_command(project) == [str(dot.absolute()), "-m", "pytest"]

    other = tmp_path / "other"
    plain = other / "venv" / "bin" / "python"
    _executable(plain)
    assert _python_command(other) == [str(plain.absolute()), "-m", "unittest", "discover"]

    _executable(other / ".venv" / "bin" / "python")
    assert _python_command(other) == [
        str((other / ".venv" / "bin" / "python").absolute()),
        "-m",
        "unittest",
        "discover",
    ]


def test_python_command_keeps_the_virtualenv_symlink(tmp_path):
    project = tmp_path / "proj"
    target = project / "real-python"
    _executable(target)
    link = project / ".venv" / "bin" / "python"
    link.parent.mkdir(parents=True)
    link.symlink_to(target)
    (project / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    assert _python_command(project) == [str(link.absolute()), "-m", "pytest"]


def test_python_command_falls_back_when_the_virtualenv_cannot_run(tmp_path):
    project = tmp_path / "proj"
    binary = project / ".venv" / "bin" / "python"
    binary.parent.mkdir(parents=True)
    binary.write_text("", encoding="utf-8")
    assert _python_command(project) == [sys.executable, "-m", "unittest", "discover"]

    missing = tmp_path / "missing"
    missing.mkdir()
    assert _python_command(missing) == [sys.executable, "-m", "unittest", "discover"]


def test_python_commands(tmp_path):
    pytest_dir = tmp_path / "py"
    pytest_dir.mkdir()
    (pytest_dir / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    assert _python_command(pytest_dir)[-2:] == ["-m", "pytest"]

    unit = tmp_path / "unit"
    unit.mkdir()
    assert _python_command(unit)[-3:] == ["-m", "unittest", "discover"]

    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "setup.cfg").write_text("[tool:pytest]\n", encoding="utf-8")
    assert _python_command(cfg)[-2:] == ["-m", "pytest"]

    project = tmp_path / "proj"
    project.mkdir()
    (project / "pyproject.toml").write_text("[project]\ndependencies=['pytest']\n", encoding="utf-8")
    assert _python_command(project)[-2:] == ["-m", "pytest"]

    conf = tmp_path / "conf"
    conf.mkdir()
    (conf / "conftest.py").write_text("", encoding="utf-8")
    assert _python_command(conf)[-2:] == ["-m", "pytest"]


def test_a_go_package_path_is_one_argument(tmp_path):
    root = tmp_path / "proj"
    package = root / "a;echo no"
    package.mkdir(parents=True)
    (root / "go.mod").write_text("module example.com/demo\n", encoding="utf-8")
    source = package / "widget.go"
    source.write_text("package main\nfunc Run() int { return 1 }\n", encoding="utf-8")
    command, directory = plan_command(root, source, "go", None)
    assert command == ["go", "test", "-count=1", "./a;echo no"]
    assert directory == root
    echoed = CommandRunner().run(["/bin/echo", command[-1]], directory, None)
    assert echoed.code == 0
    assert echoed.output.strip() == "./a;echo no"

    spaced = root / "my dir" / "widget.go"
    spaced.parent.mkdir()
    spaced.write_text("package main\nfunc Run() int { return 1 }\n", encoding="utf-8")
    command, _directory = plan_command(root, spaced, "go", None)
    assert command == ["go", "test", "-count=1", "./my dir"]
    override, override_dir = plan_command(root, source, "go", "go test ./...")
    assert override == "go test ./..."
    assert override_dir == root.resolve()


def test_a_worker_overlay_is_imported_ahead_of_the_environment(tmp_path):
    worker = tmp_path / "target" / "mutation-workers" / "run-1" / "worker-0"
    (worker / "src").mkdir(parents=True)
    (worker / "src" / "demo.py").write_text("VALUE = 'worker'\n", encoding="utf-8")
    command = f"{sys.executable} -c 'import demo; print(demo.VALUE)'"
    result = CommandRunner().run(command, worker, 5)
    assert result.code == 0
    assert result.output.strip() == "worker"


def test_php_runs_pest_or_phpunit_from_the_composer_package(tmp_path):
    package = tmp_path / "api"
    source = package / "app" / "Board.php"
    source.parent.mkdir(parents=True)
    source.write_text("<?php\n", encoding="utf-8")
    (package / "composer.json").write_text("{}\n", encoding="utf-8")
    (package / "vendor" / "bin").mkdir(parents=True)
    (package / "vendor" / "bin" / "phpunit").write_text("", encoding="utf-8")
    assert plan_command(tmp_path, source, "php", None) == (["vendor/bin/phpunit", "--no-coverage"], package.resolve())
    (package / "vendor" / "bin" / "pest").write_text("", encoding="utf-8")
    assert plan_command(tmp_path, source, "php", None) == (["vendor/bin/pest", "--no-coverage"], package.resolve())


FLUTTER_PUBSPEC = "name: app\ndependencies:\n  flutter:\n    sdk: flutter\n"


def _dart_package(root, pubspec):
    source = root / "lib" / "board.dart"
    source.parent.mkdir(parents=True)
    source.write_text("int one() => 1;\n", encoding="utf-8")
    (root / "pubspec.yaml").write_text(pubspec, encoding="utf-8")
    return source


def test_dart_runs_the_whole_package_suite_without_coverage(tmp_path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    dart = tmp_path / "packages" / "core"
    flutter = tmp_path / "packages" / "app"
    dart_source = _dart_package(dart, "name: core\ndev_dependencies:\n  test: ^1.25.0\n")
    flutter_source = _dart_package(flutter, FLUTTER_PUBSPEC)
    assert plan_command(tmp_path, dart_source, "dart", None) == (["dart", "test"], dart.resolve())
    assert plan_command(tmp_path, flutter_source, "dart", None) == (["flutter", "test"], flutter.resolve())


def test_dart_runs_through_fvm_when_the_project_pins_an_sdk(tmp_path, monkeypatch):
    package = tmp_path / "packages" / "app"
    source = _dart_package(package, FLUTTER_PUBSPEC)
    (tmp_path / ".fvmrc").write_text('{"flutter": "3.50.0"}\n', encoding="utf-8")
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    assert plan_command(tmp_path, source, "dart", None) == (["fvm", "flutter", "test"], package.resolve())
    monkeypatch.setattr("shutil.which", lambda name: None)
    assert plan_command(tmp_path, source, "dart", None) == (["flutter", "test"], package.resolve())


def test_commands_run_with_stdin_closed(tmp_path, monkeypatch):
    seen = {}

    class Done:
        returncode = 0

        def communicate(self, timeout=None):
            return "", None

    def popen(*_args, **kwargs):
        seen.update(kwargs)
        return Done()

    monkeypatch.setattr("mutator.runner.subprocess.Popen", popen)
    CommandRunner().run(["fvm", "dart", "test"], tmp_path, None)
    assert seen["stdin"] is subprocess.DEVNULL


WORKSPACE_PUBSPEC = "name: repo\nworkspace:\n  - packages/app\n"
MEMBER_PUBSPEC = "name: app\n\nresolution: workspace # pub 3.6\n"


def test_a_workspace_member_needs_the_workspace_root(tmp_path):
    (tmp_path / "pubspec.yaml").write_text(WORKSPACE_PUBSPEC, encoding="utf-8")
    package = tmp_path / "packages" / "app"
    source = _dart_package(package, MEMBER_PUBSPEC)
    message = (
        "packages/app is a pub workspace member; "
        f"run mutator from the workspace root {tmp_path.resolve()}."
    )
    assert pub_workspace_problem(source, package) == message
    assert pub_workspace_problem(source, tmp_path / "packages") == message
    assert pub_workspace_problem(source, tmp_path) is None


def test_a_package_outside_a_workspace_is_no_problem(tmp_path):
    package = tmp_path / "packages" / "app"
    source = _dart_package(package, MEMBER_PUBSPEC)
    assert pub_workspace_problem(source, package) is None
    (tmp_path / "pubspec.yaml").write_text(WORKSPACE_PUBSPEC, encoding="utf-8")
    (package / "pubspec.yaml").write_text("name: app\n# resolution: workspace\n", encoding="utf-8")
    assert pub_workspace_problem(source, package) is None
    loose = tmp_path / "loose" / "tool.dart"
    loose.parent.mkdir()
    loose.write_text("void main() {}\n", encoding="utf-8")
    assert pub_workspace_problem(loose, loose.parent) is None
