@echo off
rem Koios: a local coding agent. Runs in the folder you start it from (or --dir PATH). Needs Python 3.9+ and Ollama.
rem It picks the best model in models.json that fits your graphics card; --qwen, --coder7 and so on pick one.
python "%~dp0koios.py" %*
