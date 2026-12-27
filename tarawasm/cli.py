from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from collections.abc import Mapping
from contextlib import contextmanager
from pathlib import Path

import click

from tarawasm.artifacts import ArtifactManifest
from tarawasm.backends import BackendError, backend_names, get_backend
from tarawasm.backends.base import Command
from tarawasm.backends.python import PythonBackend
from tarawasm.config import CONFIG_FILE, IMPORTED_WIT_DIR, Config, ConfigError
from tarawasm.tarantool import CATALOG as TARANTOOL_RELEASES
from tarawasm.tarantool import dependency_locks, host_platform
from tarawasm.toolchains.cli import doctor, toolchain
from tarawasm.toolchains.runtime import command_argv, executable, execution_options
from tarawasm.toolchains.settings import ToolchainError
from tarawasm.wit import WitError, WitParser


@contextmanager
def _project_directory(conf: Config):
    previous = Path.cwd()
    os.chdir(conf.project_root)
    try:
        yield
    finally:
        os.chdir(previous)


def _publish_component(source: Path, destination: Path) -> None:
    # Stage on the destination filesystem: Docker bind mounts and native output
    # paths may be separate devices. Only the final replacement publishes bytes.
    fd, rendered = tempfile.mkstemp(
        prefix=f".{destination.name}.", dir=destination.parent
    )
    os.close(fd)
    staged = Path(rendered)
    try:
        shutil.copyfile(source, staged)
        shutil.copymode(source, staged)
        os.replace(staged, destination)
    finally:
        staged.unlink(missing_ok=True)
    source.unlink(missing_ok=True)


def _fail(error: Exception) -> click.ClickException:
    return click.ClickException(str(error))


def _run(command: Command, *, dry_run: bool = False, check: bool = True) -> None:
    click.echo(f"Running: {shlex.join(command.argv)}")
    if dry_run:
        return
    environment = os.environ.copy()
    environment.update(command.env)
    try:
        subprocess.run(
            command_argv(command.argv),
            check=check,
            env=environment,
        )
    except FileNotFoundError as exc:
        raise click.ClickException(
            f"Required tool '{command.argv[0]}' was not found."
        ) from exc
    except subprocess.CalledProcessError as exc:
        raise click.ClickException(
            f"Command failed with exit code {exc.returncode}: {shlex.join(command.argv)}"
        ) from exc


def _validate_tool_args(tool_args: list[str], common_options: set[str]) -> None:
    for token in tool_args:
        option = token.split("=", 1)[0]
        if token.startswith("-") and option in common_options:
            raise click.ClickException(
                f"Common option '{option}' must be provided before '--'."
            )


def _parse_selected_world(wit: Path, world: str):
    try:
        return WitParser().parse(wit).select_world(world)
    except WitError as exc:
        raise _fail(exc)


def _relative_or_absolute(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return str(path.resolve())


def _config_bytes(conf: Config, root: Path) -> bytes:
    data = {
        "language": conf.language,
        "world": conf.world,
        "wit": {
            "path": _relative_or_absolute(conf.resolve_path(conf.wit_path), root),
            "package": conf.wit_package,
        },
        "source": _relative_or_absolute(conf.resolve_path(conf.source), root),
        "output": _relative_or_absolute(conf.resolve_path(conf.output), root),
    }
    return (json.dumps(data, indent=2) + "\n").encode()


def _install_project_files(
    root: Path,
    files: Mapping[Path, str | bytes],
    *,
    force: bool,
    sources: set[Path],
) -> None:
    conflicts = sorted(path for path in files if (root / path).exists())
    protected_source = any(source in conflicts for source in sources)
    if conflicts and (not force or protected_source):
        rendered = ", ".join(path.as_posix() for path in conflicts)
        suffix = (
            " Existing source files are never overwritten."
            if protected_source
            else " Use --force to replace known generated project files."
        )
        raise click.ClickException(f"Project file conflict(s): {rendered}.{suffix}")

    root.parent.mkdir(parents=True, exist_ok=True)
    staging_parent = root if root.exists() else root.parent
    with tempfile.TemporaryDirectory(
        prefix=".tarawasm-init-", dir=staging_parent
    ) as temporary:
        staging = Path(temporary) / "new"
        backup = Path(temporary) / "backup"
        for relative, content in files.items():
            destination = staging / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                destination.write_bytes(content)
            else:
                destination.write_text(content)
        if not root.exists():
            os.replace(staging, root)
            return
        installed: list[Path] = []
        backed_up: list[Path] = []
        try:
            for relative in files:
                destination = root / relative
                if destination.exists():
                    saved = backup / relative
                    saved.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(destination, saved)
                    backed_up.append(relative)
                destination.parent.mkdir(parents=True, exist_ok=True)
                os.replace(staging / relative, destination)
                installed.append(relative)
        except Exception:
            for relative in reversed(installed):
                (root / relative).unlink(missing_ok=True)
            for relative in reversed(backed_up):
                destination = root / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                os.replace(backup / relative, destination)
            raise


@click.group()
@click.option("--non-interactive", is_flag=True, help="Never prompt for setup.")
def cli(non_interactive: bool = False) -> None:
    """Build WebAssembly components from WIT contracts."""


cli.add_command(toolchain)
cli.add_command(doctor)


@cli.command(
    name="_csharp",
    hidden=True,
    context_settings={"ignore_unknown_options": True, "help_option_names": []},
)
@click.argument("arguments", nargs=-1, type=click.UNPROCESSED)
def csharp_tool(arguments):
    """Internal argv driver, usable by both Python and the standalone binary."""
    from tarawasm.csharp import main

    try:
        main(list(arguments))
    except (BackendError, OSError, ValueError) as exc:
        raise _fail(exc)


@cli.command()
@click.option(
    "--lang", "language", "-l", required=True, type=click.Choice(backend_names())
)
@click.option(
    "--wit",
    "wit_path",
    type=click.Path(path_type=Path, exists=True),
    help="WIT file or package directory.",
)
@click.option("--target", type=click.Choice(["tarantool"]))
@click.option(
    "--tarantool-wasm-version",
    default=None,
    help=f"Verified release (default: {TARANTOOL_RELEASES['default']}; available: {', '.join(TARANTOOL_RELEASES['releases'])}).",
)
@click.option(
    "--runtime-platform",
    type=click.Choice(["macos-arm64", "linux-x86_64"]),
    default=host_platform,
    help="Runtime platform (defaults to the CLI host, independently of the compiler).",
)
@click.option(
    "--sdk-only", is_flag=True, help="Prepare the SDK without a native runtime."
)
@click.option(
    "--world", help="World to create or implement; inferred from supplied WIT."
)
@click.option(
    "--package", "wit_package", help="Package name for generated Tarantool WIT."
)
@click.option(
    "--existing",
    is_flag=True,
    help="Use the default source file in PROJECT_DIR and skip starter generation.",
)
@click.option("--force", is_flag=True, help="Replace known generated project files.")
@click.option(
    "--dry-run", is_flag=True, help="Validate and show files without writing."
)
@click.argument("project_dir", type=click.Path(path_type=Path), default=Path("."))
@execution_options
def init(
    language: str,
    wit_path: Path | None,
    world: str | None,
    force: bool,
    dry_run: bool,
    project_dir: Path,
    target: str | None = None,
    tarantool_wasm_version: str | None = None,
    runtime_platform: str | None = None,
    sdk_only: bool = False,
    wit_package: str | None = None,
    existing: bool = False,
) -> None:
    """Create a project directly from a WIT contract."""
    if target == "tarantool":
        if existing:
            raise click.UsageError("Cannot combine --existing with --target tarantool.")
        from tarawasm import tarantool

        root = project_dir.expanduser().resolve()
        version = (
            tarantool.CATALOG["default"]
            if tarantool_wasm_version is None
            else tarantool_wasm_version
        )
        try:
            tarantool.release(version)
            if wit_package is not None and wit_path:
                raise BackendError(
                    "Use --package only when generating WIT, without --wit."
                )
        except BackendError as exc:
            raise _fail(exc)
        if dry_run:
            click.echo(
                f"Would prepare Tarantool-Wasm {version} "
                f"for {language} in {root}; runtime: {'none' if sdk_only else runtime_platform}."
            )
            return
        try:
            tarantool_files = tarantool.project_files(
                language,
                wit=wit_path,
                world=world,
                version=version,
                package=wit_package,
                runtime_platform=runtime_platform,
                sdk_only=sdk_only,
            )
            # Environment inputs and user source are protected even with --force.
            tarantool.check_destinations(root, tarantool_files)
            _install_project_files(
                root, tarantool_files, force=False, sources=set(tarantool_files)
            )
        except (BackendError, WitError, OSError, subprocess.CalledProcessError) as exc:
            raise _fail(exc)
        click.echo(
            f"Tarantool project prepared in {root}. Run tarawasm bind, then tarawasm build."
        )
        return
    if tarantool_wasm_version is not None or sdk_only or wit_package is not None:
        raise click.UsageError("Tarantool options require --target tarantool.")
    if wit_path is None:
        raise click.UsageError("Missing option '--wit' (or select --target tarantool).")
    try:
        document = WitParser().parse(wit_path)
        selected = document.select_world(world)
        backend = get_backend(language)
    except (WitError, BackendError) as exc:
        raise _fail(exc)

    root = project_dir.expanduser().resolve()
    source = backend.default_source
    if existing and not (root / source).is_file():
        raise click.UsageError(
            f"--existing requires a source file at '{root / source}'."
        )
    output = Path("dist") / f"{selected.name}.wasm"
    conf = Config(
        language=language,
        world=selected.name,
        wit_path=wit_path.resolve(),
        wit_package=selected.package,
        source=source,
        output=output,
        config_path=root / CONFIG_FILE,
    )
    try:
        files = (
            backend.support_files()
            if existing
            else backend.initialize_files(selected, wit_path.resolve(), root)
        )
    except (BackendError, OSError) as exc:
        raise _fail(exc)
    files[Path(CONFIG_FILE)] = _config_bytes(conf, root)
    click.echo(
        f"Project: {root}\nLanguage: {language}\n"
        f"WIT package: {selected.package}\nWorld: {selected.name}"
    )
    for relative in sorted(files):
        click.echo(f"  create {relative.as_posix()}")
    if dry_run:
        click.echo("Dry run: no files were created.")
        return
    source_paths = {
        path
        for path in files
        if path.suffix
        in {".py", ".go", ".js", ".rs", ".c", ".cc", ".cpp", ".cs", ".csproj"}
        or path.name in {"global.json", "nuget.config", "packages.lock.json"}
    }
    _install_project_files(root, files, force=force, sources=source_paths)
    click.echo(f"Configuration saved to '{root / CONFIG_FILE}'.")


@cli.group(name="tarantool")
def tarantool_commands() -> None:
    """Prepare Tarantool SDK/runtime inputs; execution belongs to the application."""


@tarantool_commands.command(name="setup")
@click.option(
    "--runtime-platform",
    type=click.Choice(["macos-arm64", "linux-x86_64"]),
    default=None,
)
@click.option("--sdk-only", is_flag=True)
@click.option(
    "--upgrade", is_flag=True, help="Explicitly replace a managed runtime platform."
)
@click.option("--dry-run", is_flag=True)
def tarantool_setup(
    runtime_platform: str | None, sdk_only: bool, upgrade: bool, dry_run: bool
) -> None:
    """Restore project-local SDK files and install the native wasm library."""
    from tarawasm import tarantool

    try:
        conf = Config.load()
        lock_path = conf.project_root / tarantool.LOCK
        if not lock_path.is_file():
            raise BackendError("Initialize this project with --target tarantool first.")
        previous = tarantool.locked_files(conf, verify=False)
        assert previous is not None
        if sdk_only and runtime_platform:
            raise BackendError("Use --sdk-only or --runtime-platform, not both.")
        selected = (
            None if sdk_only else (runtime_platform or previous["runtime_platform"])
        )
        if selected != previous.get("runtime_platform") and not upgrade:
            raise BackendError(
                "Changing the locked runtime platform requires --upgrade."
            )
        if dry_run:
            click.echo(
                f"Would restore Tarantool-Wasm {previous['version']}; runtime: {selected}."
            )
            return
        tarantool.check_destinations(
            conf.project_root,
            {Path(p): b"" for p in [*previous["files"], str(tarantool.LOCK)]},
        )
        if selected == previous["runtime_platform"] and all(
            (conf.project_root / path).is_file()
            and hashlib.sha256((conf.project_root / path).read_bytes()).hexdigest()
            == checksum
            for path, checksum in previous["files"].items()
        ):
            click.echo("Tarantool SDK/runtime inputs are already ready.")
            return
        files = tarantool.environment_files(
            conf.language, selected, previous["version"]
        )
        tarantool.check_destinations(conf.project_root, files)
        updates = {}
        for relative, content in files.items():
            destination = conf.project_root / relative
            if destination.exists():
                current = destination.read_bytes()
                if current == content:
                    continue
                expected = previous.get("files", {}).get(str(relative))
                if (
                    relative != tarantool.LOCK
                    and hashlib.sha256(current).hexdigest() != expected
                ):
                    raise BackendError(
                        f"Refusing to replace modified or unmanaged file: {relative}."
                    )
            updates[relative] = content
        _install_project_files(conf.project_root, updates, force=True, sources=set())
    except (ConfigError, BackendError, OSError, ValueError, ToolchainError) as exc:
        raise _fail(exc)
    click.echo(
        "Tarantool SDK/runtime inputs are ready. Application files were preserved."
    )


@cli.command(name="import")
@click.option(
    "--lang", "language", "-l", required=True, type=click.Choice(backend_names())
)
@click.option(
    "--component",
    required=True,
    type=click.Path(path_type=Path, exists=True, dir_okay=False),
    help="Existing WebAssembly component to import.",
)
@click.option(
    "--world", help="World to implement; inferred when the component has one."
)
@click.option("--force", is_flag=True, help="Replace known generated project files.")
@click.option(
    "--dry-run", is_flag=True, help="Validate and show files without writing."
)
@click.argument("project_dir", type=click.Path(path_type=Path), default=Path("."))
@execution_options
def import_component(
    language: str,
    component: Path,
    world: str | None,
    force: bool,
    dry_run: bool,
    project_dir: Path,
) -> None:
    """Create a project by importing an existing WebAssembly component."""
    root = project_dir.expanduser().resolve()
    with tempfile.TemporaryDirectory(prefix="tarawasm-import-") as temporary:
        extracted = Path(temporary) / "wit"
        try:
            result = subprocess.run(
                (
                    executable("wasm-tools"),
                    "component",
                    "wit",
                    str(component.resolve()),
                    "--out-dir",
                    str(extracted),
                ),
                check=False,
                capture_output=True,
                text=True,
            )
        except FileNotFoundError as exc:
            raise click.ClickException(
                "Required tool 'wasm-tools' was not found."
            ) from exc
        if result.returncode != 0:
            reason = result.stderr.strip() or result.stdout.strip() or "unknown error"
            raise click.ClickException(
                f"'{component}' is not a WebAssembly Component Model binary: {reason}"
            )
        try:
            document = WitParser().parse(extracted)
            selected = document.select_world(world)
            backend = get_backend(language)
        except (WitError, BackendError) as exc:
            raise _fail(exc)

        final_wit = root / IMPORTED_WIT_DIR
        conf = Config(
            language=language,
            world=selected.name,
            wit_path=final_wit,
            wit_package=selected.package,
            source=backend.default_source,
            output=Path("dist") / f"{selected.name}.wasm",
            config_path=root / CONFIG_FILE,
        )
        try:
            files = backend.initialize_from_import(selected, extracted, final_wit, root)
        except (BackendError, OSError) as exc:
            raise _fail(exc)
        for source_file in extracted.rglob("*"):
            if source_file.is_file():
                relative = source_file.relative_to(extracted)
                if relative.parent == Path("deps") and relative.suffix == ".wit":
                    relative = relative.parent / relative.stem / "package.wit"
                files[IMPORTED_WIT_DIR / relative] = source_file.read_bytes()
        files[Path(CONFIG_FILE)] = _config_bytes(conf, root)

        click.echo(
            f"Project: {root}\nLanguage: {language}\n"
            f"Imported component: {component.resolve()}\n"
            f"WIT package: {selected.package}\nWorld: {selected.name}"
        )
        for relative in sorted(files):
            click.echo(f"  create {relative.as_posix()}")
        if dry_run:
            click.echo("Dry run: no files were created.")
            return
        source_paths = {
            path
            for path in files
            if (
                path.suffix
                in {".py", ".go", ".js", ".rs", ".c", ".cc", ".cpp", ".cs", ".csproj"}
                or path.name in {"global.json", "nuget.config", "packages.lock.json"}
            )
            and IMPORTED_WIT_DIR not in path.parents
        }
        _install_project_files(root, files, force=force, sources=source_paths)
    click.echo(f"Configuration saved to '{root / CONFIG_FILE}'.")


@cli.command()
def clean() -> None:
    """Remove only artifacts tracked by tarawasm."""
    try:
        conf = Config.load()
    except ConfigError as exc:
        raise _fail(exc)
    removed = ArtifactManifest(conf.project_root, conf.state_dir).clean()
    click.echo(
        f"Removed {len(removed)} tracked artifact(s) for "
        f"{conf.language} world '{conf.world}'."
    )


@cli.group()
def deps() -> None:
    """Manage reproducible WIT dependencies with wkg."""


def _dependency_paths(conf: Config) -> tuple[Path, Path, Path]:
    wit = conf.resolve_path(conf.wit_path)
    wit_dir = wit if wit.is_dir() else wit.parent
    root_lock = conf.project_root / "wkg.lock"
    legacy_lock = wit_dir / "wkg.lock"
    lock = (
        legacy_lock
        if legacy_lock != root_lock
        and (legacy_lock.exists() or legacy_lock.is_symlink())
        else root_lock
    )
    return wit_dir, lock, conf.state_dir / "deps/cache"


def _run_dependency_command(action: str, *, dry_run: bool) -> None:
    try:
        conf = Config.load()
    except ConfigError as exc:
        raise _fail(exc)
    wit_dir, lock, cache = _dependency_paths(conf)
    if lock != conf.project_root / "wkg.lock":
        raise click.ClickException(
            f"Legacy WIT lock found at {lock}. Explicitly migrate/reconcile it with {conf.project_root / 'wkg.lock'} before resolving or updating dependencies."
        )
    # wkg 0.16.1 update ends with an upstream todo!() panic. Explicit updates
    # use fetch with a fresh lock instead; failed commands restore the old lock.
    command = Command(("wkg", "fetch", str(wit_dir), "--cache", str(cache)))
    if action == "update":
        click.echo("Explicit update: regenerate wkg.lock.")
    if dry_run:
        _run(command, dry_run=True)
        return
    if lock.is_symlink():
        raise click.ClickException("Refusing to replace a symlinked wkg.lock.")
    cache.mkdir(parents=True, exist_ok=True)
    previous_lock = lock.read_bytes() if lock.is_file() else None
    backup = None
    retain_backup = False
    if previous_lock is not None:
        descriptor, saved = tempfile.mkstemp(
            prefix="wkg-lock-", suffix=".backup", dir=cache
        )
        os.close(descriptor)
        backup = Path(saved)
        try:
            shutil.copy2(lock, backup)
        except BaseException:
            backup.unlink(missing_ok=True)
            raise
    try:
        if action == "update" and previous_lock is not None:
            lock.unlink()
        with _project_directory(conf):
            _run(command)
        if action == "fetch" and previous_lock is not None:
            current_lock = lock.read_bytes() if lock.is_file() else None
            if current_lock != previous_lock:
                raise click.ClickException(
                    "WIT dependencies differ from wkg.lock. "
                    "Run `tarawasm deps update` to update them explicitly."
                )
    except BaseException:
        if backup is not None:
            try:
                _publish_component(backup, lock)
            except BaseException as exc:
                retain_backup = True
                raise click.ClickException(
                    f"Cannot restore wkg.lock; recover it from {backup}: {exc}"
                ) from exc
        else:
            lock.unlink(missing_ok=True)
        raise
    finally:
        if backup is not None and not retain_backup:
            backup.unlink(missing_ok=True)


@deps.command(name="resolve")
@click.option("--dry-run", is_flag=True)
@execution_options
def deps_resolve(dry_run: bool) -> None:
    """Fetch dependencies pinned by wkg.lock, or create the initial lock."""
    _run_dependency_command("fetch", dry_run=dry_run)


@deps.command(name="update")
@click.option("--dry-run", is_flag=True)
@execution_options
def deps_update(dry_run: bool) -> None:
    """Explicitly update dependencies and wkg.lock."""
    _run_dependency_command("update", dry_run=dry_run)


@deps.command(name="list")
def deps_list() -> None:
    """List packages pinned in wkg.lock."""
    try:
        conf = Config.load()
    except ConfigError as exc:
        raise _fail(exc)
    _, lock, _ = _dependency_paths(conf)
    if not lock.is_file():
        raise click.ClickException(
            f"Dependency lock '{lock}' does not exist. Run `tarawasm deps resolve`."
        )
    text = lock.read_text()
    packages = re.findall(r'name\s*=\s*"([^"]+)"[\s\S]*?version\s*=\s*"([^"]+)"', text)
    if not packages:
        click.echo("No locked WIT dependencies.")
        return
    for name, version in packages:
        click.echo(f"{name}@{version}")


@cli.command()
@click.option("--world", help="Override the configured world for this run.")
@click.option("--wit", "wit_path", type=click.Path(path_type=Path))
@click.option("--tool-help", is_flag=True)
@click.option("--dry-run", is_flag=True)
@click.argument("tool_args", nargs=-1, type=click.UNPROCESSED)
@execution_options
def bind(
    world: str | None,
    wit_path: Path | None,
    tool_help: bool,
    dry_run: bool,
    tool_args: tuple[str, ...],
) -> None:
    """Generate language bindings from WIT."""
    _validate_tool_args(
        list(tool_args), {"--world", "--wit", "--tool-help", "--dry-run"}
    )
    try:
        conf = Config.load()
        backend = get_backend(conf.language)
    except (ConfigError, BackendError) as exc:
        raise _fail(exc)
    resolved_world = world or conf.world
    resolved_wit = conf.resolve_path(wit_path or conf.wit_path)
    selected = _parse_selected_world(resolved_wit, resolved_world)
    try:
        backend.validate_bind_world(selected)
        commands = backend.bind_commands(
            conf,
            world=resolved_world,
            wit=resolved_wit,
            tool_args=list(tool_args),
        )
        from tarawasm.tarantool import bind_commands

        commands = bind_commands(conf, commands)
    except BackendError as exc:
        raise _fail(exc)
    if tool_help:
        command = commands[-1]
        _run(Command((*command.argv, "--help"), command.env), check=False)
        return
    with _project_directory(conf):
        manifest = ArtifactManifest(conf.project_root, conf.state_dir)
        # componentize-py refuses an existing package. Remove only the
        # generated IDE stubs, never the project's wit/ directory.
        if isinstance(backend, PythonBackend) and not dry_run:
            for stubs in backend.generated_artifacts(conf):
                if stubs.is_dir():
                    manifest.clean(directory=stubs)
        before = manifest.snapshot()
        try:
            with dependency_locks(conf):
                for command in commands:
                    _run(command, dry_run=dry_run)
        except BackendError as exc:
            raise _fail(exc)
        finally:
            if not dry_run:
                manifest.record_created_since(before)


@cli.command()
@click.option("--world", help="Override the configured world for this run.")
@click.option("--wit", "wit_path", type=click.Path(path_type=Path))
@click.option("--src", "source", type=click.Path(path_type=Path))
@click.option("--out", "output", type=click.Path(path_type=Path))
@click.option(
    "--clean",
    "run_clean",
    is_flag=True,
    help="Remove tracked build intermediates before rebuilding.",
)
@click.option("--tool-help", is_flag=True)
@click.option("--dry-run", is_flag=True)
@click.argument("tool_args", nargs=-1, type=click.UNPROCESSED)
@execution_options
def build(
    world: str | None,
    wit_path: Path | None,
    source: Path | None,
    output: Path | None,
    run_clean: bool,
    tool_help: bool,
    dry_run: bool,
    tool_args: tuple[str, ...],
) -> None:
    """Build and atomically publish a verified WebAssembly component."""
    _validate_tool_args(
        list(tool_args),
        {"--world", "--wit", "--src", "--out", "--clean", "--tool-help", "--dry-run"},
    )
    try:
        conf = Config.load()
        backend = get_backend(conf.language)
    except (ConfigError, BackendError) as exc:
        raise _fail(exc)
    resolved_world = world or conf.world
    resolved_wit = conf.resolve_path(wit_path or conf.wit_path)
    resolved_source = conf.resolve_path(source or conf.source)
    resolved_output = conf.resolve_path(output or conf.output)
    selected_world = _parse_selected_world(resolved_wit, resolved_world)
    try:
        backend.validate_world(selected_world)
    except BackendError as exc:
        raise _fail(exc)
    temporary_output = conf.build_dir / "publish" / f"{resolved_world}.wasm"
    try:
        from tarawasm.tarantool import build_command, postprocess_commands

        command = build_command(
            backend,
            conf,
            world=resolved_world,
            wit=resolved_wit,
            source=resolved_source,
            output=temporary_output,
            tool_args=list(tool_args),
        )
    except BackendError as exc:
        raise _fail(exc)
    if tool_help:
        _run(Command((*command.argv, "--help"), command.env), check=False)
        return
    with _project_directory(conf):
        manifest = ArtifactManifest(conf.project_root, conf.state_dir)
        if run_clean and not dry_run:
            manifest.clean(directory=conf.build_dir, preserve=resolved_output)
        before = manifest.snapshot()
        if dry_run:
            _run(command, dry_run=True)
            finish = backend.finish_build_command(
                conf, world=resolved_world, output=temporary_output
            )
            if finish:
                _run(finish, dry_run=True)
            for postprocess in postprocess_commands(conf, temporary_output):
                _run(postprocess, dry_run=True)
            click.echo(f"Would publish verified component to {resolved_output}")
            return
        temporary_output.parent.mkdir(parents=True, exist_ok=True)
        temporary_output.unlink(missing_ok=True)
        try:
            with dependency_locks(conf):
                _run(command)
                finish = backend.finish_build_command(
                    conf, world=resolved_world, output=temporary_output
                )
                if finish:
                    _run(finish)
                built = backend.locate_artifact(conf, temporary_output)
                if built != temporary_output:
                    if not built.is_file():
                        raise click.ClickException(
                            f"Build artifact '{built}' was not created."
                        )
                    shutil.copyfile(built, temporary_output)
                if not temporary_output.is_file():
                    raise click.ClickException(
                        f"Build did not create expected artifact '{temporary_output}'."
                    )
                for postprocess in postprocess_commands(conf, temporary_output):
                    _run(postprocess)
                try:
                    WitParser().parse(temporary_output)
                except WitError as exc:
                    raise click.ClickException(
                        f"Build output is not a valid WebAssembly component: {exc}"
                    ) from exc
            resolved_output.parent.mkdir(parents=True, exist_ok=True)
            _publish_component(temporary_output, resolved_output)
            manifest.record(resolved_output)
            click.echo(f"Built {resolved_output}")
        except BackendError as exc:
            raise _fail(exc)
        finally:
            manifest.record_created_since(before)


@cli.command(
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
    add_help_option=False,
)
@click.argument("wasm")
@click.pass_context
@execution_options
def strip(ctx: click.Context, wasm: str) -> None:
    """Remove custom sections from a WebAssembly file."""
    output_flag_present = any(arg in ctx.args for arg in ("--output", "-o"))
    default_output = (
        ["--output", f"{wasm.rsplit('.', 1)[0]}.strip.wasm"]
        if not output_flag_present
        else []
    )
    _run(Command(("wasm-tools", "strip", wasm, *default_output, *ctx.args)))


@cli.command(name="all")
@click.pass_context
@execution_options
def all_commands(ctx: click.Context) -> None:
    """Run clean, bind, and build."""
    ctx.invoke(clean)
    ctx.invoke(bind)
    ctx.invoke(build)
    conf = Config.load()
    click.echo(f"{conf.resolve_path(conf.output)} is ready")


if __name__ == "__main__":
    cli()
