#!/bin/sh
# Koios-14B, for a 16 GB card (same as Koios-14B.bat).
exec python3 "$(dirname "$0")/koios.py" --model qwen2.5-coder:14b --ctx 16384 "$@"
