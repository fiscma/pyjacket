#!/bin/sh
# Builds dist/pyjacket-test-bundle.zip: pyjacket.py, the test app and the
# integration test script. Unzip on a Windows machine with Python 3 and a
# Java 11+ runtime and run test.ps1 from an elevated PowerShell.
set -eu

root=$(cd "$(dirname "$0")/.." && pwd)
cd "$root"

version=$(git describe --tags --always --dirty 2>/dev/null || echo dev)
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT

python3 -m py_compile pyjacket.py
sed "s|^VERSION = \"dev\"|VERSION = \"$version\"|" pyjacket.py > "$stage/pyjacket.py"

classes="$stage/classes"
mkdir -p "$classes"
javac --release 11 -d "$classes" testdata/hook/Hook.java
jar --create --file "$stage/hook.jar" --main-class Hook -C "$classes" .

cp scripts/test.ps1 "$stage/test.ps1"

mkdir -p dist
rm -f dist/pyjacket-test-bundle.zip
(cd "$stage" && zip -q "$root/dist/pyjacket-test-bundle.zip" pyjacket.py hook.jar test.ps1)
echo "dist/pyjacket-test-bundle.zip ($version)"
