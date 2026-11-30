@echo off
rem Koios: a local coding agent. Runs in the folder you start it from (or --dir PATH). Needs Python 3.9+ and Ollama.
python "%~dp0koios.py" %*
