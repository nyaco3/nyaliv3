#!/usr/bin/env bash
set -e
cd -- "$(dirname -- "$0")"
for py in python3.12 python3 python; do
    if command -v "$py" >/dev/null && "$py" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
        exec "$py" install.py
    fi
done
if command -v uv >/dev/null; then
    read -r -p 'Use uv to get Python 3.12 (may download it)? [y/N] ' answer
    if [[ $answer == [yY] ]]; then
        uv python install 3.12
        py=$(uv python find 3.12)
        exec "$py" install.py
    fi
fi
echo 'Please install Python 3.12 and run bash install.sh again.' >&2
exit 1
