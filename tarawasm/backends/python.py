from __future__ import annotations

import keyword
import os
from pathlib import Path

from tarawasm.config import STATE_DIR
from tarawasm.wit import WitFunction, WitInterface, WitWorld

from .base import Command, LanguageBackend
from .base import pascal as base_pascal
from .base import snake as base_snake

BINDINGS = STATE_DIR / "python-bindings"


def snake(name: str) -> str:
    name = base_snake(name)
    return name + "_" if keyword.iskeyword(name) else name


def pascal(name: str) -> str:
    name = base_pascal(name)
    return name + "_" if keyword.iskeyword(name) else name


def _method(function: WitFunction, indent: str = "    ") -> list[str]:
    args = [snake(param.name) for param in function.params if param.name != "self"]
    if function.kind in {"method", "constructor"}:
        signature = ["self", *args]
    elif function.kind == "static":
        signature = ["cls", *args]
    else:
        signature = ["self", *args]
    name = (
        "__init__"
        if function.kind == "constructor"
        else snake(function.name.split(".")[-1])
    )
    lines: list[str] = []
    if function.kind == "static":
        lines.extend(
            [f"{indent}@classmethod", f"{indent}def {name}({', '.join(signature)}):"]
        )
    else:
        lines.append(f"{indent}def {name}({', '.join(signature)}):")
    lines.append(
        f'{indent}    raise NotImplementedError("TODO: implement WIT item {function.name}")'
    )
    return lines


def _exports(interface: WitInterface) -> str:
    if not interface.name:
        return "wit.exports"
    namespace, package = interface.package.split(":")
    name, _, version = package.partition("@")
    if version:
        # componentize-py groups compatible releases by their first nonzero
        # semver component, keeping prerelease and build identifiers intact.
        parts = version.split(".")
        if all(part.isdigit() for part in parts):
            if parts[0] != "0":
                parts = parts[:1]
            elif parts[1] != "0":
                parts = parts[:2]
        name += "_v" + "_".join(parts)
    return f"wit.exports.{snake(namespace)}.{snake(name)}"


def _resource_class(interface: WitInterface, module: str, resource: str) -> list[str]:
    name = pascal(resource)
    lines = [f"    class {name}({module}.{name}):"]
    methods = [f for f in interface.functions if f.resource == resource]
    for method in methods:
        lines.extend(_method(method, "        "))
    if not methods:
        lines.append("        pass")
    return [*lines, ""]


class PythonBackend(LanguageBackend):
    name = "python"
    default_source = Path("main.py")
    required_tools = ("componentize-py",)

    def generate_source(self, world: WitWorld) -> str:
        lines = ["import wit", ""]
        direct = [item.function for item in world.exports if item.function]
        if direct:
            lines.extend(["@wit.guest", "class WitWorld(wit.WorldExports):"])
            for function in direct:
                lines.extend(_method(function))
            lines.append("")
        for item in world.exports:
            interface = item.interface
            if interface is None:
                continue
            name = interface.name or item.name
            module = snake(name)
            resources = sorted(
                t.name for t in interface.types if t.kind == "resource" and t.name
            )
            if not (interface.functions or resources):
                # Type-only exports may lack a generated Python module.
                continue
            exports = _exports(interface)
            lines.append(f"@{exports}.{module}.guest")
            lines.append(f"class {pascal(name)}({exports}.{pascal(name)}):")
            for resource in resources:
                lines.extend(
                    _resource_class(interface, f"{exports}.{module}", resource)
                )
            for resource in resources:
                lines.append(f"    {snake(resource)} = {pascal(resource)}")
            functions = [f for f in interface.functions if f.kind == "freestanding"]
            for function in functions:
                lines.extend(_method(function))
            if not functions and not resources:
                lines.append("    pass")
            lines.append("")
        if not world.exports:
            lines.extend(["# The selected world has no exports.", ""])
        return "\n".join(lines).rstrip() + "\n"

    def bind_command(self, conf, *, world, wit, tool_args):
        return Command(
            (
                "componentize-py",
                f"--wit-path={wit}",
                f"--world={world}",
                *tool_args,
                "bindings",
                str(BINDINGS),
            )
        )

    def build_command(self, conf, *, world, wit, source, output, tool_args):
        # Explicit paths replace componentize-py's default "." search path.
        # Search the selected source first, then project bindings/dependencies.
        python_paths = ["--python-path", str(source.parent), "--python-path", "."]
        persistent = os.environ.get("TARAWASM_PY_SITE_PACKAGES")
        if persistent:
            python_paths.extend(("--python-path", persistent))
        return Command(
            (
                "componentize-py",
                f"--wit-path={wit}",
                f"--world={world}",
                "componentize",
                *python_paths,
                *tool_args,
                source.stem,
                "-o",
                str(output),
            )
        )

    def generated_artifacts(self, conf):
        return (conf.project_root / BINDINGS,)
