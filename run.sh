#!/bin/sh
# Thin wrapper so the engine can be driven from a container, a WSL distro or a
# real Linux host without remembering the python3 invocation.
#
#   ./run.sh doctor
#   sudo ./run.sh probe coloros17-a52sxq --props
#   sudo ./run.sh build coloros17-a52sxq
#
# The intended path is the GitHub Actions workflows; this exists for debugging.
set -eu
cd "$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
exec python3 port.py "$@"
