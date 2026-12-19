"""Shared checks for the application's installed file layout."""

from __future__ import annotations

import ast
from pathlib import Path
import re
import shlex

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "simple_network_dashboard"
PACKAGE_DIR = ROOT / PACKAGE
ENTRY_POINTS = ("__main__.py", "auth.py")
LOOSE_RUNTIME_FILES = ("snd-reset-password", "requirements.txt", "uninstall.sh")

_FUNCTION = re.compile(r"^copy_application_files\(\) \{\n(.*?)^\}", re.MULTILINE | re.DOTALL)
_STAGING_DESTINATION = "$staged_package"


def parse_copy_lines(installer_text: str) -> tuple[list[str], list[str]]:
    """Validate the README copy and return the loose files and package copy.

    The parser accepts only ``cp`` and ``install`` commands with exact source names and
    destinations, written either plainly or as ``if ! cp ...; then``.
    Unsupported shell forms fail rather than being guessed.
    """
    installer_text = installer_text.replace("\r\n", "\n")
    match = _FUNCTION.search(installer_text)
    assert match, "install.sh has no copy_application_files function"
    body = match.group(1)
    assert "\\\n" not in body, "copy_application_files uses a line continuation, which this test does not parse"

    copy_lines = []
    for line in body.splitlines():
        tokens = shlex.split(line, comments=True)
        if tokens[:3] in (["if", "!", "cp"], ["if", "!", "install"]):
            assert tokens[-1] == "then" and tokens[-2].endswith(";"), f"unsupported guarded copy line: {line.strip()}"
            tokens = tokens[2:-1]
            tokens[-1] = tokens[-1].removesuffix(";")
        if tokens and tokens[0] in ("cp", "install"):
            copy_lines.append(tokens)
    loose_lines = [line for line in copy_lines if line[0] == "install"]
    package_line = next((line for line in copy_lines if line[-1] == _STAGING_DESTINATION), None)
    assert loose_lines and package_line, "copy_application_files must copy loose runtime files and the package folder"
    expected_loose = [
        ["install", "-o", "root", "-g", "root", "-m", mode, name, f"$APP_DIR/{name}"]
        for name, mode in zip(LOOSE_RUNTIME_FILES, ("0755", "0644", "0755"), strict=True)
    ]
    assert loose_lines == expected_loose, "loose runtime installs must match the installed files, ownership, and modes"
    assert sum(line[-1] == _STAGING_DESTINATION for line in copy_lines) == 1, "copy_application_files must have one staged package copy"
    assert package_line[1:-1] == ["-R", "--no-preserve=ownership", PACKAGE], "package copy line must use cp -R --no-preserve=ownership"
    readme_line = ["cp", "--no-preserve=ownership", "README.txt", f"{_STAGING_DESTINATION}/README.txt"]
    assert copy_lines == [*loose_lines, package_line, readme_line], "expected only the loose-file, package, and staged README copies in order"
    return [line[-2] for line in loose_lines], package_line[1:-1]


def installer_copy_list() -> list[str]:
    """The loose runtime files install.sh copies into the install folder."""
    loose_files, _ = parse_copy_lines((ROOT / "install.sh").read_text(encoding="utf-8"))
    return loose_files


def app_modules() -> set[str]:
    """Return package modules reachable from the installed entry points."""
    package_modules = {path.stem for path in PACKAGE_DIR.glob("*.py")}
    found: set[str] = set()
    pending = list(ENTRY_POINTS)
    while pending:
        filename = pending.pop()
        if filename in found:
            continue
        found.add(filename)
        tree = ast.parse((PACKAGE_DIR / filename).read_text(encoding="utf-8"), filename=filename)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                assert node.level == 0, f"{filename} uses a relative import, which this test does not follow"
                names = [node.module]
            else:
                continue
            for name in names:
                assert name is not None, f"{filename} has an import without a module name"
                parts = name.split(".")
                if parts[0] == PACKAGE and len(parts) > 1:
                    module = parts[1]
                    assert module in package_modules, f"{filename} imports missing package module {name}"
                    pending.append(f"{module}.py")
    return found
