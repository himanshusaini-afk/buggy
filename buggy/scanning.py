"""Scan an explicit Python file or directory without importing code for discovery."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field
from pathlib import Path

from .inspection import SourceSyntaxError
from .models import Report
from .prove import Config, investigate_file

__all__ = ["ScanError", "ScanResult", "scan_path"]

_PRUNED = frozenset({
    "__pycache__", "build", "dist", "vendor", "node_modules",
    "env", "venv", "venvs", "virtualenv", "virtualenvs",
})


@dataclass
class ScanError:
    file: str  # file or directory that could not be inspected
    error: str


@dataclass
class ScanResult:
    is_directory: bool
    reports: list[Report] = field(default_factory=list)
    errors: list[ScanError] = field(default_factory=list)


def _excluded_directory(name: str) -> bool:
    return name.startswith(".") or name in _PRUNED


def _python_files(root: Path, errors: list[ScanError]) -> list[Path]:
    """Collect the file list before executing any of the targets."""
    if _excluded_directory(root.resolve().name):
        return []

    def walk_error(exc: OSError) -> None:
        errors.append(ScanError(str(exc.filename or root), str(exc)))

    paths = []
    for directory, dirs, files in os.walk(root, onerror=walk_error, followlinks=False):
        if "pyvenv.cfg" in files:
            dirs.clear()
            continue
        dirs[:] = sorted(name for name in dirs if not _excluded_directory(name))
        for name in files:
            if name.startswith(".") or not name.endswith(".py"):
                continue
            path = Path(directory) / name
            try:
                if stat.S_ISREG(path.lstat().st_mode):  # neither symlinks nor e.g. FIFOs
                    paths.append(path)
            except OSError as exc:
                walk_error(exc)
    return sorted(paths, key=Path.as_posix)


def scan_path(
    path: str | Path,
    *,
    config: Config | None = None,
    preconditions: list[str] | None = None,
    postconditions: list[str] | None = None,
    include_unsupported: bool = False,
) -> ScanResult:
    """Investigate functions with a fresh worker per function and a per-function budget.

    A directory scan orders files by path, then functions by source position.
    Errors inspecting part of the tree are returned separately from function
    reports. An invalid explicit file raises OSError or SourceSyntaxError.
    Runtime skips (e.g. import or construction failures) are always reported.
    Target modules and their imports really execute when a function is tested.
    """
    if path == "":
        raise OSError("scan requires an explicit file or directory")
    root = Path(path)
    mode = root.lstat().st_mode
    if stat.S_ISLNK(mode):
        raise OSError(f"refusing to scan a symbolic link: {root}")
    result = ScanResult(is_directory=stat.S_ISDIR(mode))
    if result.is_directory:
        files = _python_files(root, result.errors)
    elif stat.S_ISREG(mode):
        files = [root]
    else:
        raise OSError(f"expected a regular file or directory: {root}")

    for file in files:
        try:
            result.reports.extend(investigate_file(
                file, config=config, preconditions=preconditions,
                postconditions=postconditions, include_unsupported=include_unsupported,
                reuse_worker=False,
            ))
        except (OSError, SourceSyntaxError) as exc:
            if not result.is_directory:
                raise
            result.errors.append(ScanError(str(file), str(exc)))
    result.errors.sort(key=lambda error: error.file)
    return result
