#!/bin/bash
# ============================================================================
# Builds dist/Card_Scanner_Station-<arch>.AppImage: the camera station alone, with its own
# Python, station Python packages (requirements-client.txt), corner detector model, and a
# Linux system tray icon (Open Setup Page, Open Server, Restart, Quit) - no server, no
# Node.js, no OCR reader, nothing to install on the computer that runs it.
# (v4l2-ctl from v4l-utils is still used when present: focus lock and sweeps.)
#
# Needs uv, curl and git; downloads appimagetool into build/appimage/cache once.
# The parts are portable builds (python-build-standalone, manylinux wheels), so the result
# does not depend on this computer's glibc.
#
# Run it:  MTG_SCANNER_HOME=/tmp/try-station dist/Card_Scanner_Station-x86_64.AppImage
# (without MTG_SCANNER_HOME the data goes to ~/.mtg-scanner-station)
# ============================================================================

set -euo pipefail

PYTHON_VERSION=3.12

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUILD="$ROOT/build/station-appimage"
CACHE="$ROOT/build/appimage/cache"   # shared with build-appimage.sh (appimagetool)
APPDIR="$BUILD/AppDir"
APP="$APPDIR/usr/app"
TRAY="$APPDIR/usr/tray"
ARCH="$(uname -m)"

case "$ARCH" in
    x86_64|aarch64) ;;
    *) echo "Unsupported architecture: $ARCH" >&2; exit 1 ;;
esac

step() { echo; echo "== $1"; }
for program in uv curl git; do
    command -v "$program" > /dev/null || { echo "Missing: $program" >&2; exit 1; }
done

rm -rf "$APPDIR"
mkdir -p "$APP" "$TRAY" "$CACHE" "$ROOT/dist"

step "Python $PYTHON_VERSION"
uv python install "$PYTHON_VERSION"
PYTHON_HOME="$(dirname "$(dirname "$(readlink -f "$(uv python find --system --python-preference only-managed "$PYTHON_VERSION")")")")"
cp -a "$PYTHON_HOME" "$APPDIR/usr/python"
PYTHON="$APPDIR/usr/python/bin/python3"
# What a camera station never loads
LIB="$APPDIR/usr/python/lib"
rm -rf "$APPDIR/usr/python/include" "$APPDIR/usr/python/share" \
       "$LIB"/python*/{test,idlelib,tkinter,turtledemo,ensurepip} \
       "$LIB"/{tcl,tk,itcl,thread}* "$LIB"/lib{tcl,tk}*
"$PYTHON" --version

step "Station Python packages"
uv pip install --python "$PYTHON" --break-system-packages --link-mode copy --compile-bytecode \
    -r "$ROOT/requirements-client.txt"

step "The camera station"
# Only station.py, config.yaml, LICENSE, the shared card_scanner modules, and card_scanner/station/
# (matches deploy/Dockerfile's client target and tests/test_layout.py rule 1: no core/, server/, games/ or OCR)
(cd "$ROOT" && git ls-files --cached --others --exclude-standard -- \
    station.py config.yaml LICENSE \
    src/card_scanner/__init__.py \
    src/card_scanner/paths.py \
    src/card_scanner/config.py \
    src/card_scanner/config_loader.py \
    src/card_scanner/settings.py \
    src/card_scanner/diagnostics.py \
    src/card_scanner/station \
    | grep -v '/CLAUDE\.md$' \
    | while read -r file; do [ -f "$file" ] && cp --parents "$file" "$APP/"; done)
# Which build this is (card_scanner/diagnostics.py: build_info): the program has no .git to ask
stamp="$(git -C "$ROOT" log -1 --format='%H %T %cI')"
[ -z "$(git -C "$ROOT" status --porcelain --untracked-files=no)" ] || stamp="$stamp modified"
echo "$stamp" > "$APP/src/card_scanner/build_stamp.txt"
"$PYTHON" -m compileall -q "$APP"

step "System tray launcher"
cp "$ROOT/packaging/tray/dbus_sni.py" "$ROOT/packaging/tray/station_launch.py" "$TRAY/"
chmod +x "$TRAY/station_launch.py"
"$PYTHON" -m compileall -q "$TRAY"

step "AppImage"
cp "$ROOT/packaging/AppRun.station" "$APPDIR/AppRun"
cp "$ROOT/packaging/mtg-scanner-station.desktop" "$ROOT/packaging/mtg-scanner-station.svg" "$APPDIR/"
chmod +x "$APPDIR/AppRun"
ln -sf mtg-scanner-station.svg "$APPDIR/.DirIcon"
if command -v appimagetool > /dev/null; then
    TOOL=(appimagetool)
else
    tool_file="$CACHE/appimagetool-$ARCH.AppImage"
    [ -f "$tool_file" ] || curl -fL --progress-bar -o "$tool_file" \
        "https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-$ARCH.AppImage"
    chmod +x "$tool_file"
    TOOL=("$tool_file" --appimage-extract-and-run)  # works without FUSE
fi
OUTPUT="$ROOT/dist/Card_Scanner_Station-$ARCH.AppImage"
ARCH="$ARCH" "${TOOL[@]}" "$APPDIR" "$OUTPUT"

echo
echo "✓ $OUTPUT ($(du -h "$OUTPUT" | cut -f1))"
