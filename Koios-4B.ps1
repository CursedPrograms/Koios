# Koios-4B, for a 6 GB card (same as Koios-4B.bat).
python "$PSScriptRoot\koios.py" --model qwen3:4b-instruct-2507-q4_K_M --ctx 8192 @args
exit $LASTEXITCODE
