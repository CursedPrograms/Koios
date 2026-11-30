@echo off
rem Koios-14B, for a 16 GB card like the Tesla P100: qwen2.5-coder:14b with a 16k context (Koios.bat does the same).
python "%~dp0koios.py" --model qwen2.5-coder:14b --ctx 16384 %*
