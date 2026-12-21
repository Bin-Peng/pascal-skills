#!/usr/bin/env bash
# build.sh — compile skillManage from source with swiftc and install the .app.
#
#   ./build.sh              build + install (tries /Applications, falls back to ~/Applications)
#   ./build.sh --no-install build into ./build/skillManage.app only
#   ./build.sh --clean      remove ./build first
#
# Requires: Xcode command line tools (swiftc), macOS 13+.
# No Xcode project, no SPM, no third-party packages.

set -euo pipefail

APP_NAME="skillManage"
BUNDLE_ID="local.pengbin.skillmanage"
MIN_MACOS="13.0"

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BUILD_DIR="${SRC_DIR}/build"
APP_BUNDLE="${BUILD_DIR}/${APP_NAME}.app"

DO_INSTALL=1
for arg in "$@"; do
	case "${arg}" in
		--no-install) DO_INSTALL=0 ;;
		--clean) rm -rf "${BUILD_DIR}" ;;
		-h|--help) sed -n '2,12p' "${BASH_SOURCE[0]}"; exit 0 ;;
		*) echo "unknown option: ${arg}" >&2; exit 2 ;;
	esac
done

command -v swiftc >/dev/null 2>&1 || {
	echo "error: swiftc not found; install Xcode command line tools: xcode-select --install" >&2
	exit 1
}

ARCH="$(uname -m)"
TARGET="${ARCH}-apple-macosx${MIN_MACOS}"

mkdir -p "${APP_BUNDLE}/Contents/MacOS" "${APP_BUNDLE}/Contents/Resources"

echo "==> compiling ${APP_NAME} (${TARGET})"
# -swift-version 5: Process/Pipe callbacks are not Sendable-friendly under Swift 6
# language mode; Swift 5 mode keeps the build free of concurrency diagnostics.
# The code itself is @MainActor-isolated where it touches UI or child-process state.
swiftc \
	-O \
	-target "${TARGET}" \
	-swift-version 5 \
	-framework Cocoa \
	-framework WebKit \
	"${SRC_DIR}/main.swift" \
	-o "${APP_BUNDLE}/Contents/MacOS/${APP_NAME}"

echo "==> assembling bundle"
cp "${SRC_DIR}/Info.plist" "${APP_BUNDLE}/Contents/Info.plist"
printf 'APPL????' > "${APP_BUNDLE}/Contents/PkgInfo"
/usr/bin/plutil -lint "${APP_BUNDLE}/Contents/Info.plist" >/dev/null

echo "==> ad-hoc signing"
/usr/bin/codesign --force --deep --sign - "${APP_BUNDLE}"
/usr/bin/codesign --verify --deep --strict "${APP_BUNDLE}" 2>/dev/null || true

if [[ "${DO_INSTALL}" -eq 1 ]]; then
	TARGET_DIR="/Applications"
	if ! mkdir -p "${TARGET_DIR}" 2>/dev/null || [[ ! -w "${TARGET_DIR}" ]]; then
		TARGET_DIR="${HOME}/Applications"
		mkdir -p "${TARGET_DIR}"
		echo "==> /Applications not writable, installing to ${TARGET_DIR}"
	fi
	rm -rf "${TARGET_DIR:?}/${APP_NAME}.app"
	cp -R "${APP_BUNDLE}" "${TARGET_DIR}/${APP_NAME}.app"
	# Refresh LaunchServices so `open -a ${APP_NAME}` resolves immediately.
	/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister \
		-f "${TARGET_DIR}/${APP_NAME}.app" >/dev/null 2>&1 || true
	echo "==> installed ${TARGET_DIR}/${APP_NAME}.app"
	echo "    launch: open -a ${APP_NAME}"
else
	echo "==> built ${APP_BUNDLE} (not installed)"
fi

echo "==> done"
