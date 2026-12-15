#!/usr/bin/env sh
set -eu

cd "$(dirname "$0")"
python_bin=${CREATORHUB_PYTHON:-./.venv/bin/python}
exec "$python_bin" creatorhub.py "$@"
