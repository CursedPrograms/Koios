# Koios-14B, for a 16 GB card (same as Koios-14B.bat).
python "$PSScriptRoot\koios.py" --model qwen2.5-coder:14b --ctx 16384 @args
exit $LASTEXITCODE
