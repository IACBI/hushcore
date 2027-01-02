#!/usr/bin/env bash
# Packs HushCore for each platform from the component archives of a release. The packages need only Python.
#
# Usage: scripts/package-app.sh <release> <archives> <dashboard>
#   <archives>    folder with the engine and virtual-device archives; the packages are written there too
#   <dashboard>   folder with backend/static and THIRD-PARTY-LICENSES.txt
set -euo pipefail

release=$1
archives=$(cd "$2" && pwd)
dashboard=$(cd "$3" && pwd)
cd "$(dirname "$0")/.."
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT

# pack <platform> <launcher> <virtual-device archive>
pack() {
    local name="hushcore-$release-$1" app="$stage/hushcore-$release-$1"
    mkdir -p "$app/backend/bin" "$app/scripts"
    cp "$2" README.md CHANGELOG.md LICENSE engine/models/deepfilternet3/LICENSE-DeepFilterNet \
        "$dashboard/THIRD-PARTY-LICENSES.txt" "$app/"
    cp -R docs "$app/"
    cp backend/*.py backend/tray.ico backend/requirements.txt backend/requirements.lock "$app/backend/"
    cp -R "$dashboard/backend/static" "$app/backend/"
    cp scripts/dashboard_is_current.py "$app/scripts/"
    unzip -q "$archives/hushcore-engine-$release-$1.zip" 'hushcore-engine*' -d "$app/backend/bin"
    unzip -q "$archives/$3" -d "$app"
    (cd "$stage" && zip -qry "$archives/$name.zip" "$name")
}

pack windows-x64 run.bat "hushcore-driver-$release-windows-testsigned.zip"
pack macos-universal run.sh "hushcore-plugin-$release-macos-adhoc.zip"
pack linux-x64 run.sh "hushcore-virtual-mic-$release-linux.zip"
