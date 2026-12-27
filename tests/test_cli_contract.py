import json
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from tarawasm.backends import backend_names, get_backend
from tarawasm.backends.base import Command
from tarawasm.cli import cli
from tarawasm.config import Config

CALCULATOR_WIT = """package test:calculator@0.1.0;
world calculator { export add: func(a: s32, b: s32) -> s32; }
"""


@pytest.fixture(autouse=True)
def direct_backend_execution(monkeypatch):
    # These tests exercise WIT/backend publication directly. Host onboarding
    # and environment routing are covered independently in test_toolchains.py.
    monkeypatch.setenv("INSIDE_DOCKER", "1")
    monkeypatch.setenv("TARAWASM_TOOLCHAIN_LANGUAGE", "all")


def _write_project(tmp_path: Path, monkeypatch, language: str = "python") -> Config:
    wit = tmp_path / "calculator.wit"
    wit.write_text(CALCULATOR_WIT)
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        cli, ["init", "--lang", language, "--wit", str(wit), "."]
    )
    assert result.exit_code == 0, result.output
    return Config.load(tmp_path)


@pytest.mark.parametrize(
    "language,source",
    [
        ("python", "main.py"),
        ("go", "main.go"),
        ("js", "main.js"),
        ("rust", "src/lib.rs"),
        ("c", "component.c"),
    ],
)
def test_wit_first_init_for_each_backend(tmp_path, monkeypatch, language, source):
    conf = _write_project(tmp_path, monkeypatch, language)
    assert conf.language == language
    assert conf.world == "calculator"
    assert conf.wit_package == "test:calculator@0.1.0"
    assert conf.source == Path(source)
    assert conf.output == Path("dist/calculator.wasm")
    assert conf.resolve_path(conf.source).is_file()


@pytest.mark.parametrize("language", backend_names())
def test_init_existing_skips_starters(tmp_path, monkeypatch, language):
    wit = tmp_path / "calculator.wit"
    wit.write_text(CALCULATOR_WIT)
    root = tmp_path / "project"
    backend = get_backend(language)
    source = root / backend.default_source
    source.parent.mkdir(parents=True)
    source.write_text("user implementation")
    if language == "go":
        (root / "go.mod").write_text("module example.org/calculator\n")

    def unexpected_starter(*args):
        pytest.fail("Existing projects must bypass starter generation")

    monkeypatch.setattr(backend, "initialize_files", unexpected_starter)
    args = ["init", "--existing", "-l", language, "--wit", str(wit), str(root)]
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.output
    conf = Config.load(root)
    assert conf.resolve_path(conf.source) == source
    assert conf.resolve_path(conf.wit_path) == wit
    assert conf.world == "calculator"
    assert source.read_text() == "user implementation"
    if language == "go":
        assert (root / "go.mod").read_text() == "module example.org/calculator\n"
    if language == "c":
        adapter = root / ".tarawasm/build/c/wasi_snapshot_preview1.wasm"
        assert adapter.read_bytes().startswith(b"\0asm")


def test_init_existing_respects_dry_run_and_force(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("calculator.wit").write_text(CALCULATOR_WIT)
    Path("component.c").write_text("custom C")
    config = Path("tarawasm.json")
    config.write_text("old config")
    args = ["init", "--existing", "-l", "c", "--wit", "calculator.wit"]
    runner = CliRunner()
    result = runner.invoke(cli, [*args, "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "create component.c" not in result.output
    assert "wasi_snapshot_preview1.wasm" in result.output
    assert not Path(".tarawasm").exists()
    assert config.read_text() == "old config"
    result = runner.invoke(cli, args)
    assert result.exit_code == 1
    assert "conflict" in result.output
    assert config.read_text() == "old config"
    result = runner.invoke(cli, [*args, "--force"])
    assert result.exit_code == 0, result.output
    assert Config.load().world == "calculator"
    assert Path("component.c").read_text() == "custom C"


def test_init_existing_requires_source_and_rejects_target(tmp_path):
    wit = tmp_path / "calculator.wit"
    wit.write_text(CALCULATOR_WIT)
    project = tmp_path / "project"
    args = ["init", "--existing", "-l", "python", "--wit", str(wit), str(project)]
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 2
    assert "main.py" in result.output
    result = CliRunner().invoke(cli, [*args, "--target", "tarantool"])
    assert result.exit_code == 2
    assert "--target tarantool" in result.output
    assert not project.exists()


def test_init_wasm_file_is_standard_unknown_option(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        cli,
        ["init", "--lang", "python", "--wasm-file", "input.wasm", "project"],
    )
    assert result.exit_code == 2
    assert "No such option '--wasm-file'" in result.output


def test_init_dry_run_does_not_mutate_filesystem(tmp_path, monkeypatch):
    wit = tmp_path / "calculator.wit"
    wit.write_text(CALCULATOR_WIT)
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        cli,
        [
            "init",
            "--lang",
            "python",
            "--wit",
            str(wit),
            "--dry-run",
            "project",
        ],
    )
    assert result.exit_code == 0, result.output
    assert not (tmp_path / "project").exists()
    assert list(tmp_path.iterdir()) == [wit]


def test_init_does_not_overwrite_user_source_even_with_force(tmp_path, monkeypatch):
    conf = _write_project(tmp_path, monkeypatch)
    source = conf.resolve_path(conf.source)
    source.write_text("# user implementation\n")
    result = CliRunner().invoke(
        cli,
        ["init", "--lang", "python", "--wit", "calculator.wit", "--force", "."],
    )
    assert result.exit_code != 0
    assert "Existing source files are never overwritten" in result.output
    assert source.read_text() == "# user implementation\n"


def test_init_ambiguous_world_lists_choices(tmp_path, monkeypatch):
    wit = tmp_path / "multi.wit"
    wit.write_text("package test:multi@0.1.0; world first {} world second {}")
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        cli, ["init", "--lang", "python", "--wit", str(wit), "project"]
    )
    assert result.exit_code != 0
    assert "multiple worlds: first, second" in result.output
    assert not (tmp_path / "project").exists()


def test_bind_uses_backend_and_passthrough(tmp_path, monkeypatch):
    conf = _write_project(tmp_path, monkeypatch)
    captured = {}
    commands = []

    class FakeBackend:
        def validate_bind_world(self, selected):
            pass

        def bind_commands(self, loaded, **kwargs):
            captured.update(kwargs)
            assert loaded == conf
            return (Command(("bind-tool", "--base", *kwargs["tool_args"])),)

    monkeypatch.setattr("tarawasm.cli.Config.load", lambda: conf)
    monkeypatch.setattr("tarawasm.cli.get_backend", lambda _name: FakeBackend())
    monkeypatch.setattr("tarawasm.cli._parse_selected_world", lambda *_args: object())
    monkeypatch.setattr(
        "tarawasm.cli.subprocess.run",
        lambda argv, check, env: commands.append((argv, check)),
    )
    result = CliRunner().invoke(
        cli,
        [
            "bind",
            "--world",
            "calculator",
            "--wit",
            "calculator.wit",
            "--",
            "--flag",
        ],
    )
    assert result.exit_code == 0, result.output
    assert captured == {
        "world": "calculator",
        "wit": tmp_path / "calculator.wit",
        "tool_args": ["--flag"],
    }
    assert commands == [(("bind-tool", "--base", "--flag"), True)]


def test_bind_dry_run_does_not_invoke_tool_or_create_manifest(tmp_path, monkeypatch):
    _write_project(tmp_path, monkeypatch)
    result = CliRunner().invoke(cli, ["bind", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "Running:" in result.output
    assert not (tmp_path / ".tarawasm/artifacts.json").exists()


@pytest.mark.parametrize(
    "command,flag,value",
    [
        (command, flag, value)
        for command in ("bind", "build")
        for flag, value in (("--world", "other"), ("--wit", "other.wit"))
    ]
    + [("build", "--src", "other.rs")],
)
def test_rust_rejects_ignored_overrides(tmp_path, monkeypatch, command, flag, value):
    conf = _write_project(tmp_path, monkeypatch, "rust")
    wit = conf.resolve_path(conf.wit_path)
    wit.write_text(CALCULATOR_WIT + "world other { export other: func(); }\n")
    (tmp_path / "other.wit").write_bytes(wit.read_bytes())
    output = conf.resolve_path(conf.output)
    output.parent.mkdir()
    output.write_bytes(b"previous component")
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    def unexpected_run(*args, **kwargs):
        pytest.fail("Compiler must not run for unsupported Rust overrides")

    # WIT parsing still uses wasm-tools; the command runner must remain unused.
    monkeypatch.setattr("tarawasm.cli._run", unexpected_run)
    result = CliRunner().invoke(cli, [command, flag, value])
    assert result.exit_code == 1
    assert "Rust does not support" in result.output
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}


def test_go_bind_does_not_require_build_time_wasi_imports(tmp_path, monkeypatch):
    _write_project(tmp_path, monkeypatch, "go")
    result = CliRunner().invoke(cli, ["bind", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "wit-bindgen-go" in result.output
    result = CliRunner().invoke(cli, ["build", "--dry-run"])
    assert result.exit_code == 1
    assert "complete versioned wasi:cli/imports" in result.output


def test_component_import_is_first_class_and_does_not_track_original(
    tmp_path, monkeypatch
):
    fixture = (
        Path(__file__).resolve().parents[1] / "examples/python/docs:adder@0.1.0.wasm"
    )
    original = tmp_path / "input.wasm"
    original.write_bytes(fixture.read_bytes())
    project = tmp_path / "project"
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        cli,
        [
            "import",
            "--lang",
            "python",
            "--component",
            str(original),
            "--world",
            "adder",
            str(project),
        ],
    )
    assert result.exit_code == 0, result.output
    conf = Config.load(project)
    assert conf.wit_path == Path(".tarawasm/imported-wit")
    assert conf.wit_package == "docs:adder@0.1.0"
    assert conf.resolve_path(conf.wit_path).is_dir()
    assert (project / ".tarawasm/imported-wit/deps/cli/package.wit").is_file()
    data = json.loads((project / "tarawasm.json").read_text())
    assert "component" not in data
    assert "wasm_file" not in data
    monkeypatch.chdir(project)
    clean_result = CliRunner().invoke(cli, ["clean"])
    assert clean_result.exit_code == 0
    assert original.is_file()


def test_component_import_rejects_core_module_without_creating_project(
    tmp_path, monkeypatch
):
    core = tmp_path / "core.wasm"
    core.write_bytes(b"\x00asm\x01\x00\x00\x00")
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        cli,
        [
            "import",
            "--lang",
            "python",
            "--component",
            str(core),
            "project",
        ],
    )
    assert result.exit_code != 0
    assert "not a WebAssembly Component Model binary" in result.output
    assert not (tmp_path / "project").exists()


@pytest.mark.parametrize("clean", [False, True])
def test_failed_build_preserves_previous_output(tmp_path, monkeypatch, clean):
    conf = _write_project(tmp_path, monkeypatch)
    output = conf.resolve_path(conf.output)
    output.parent.mkdir()
    output.write_bytes(b"previous component")
    from tarawasm.artifacts import ArtifactManifest

    ArtifactManifest(conf.project_root, conf.state_dir).record(output)

    class FailingBackend:
        def validate_world(self, _world):
            return None

        def build_command(self, loaded, **kwargs):
            assert loaded == conf
            return Command(("failing-tool",))

        def finish_build_command(self, *_args, **_kwargs):
            return None

        def locate_artifact(self, _conf, requested):
            return requested

    monkeypatch.setattr("tarawasm.cli.get_backend", lambda _name: FailingBackend())
    monkeypatch.setattr(
        "tarawasm.cli.subprocess.run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            subprocess.CalledProcessError(7, ["failing-tool"])
        ),
    )
    result = CliRunner().invoke(cli, ["build", *(["--clean"] if clean else [])])
    assert result.exit_code != 0
    assert output.read_bytes() == b"previous component"


def test_custom_output_is_manifested_and_cleaned(tmp_path, monkeypatch):
    conf = _write_project(tmp_path, monkeypatch)
    external = tmp_path.parent / f"{tmp_path.name}-custom.wasm"

    class SuccessfulBackend:
        def validate_world(self, _world):
            return None

        def build_command(self, loaded, **kwargs):
            assert loaded == conf
            return Command(("successful-tool", str(kwargs["output"])))

        def finish_build_command(self, *_args, **_kwargs):
            return None

        def locate_artifact(self, _conf, requested):
            return requested

    def fake_run(argv, check, env):
        assert check is True
        Path(argv[1]).parent.mkdir(parents=True, exist_ok=True)
        Path(argv[1]).write_bytes(b"component")

    monkeypatch.setattr("tarawasm.cli.get_backend", lambda _name: SuccessfulBackend())
    monkeypatch.setattr("tarawasm.cli._parse_selected_world", lambda *_args: object())
    monkeypatch.setattr("tarawasm.cli.subprocess.run", fake_run)
    monkeypatch.setattr("tarawasm.cli.WitParser.parse", lambda *_args: object())
    result = CliRunner().invoke(cli, ["build", "--out", str(external)])
    assert result.exit_code == 0, result.output
    assert external.read_bytes() == b"component"
    manifest = json.loads((tmp_path / ".tarawasm/artifacts.json").read_text())
    assert str(external) in manifest["external_artifacts"]
    clean_result = CliRunner().invoke(cli, ["clean"])
    assert clean_result.exit_code == 0
    assert not external.exists()


def test_dependency_resolve_creates_lock_without_build_side_effects(
    tmp_path, monkeypatch
):
    _write_project(tmp_path, monkeypatch)
    result = CliRunner().invoke(cli, ["deps", "resolve"])
    assert result.exit_code == 0, result.output
    assert (tmp_path / "wkg.lock").is_file()
    updated = CliRunner().invoke(cli, ["deps", "update"])
    assert updated.exit_code == 0, updated.output
    listed = CliRunner().invoke(cli, ["deps", "list"])
    assert listed.exit_code == 0
    assert "No locked WIT dependencies" in listed.output


def test_dependency_lock_stays_at_project_root_for_nested_wit(tmp_path, monkeypatch):
    _write_project(tmp_path, monkeypatch)
    (tmp_path / "wit").mkdir()
    (tmp_path / "calculator.wit").rename(tmp_path / "wit/calculator.wit")
    config = json.loads((tmp_path / "tarawasm.json").read_text())
    config["wit"]["path"] = "wit"
    (tmp_path / "tarawasm.json").write_text(json.dumps(config))
    result = CliRunner().invoke(cli, ["deps", "resolve"])
    assert result.exit_code == 0, result.output
    assert (tmp_path / "wkg.lock").is_file()
    assert not (tmp_path / "wit/wkg.lock").exists()
    result = CliRunner().invoke(cli, ["deps", "update"])
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("action", ["resolve", "update"])
def test_failed_dependency_command_restores_previous_lock(
    tmp_path, monkeypatch, action
):
    import click

    _write_project(tmp_path, monkeypatch)
    lock = tmp_path / "wkg.lock"
    lock.write_bytes(b"original lock")

    def fail(command, **_kwargs):
        assert command.argv[:2] == ("wkg", "fetch")
        if action == "update":
            assert not lock.exists()
        lock.write_bytes(b"partial new lock")
        raise click.ClickException("fetch failed")

    monkeypatch.setattr("tarawasm.cli._run", fail)
    result = CliRunner().invoke(cli, ["deps", action])
    assert result.exit_code == 1 and "fetch failed" in result.output
    assert lock.read_bytes() == b"original lock"
    assert not list((tmp_path / ".tarawasm/deps/cache").glob("*.backup"))


@pytest.mark.parametrize("action", ["resolve", "update"])
@pytest.mark.parametrize("root_lock", [False, True])
def test_legacy_dependency_lock_requires_explicit_migration(
    tmp_path, monkeypatch, action, root_lock
):
    _write_project(tmp_path, monkeypatch)
    (tmp_path / "wit").mkdir()
    (tmp_path / "calculator.wit").rename(tmp_path / "wit/calculator.wit")
    config = json.loads((tmp_path / "tarawasm.json").read_text())
    config["wit"]["path"] = "wit"
    (tmp_path / "tarawasm.json").write_text(json.dumps(config))
    legacy = tmp_path / "wit/wkg.lock"
    legacy.write_bytes(b"preserve legacy pins")
    if root_lock:
        (tmp_path / "wkg.lock").write_bytes(b"preserve root pins")
    monkeypatch.setattr(
        "tarawasm.cli._run", lambda *_args, **_kwargs: pytest.fail("must not fetch")
    )
    result = CliRunner().invoke(cli, ["deps", action])
    assert result.exit_code == 1 and "Legacy WIT lock" in result.output
    assert legacy.read_bytes() == b"preserve legacy pins"
    assert (tmp_path / "wkg.lock").exists() == root_lock
    if root_lock:
        assert (tmp_path / "wkg.lock").read_bytes() == b"preserve root pins"


@pytest.mark.parametrize("args", [["--enable"], ["--disable", "unknown"]])
def test_invalid_js_features_fail_before_clean_or_publication(
    tmp_path, monkeypatch, args
):
    conf = _write_project(tmp_path, monkeypatch, "js")
    output = conf.resolve_path(conf.output)
    output.parent.mkdir()
    output.write_bytes(b"previous successful component")
    monkeypatch.setattr(
        "tarawasm.cli._run", lambda *_a, **_kw: pytest.fail("must not run tools")
    )
    result = CliRunner().invoke(cli, ["build", "--clean", "--", *args])
    assert result.exit_code == 1
    assert "requires JS feature names" in result.output
    assert output.read_bytes() == b"previous successful component"
    assert not conf.build_dir.exists()
