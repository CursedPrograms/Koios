@echo off
rem Koios-4B, for a 6 GB card like the RTX 2060: the 4B model already on this PC, with an 8k context so it stays on the GPU.
rem Koios.bat is the P100 one (qwen2.5-coder:14b). Anything after the name is passed on (a request, --dir PATH, --yes).
python "%~dp0koios.py" --model qwen3:4b-instruct-2507-q4_K_M --ctx 8192 %*
