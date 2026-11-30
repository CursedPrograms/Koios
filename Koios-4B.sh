#!/bin/sh
# Koios-4B, for a 6 GB card (same as Koios-4B.bat).
exec python3 "$(dirname "$0")/koios.py" --qwen4 "$@"
