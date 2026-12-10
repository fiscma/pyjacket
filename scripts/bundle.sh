#!/bin/sh
# Builds dist/pyjacket-probe.zip: probe.py, test-probe.ps1 and the test app.
# Unzip on Windows (Python 3 and a Java 11+ runtime) and run test-probe.ps1
# from an elevated PowerShell.
set -eu

root=$(cd "$(dirname "$0")/.." && pwd)
cd "$root"
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT

python3 -m py_compile probe/probe.py
javac --release 11 -d "$stage/classes" testdata/hook/Hook.java
jar --create --file "$stage/hook.jar" --main-class Hook -C "$stage/classes" .
cp probe/probe.py probe/test-probe.ps1 "$stage/"

mkdir -p dist
rm -f dist/pyjacket-probe.zip
(cd "$stage" && zip -q "$root/dist/pyjacket-probe.zip" probe.py test-probe.ps1 hook.jar)
echo "dist/pyjacket-probe.zip"
