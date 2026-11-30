[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

# Koios

**Website:** https://cursedprograms.github.io/Koios/

**A coding agent on your own GPU.** Ask for a change in plain words and Koios reads your project, searches it, edits
the files and runs the build or the tests, with a local model through [Ollama](https://ollama.com). Nothing leaves
your PC, and it asks before it writes a file or runs a command.

**The name.** Koios was the Titan of intellect and inquiry in Greek myth: the questioning mind, the axis the heavens
turn on. An agent that asks before it acts gets his name.

![Koios fixing two bugs on an RTX 2060: it reads the files, shows its edit as a diff, and runs the tests](images/session.png)

## Start

1. Install Ollama and Python 3.9+.
2. In your project folder run `Koios.bat` (or `Koios.ps1`, `Koios.sh`). Koios finds your graphics card and picks the
   best model in `models.json` that fits it and is downloaded; when a better one would fit, `/pull` gets it.
3. Type what you want: "the tests fail, find out why and fix it", "add a --verbose flag", "explain how saving works".

## Models

Koios picks by graphics memory, best first:

| Card | Model it picks |
|---|---|
| 24 GB | qwen2.5-coder:32b |
| 16 GB (Tesla P100, RX 6800, RTX 4080) | qwen2.5-coder:14b |
| 8 GB | qwen2.5-coder:7b |
| 6 GB (RTX 2060), 4 GB (GTX 1050 Ti) | qwen3 4B Instruct |
| no card Ollama can use (a Ryzen's own graphics, Intel) | qwen2.5-coder 3B or 1.5B, on the processor |

**Cards it finds:** NVIDIA (nvidia-smi), AMD (the real memory from the Windows registry, or /sys on Linux) and Apple
silicon. AMD cards Ollama runs on: on Windows the RX 6800 and up of the 6000 series, the 7000 and 9000 series and the
matching Radeon PRO cards; on Linux the smaller 6000s too. Vega, Polaris and Ryzen graphics run on the processor,
and Koios says why. With two cards it takes the one with more memory.

- **Pick one yourself** with its alias or a tag: `koios --qwen` (the best Qwen that fits), `koios --coder7`,
  `koios --coder14`, or any Ollama name: `koios --model llama3.1:8b`. `Koios-14B.bat` and `Koios-4B.bat` are shortcuts.
- **See the list:** `koios --models` (or `/models`): what fits this card, and what's downloaded.
- **Add a better model:** `koios --add-model qwen3-coder:30b --vram 20 --tags qwen,coder` (or `/add NAME GB`), or
  edit `models.json`. It's picked automatically on a card it fits.
- Ollama on another PC (the one with the big card): `--host http://192.168.1.20:11434`, or set `OLLAMA_HOST`.

## Modes

**Shift+Tab** cycles them, shown before the prompt:

| Mode | Does |
|---|---|
| normal | asks before every edit and command |
| `[accept edits]` | edits without asking, asks before commands |
| `[plan]` | reads and searches only, then gives a step-by-step plan; changes nothing |
| `[auto]` | edits and runs without asking (`--yes` starts here) |

`--plan` starts in plan mode; `/plan`, `/auto`, `/normal` switch from the prompt.

## What it does

- **Tools:** read files (small ones whole), find files by pattern, search contents with a regular expression, edit by
  exact replacement, write new files, run commands (PowerShell 7 or cmd on Windows, sh elsewhere), and a checklist
  for bigger jobs.
- **Asks first:** every edit is shown as a coloured diff and every command before it runs; yes, no, or always.
- **Safeguards for small models:** a Python or JSON edit that wouldn't parse is refused, with the line; code sent with
  its line breaks written out as `\n` is repaired; a reply that announces a step without doing it is sent on; going
  round in circles is caught; old tool output is trimmed so the context doesn't overflow.
- **Stays in the project:** paths outside the folder are refused.
- **Follows your notes:** a `KOIOS.md`, `AGENTS.md` or `CLAUDE.md` in the project is read at the start.
- **Undo:** `/undo` takes back the last file change, one at a time.
- The line you type: arrows, Home/End, up/down for earlier lines, Esc clears it. Streams the answer, shows the
  model's thinking (`/think`), and the speed in tokens a second.

| Command | Does |
|---|---|
| `/model NAME` | switch model by alias, tag or name (`/model` alone: back to picking by the card) |
| `/models`, `/add NAME GB`, `/pull` | the list, add one, download the chosen one |
| `/ctx N` | context size in tokens |
| `/undo` | take back the last file change |
| `/clear` | start over |
| `/dir PATH` | work in another folder |
| `/think` | show the model's thinking |
| `/exit` | quit |

`koios.py --once "request"` does one request and quits (for scripts). Standard library Python only: nothing to install.

## Credits

Runs models through [Ollama](https://ollama.com). The models in the list are
[Qwen2.5-Coder](https://github.com/QwenLM/Qwen2.5-Coder) and [Qwen3](https://github.com/QwenLM/Qwen3) (Apache-2.0).

---

<br>
<div align="center">
<a href="https://github.com/Farica-Kimora">Farica☆Kimora</a> © Cursed Entertainment 2026
</div>
<br>
<div align="center">
<a href="https://cursed-entertainment.itch.io/" target="_blank">
    <img src="https://github.com/CursedPrograms/cursedentertainment/raw/main/images/logos/logo-wide-grey.png"
        alt="CursedEntertainment Logo" style="width:250px;">
</a>
</div>
<br>
<div align="center">
  <a href="https://github.com/SynthWomb" target="_blank">
    <img src="https://github.com/SynthWomb/synth.womb/raw/main/logos/synthwomb07.png" alt="SynthWomb" style="width:200px;"/>
  </a>
</div>
