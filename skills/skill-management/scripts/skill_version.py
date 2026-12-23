#!/usr/bin/env python3
"""Single-source version metadata for skillManage.

The authoritative skill version lives in ``skills/skill-management/VERSION``
and the monotonically increasing App build number in
``skills/skill-management/BUILD``.  Runtime code and the App build script both
read these files instead of carrying hard-coded version strings.
"""

from __future__ import annotations

import re
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parent.parent
VERSION_FILE = SKILL_ROOT / "VERSION"
BUILD_FILE = SKILL_ROOT / "BUILD"

SEMVER_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
BUILD_RE = re.compile(r"^[1-9]\d*$")


def _read_value(path: Path, label: str, pattern: re.Pattern[str]) -> str:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(f"cannot read {label} at {path}: {exc}") from exc
    lines = text.splitlines()
    if len(lines) != 1 or lines[0] != lines[0].strip() or not lines[0]:
        raise RuntimeError(f"{label} at {path} must contain exactly one non-empty line")
    value = lines[0]
    if not pattern.fullmatch(value):
        raise RuntimeError(f"invalid {label} {value!r} in {path}")
    return value


def read_version(root: Path | None = None) -> str:
    base = root or SKILL_ROOT
    return _read_value(Path(base) / "VERSION", "VERSION", SEMVER_RE)


def read_build(root: Path | None = None) -> str:
    base = root or SKILL_ROOT
    return _read_value(Path(base) / "BUILD", "BUILD", BUILD_RE)


def server_version(version: str | None = None) -> str:
    return f"skill-browser/{version or read_version()}"


def version_info(root: Path | None = None) -> dict[str, str]:
    version = read_version(root)
    build = read_build(root)
    return {
        "version": version,
        "build": build,
        "server_version": server_version(version),
        "tag": f"v{version}",
    }
