# Koios

**A coding agent on your own GPU.** Ask for a change in plain words and Koios reads your project, searches it, edits
the files and runs the build or the tests, with a local model through [Ollama](https://ollama.com). Nothing leaves
your PC, and it asks before it writes a file or runs a command.

**The name.** Koios was the Titan of intellect and inquiry in Greek myth: the questioning mind, the axis the heavens
turn on. An agent that asks before it acts gets his name.

## Start

1. Install Ollama and get a coding model:
   - a 16 GB card (Tesla P100, RTX 4080...): `ollama pull qwen2.5-coder:14b` (the default)
   - a 6-8 GB card: `ollama pull qwen2.5-coder:7b`, or `qwen3:4b-instruct-2507-q4_K_M` with `--ctx 8192`
2. In your project folder run the launcher for your model size (each also has a `.ps1` and a `.sh`):
   - `Koios-14B.bat`: qwen2.5-coder:14b with a 16k context, for a 16 GB card (`Koios.bat` is the same).
   - `Koios-4B.bat`: the 4B model with an 8k context, so it all stays on a 6 GB card like the RTX 2060.

   Or `python koios.py --model NAME --ctx N --dir PATH`.
3. Type what you want: "the tests fail, find out why and fix it", "add a --verbose flag", "explain how saving works".

Ollama on another PC (the one with the big card): `--host http://192.168.1.20:11434`, or set `OLLAMA_HOST`.

## What it does

- **Tools:** read files (with line numbers, in parts for big ones), find files by pattern, search contents with a
  regular expression, edit by exact replacement, write new files, run commands (PowerShell on Windows, sh elsewhere),
  and a checklist for bigger jobs.
- **Asks first:** every edit is shown as a coloured diff and every command before it runs; answer yes, no, or always.
  `--yes` (or `/yes`) stops asking.
- **Stays in the project:** paths outside the folder are refused.
- **Follows your notes:** a `KOIOS.md`, `AGENTS.md` or `CLAUDE.md` in the project is read at the start.
- **Undo:** `/undo` takes back the last file change, one at a time.
- Streams its answer, shows its thinking when the model has it (`/think`), and the speed in tokens a second.

| Command | Does |
|---|---|
| `/model NAME`, `/models` | switch model, list them (remembered in `~/.koios.json`) |
| `/ctx N` | context size in tokens (default 16384; 8192 on 6 GB cards) |
| `/yes`, `/ask` | stop or start asking before writes and commands |
| `/undo` | take back the last file change |
| `/clear` | start over |
| `/dir PATH` | work in another folder |
| `/think` | show the model's thinking |
| `/exit` | quit |

`koios.py --once "request"` does one request and quits (for scripts).

Standard library Python 3.9+ only: no packages to install.

## Credits

Runs models through [Ollama](https://ollama.com). The suggested model is
[Qwen2.5-Coder](https://github.com/QwenLM/Qwen2.5-Coder) (Apache-2.0).

[Farica☆Kimora](https://github.com/Farica-Kimora) © Cursed Entertainment
