#!/bin/sh
# Koios-4B, for a 6 GB card (same as Koios-4B.bat).
exec python3 "$(dirname "$0")/koios.py" --model qwen3:4b-instruct-2507-q4_K_M --ctx 8192 "$@"
