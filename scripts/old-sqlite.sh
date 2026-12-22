#!/usr/bin/env bash
# Usage: scripts/old-sqlite.sh <dir>. Puts the SQLite 3.37 library of Ubuntu 22.04 in <dir>.
# Then: LD_PRELOAD=<dir>/libsqlite3.so.0 .venv/bin/python -m pytest tests/integration/test_sqlite.py
# It has no effect on a Python that holds SQLite inside, such as those that uv installs.
set -euo pipefail
dir="${1:?usage: scripts/old-sqlite.sh <dir>}"
mkdir -p "$dir"
docker run --rm ubuntu:22.04 bash -ec '
  apt-get -o APT::Update::Error-Mode=any update >&2
  apt-get install -y --no-install-recommends libsqlite3-0 >&2
  cat /usr/lib/*-linux-gnu/libsqlite3.so.0' > "$dir/libsqlite3.so.0"
