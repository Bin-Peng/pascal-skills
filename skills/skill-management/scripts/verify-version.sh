#!/usr/bin/env bash
# verify-version.sh — assert skillManage version, build, server, App and git
# release metadata all agree with the single source in VERSION and BUILD.
#
# Usage:
#   ./verify-version.sh                      validate sources + built/installed App
#   ./verify-version.sh --git                also validate local/remote tag metadata
#   ./verify-version.sh --app PATH           validate a specific .app bundle
#   ./verify-version.sh --installed-app PATH validate an installed App alongside source
#
# Exit codes: 0 all checked metadata agrees; 1 a mismatch or invalid source.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MANAGE_DIR="${SCRIPT_DIR}/skillManage"
SKILL_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
REPO_ROOT="$(cd "${SKILL_ROOT}/../.." && pwd)"

CHECK_GIT=0
APP_PATH=""
INSTALLED_APP=""
while [[ $# -gt 0 ]]; do
	case "$1" in
		--git) CHECK_GIT=1; shift ;;
		--app) APP_PATH="${2:?--app requires a path}"; shift 2 ;;
		--installed-app) INSTALLED_APP="${2:?--installed-app requires a path}"; shift 2 ;;
		-h|--help) sed -n '2,12p' "${BASH_SOURCE[0]}"; exit 0 ;;
		*) echo "unknown option: $1" >&2; exit 2 ;;
	esac
done

python3 -B - "${SKILL_ROOT}" "${MANAGE_DIR}" "${REPO_ROOT}" "${CHECK_GIT}" "${APP_PATH}" "${INSTALLED_APP}" <<'PY'
from __future__ import annotations

import json
import importlib.util
import plistlib
import re
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path

skill_root = Path(sys.argv[1]).resolve()
manage_dir = Path(sys.argv[2]).resolve()
repo_root = Path(sys.argv[3]).resolve()
check_git = sys.argv[4] == "1"
app_path = Path(sys.argv[5]).resolve() if sys.argv[5] else None
installed_app = Path(sys.argv[6]).resolve() if sys.argv[6] else None

errors: list[str] = []


def check(name: str, actual: object, expected: object) -> None:
    if actual != expected:
        errors.append(f"{name}: expected {expected!r}, got {actual!r}")
    else:
        print(f"ok   {name}: {actual}")


def fail(message: str) -> None:
    errors.append(message)


version_file = skill_root / "VERSION"
build_file = skill_root / "BUILD"
try:
    version_lines = version_file.read_text(encoding="utf-8").splitlines()
    build_lines = build_file.read_text(encoding="utf-8").splitlines()
except OSError as exc:
    raise SystemExit(f"missing version source: {exc}")

if len(version_lines) != 1 or not re.fullmatch(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)", version_lines[0]):
    fail(f"VERSION must contain one semver line, got {version_lines!r}")
    version = ""
else:
    version = version_lines[0]
if len(build_lines) != 1 or not re.fullmatch(r"[1-9]\d*", build_lines[0]):
    fail(f"BUILD must contain one positive integer line, got {build_lines!r}")
    build = ""
else:
    build = build_lines[0]

if version and build:
    check("VERSION", version, version)
    check("BUILD", build, build)

scripts_dir = skill_root / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))
import skill_version  # noqa: E402
import skill_market  # noqa: E402

spec = importlib.util.spec_from_file_location("skill_browser_under_test", scripts_dir / "skill-browser.py")
skill_browser = importlib.util.module_from_spec(spec)
spec.loader.exec_module(skill_browser)

expected_server = f"skill-browser/{version}"
check("skill_version.server_version", skill_version.server_version(version), expected_server)
check("skill_browser.Handler.server_version", skill_browser.Handler.server_version, expected_server)
check("skill_browser.SERVER_VERSION", skill_browser.SERVER_VERSION, expected_server)
check("skill_market.UA version", skill_market.UA, f"skillManage-market/{version} (+local skill-browser)")

# Template must carry placeholders, not stale hard-coded values.
template = plistlib.loads((manage_dir / "Info.plist").read_bytes())
check("Info.plist template ShortVersion placeholder", template.get("CFBundleShortVersionString"), "__SKILL_VERSION__")
check("Info.plist template Build placeholder", template.get("CFBundleVersion"), "__SKILL_BUILD__")
build_script = (manage_dir / "build.sh").read_text(encoding="utf-8")
if "SKILL_VERSION=" not in build_script or "SKILL_BUILD=" not in build_script:
    fail("build.sh does not read VERSION and BUILD")
if "CFBundleShortVersionString" not in build_script or "CFBundleVersion" not in build_script:
    fail("build.sh does not inject CFBundleShortVersionString/CFBundleVersion")


def check_bundle(label: str, bundle: Path) -> None:
    plist_path = bundle / "Contents" / "Info.plist"
    if not plist_path.is_file():
        fail(f"{label}: missing {plist_path}")
        return
    try:
        info = plistlib.loads(plist_path.read_bytes())
    except Exception as exc:
        fail(f"{label}: unreadable {plist_path}: {exc}")
        return
    check(f"{label} CFBundleShortVersionString", info.get("CFBundleShortVersionString"), version)
    check(f"{label} CFBundleVersion", info.get("CFBundleVersion"), build)


if app_path is not None:
    check_bundle("App", app_path)
elif (manage_dir / "build" / "skillManage.app").exists():
    check_bundle("built App", manage_dir / "build" / "skillManage.app")
else:
    print("skip built App: ./build/skillManage.app not present (pass --app to check another)")

if installed_app is not None:
    check_bundle("installed App", installed_app)

# Live HTTP metadata from the real loopback handler (no external network).
server = skill_browser.Server(("127.0.0.1", 0), skill_browser.Handler, "verify-token")
port = server.server_address[1]
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()
try:
    for route in ("/api/version", "/api/health"):
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{route}", timeout=5) as response:
            payload = json.loads(response.read().decode("utf-8"))
            check(f"HTTP {route} version", payload.get("version"), version)
            check(f"HTTP {route} build", payload.get("build"), int(build))
            check(f"HTTP {route} server", payload.get("server"), expected_server)
            check(f"HTTP {route} Server header", response.headers.get("Server"), expected_server)
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as response:
        check("HTTP / Server header", response.headers.get("Server"), expected_server)
finally:
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)

if check_git:
    def git(*args: str) -> str:
        result = subprocess.run(["git", "-C", str(repo_root), *args], capture_output=True, text=True)
        if result.returncode != 0:
            fail(f"git {' '.join(args)} failed: {result.stderr.strip()}")
            return ""
        return result.stdout.strip()

    tag = f"v{version}"
    local_tags = git("tag", "--list", tag)
    check(f"git tag {tag}", local_tags, tag)
    tag_commit = git("rev-list", "-n", "1", tag)
    main_commit = git("rev-parse", "refs/heads/main")
    check("tag points at main", tag_commit, main_commit)
    current_branch = git("rev-parse", "--abbrev-ref", "HEAD")
    if current_branch == "main":
        check("tag points at HEAD", tag_commit, git("rev-parse", "HEAD"))
    else:
        print(f"note: current branch is {current_branch}, not main; tag/main checked against refs/heads/main")
    remote_tag = git("ls-remote", "--tags", "origin", f"refs/tags/{tag}")
    remote_commit = git("ls-remote", "--tags", "origin", f"refs/tags/{tag}^{{}}")
    if remote_tag:
        print(f"ok   origin tag {tag}: {remote_tag.split()[0]}")
    else:
        fail(f"origin tag {tag} missing")
    if remote_commit:
        check(f"origin tag {tag}^{{}} commit", remote_commit.split()[0], tag_commit)
    else:
        fail(f"origin tag {tag}^{{}} missing")
    remote_main = git("ls-remote", "--heads", "origin", "refs/heads/main")
    if remote_main:
        check("origin/main", remote_main.split()[0], main_commit)
    else:
        fail("origin/main missing")
    tag_type = git("cat-file", "-t", tag)
    check(f"git tag {tag} type", tag_type, "tag")
    tag_object = git("cat-file", "-p", tag)
    if f"tag {tag}\n" not in tag_object + "\n" or f"object {tag_commit}\n" not in tag_object + "\n":
        fail(f"git tag {tag} does not look like an annotated tag pointing at {tag_commit}")
    if current_branch == "main":
        status = git("status", "--porcelain")
        check("git working tree clean", status, "")

if errors:
    print("\nVERSION CHECK FAILED:")
    for item in errors:
        print(f"  - {item}")
    raise SystemExit(1)
print("\nVERSION CHECK OK")
PY
