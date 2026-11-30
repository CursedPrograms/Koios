#!/bin/sh
# Koios: a local coding agent (same as Koios.bat).
exec python3 "$(dirname "$0")/koios.py" "$@"
