"""Koios - a coding agent in your terminal, on your own GPU: a local model (through Ollama) that reads, searches,
edits and runs things in your project, asking before it changes anything.

    python koios.py [--qwen | --coder7 | --model NAME] [--host URL] [--yes | --plan] [--dir PATH] [prompt]

Standard library only. Talks to Ollama's /api/chat with tools. With no model asked for it picks the best one in
models.json that fits the graphics card it finds (a 16 GB Tesla P100: qwen2.5-coder:14b; a 6 GB RTX 2060 or a 4 GB
GTX 1050 Ti: qwen3 4B; no usable card: a small one on the processor). Shift+Tab cycles the modes.
"""
import argparse
import difflib
import fnmatch
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

VERSION = "1.0.0"
HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(os.path.expanduser("~"), ".koios.json")
DEFAULTS = {"model": "auto", "host": "http://127.0.0.1:11434", "num_ctx": 16384, "temperature": 0.2,
            "think": False, "max_steps": 40}
# the shell commands run in: PowerShell 7 when it's installed (it has && and ||, like sh), else cmd, else sh
if os.name == "nt":
    SHELL = ["pwsh", "-NoProfile", "-Command"] if shutil.which("pwsh") else ["cmd", "/c"]
else:
    SHELL = ["sh", "-c"]
SHELL_NAME = {"pwsh": "PowerShell 7", "cmd": "cmd.exe", "sh": "sh"}[SHELL[0]]
SKIP_DIRS = {".git", "node_modules", "venv", ".venv", "__pycache__", "build", "dist", ".vs", ".idea", "external"}
MAX_READ = 2000          # lines a read returns at most
WHOLE_FILE = 600         # files up to this many lines are always read whole
MAX_OUT = 12000          # characters of tool output given back to the model

# ---- the terminal ---------------------------------------------------------------------------------------------
if os.name == "nt":
    os.system("")        # turns on colour codes in Windows terminals
BLUE, DIM, RED, GREEN, YELLOW, BOLD, END = "\033[38;2;0;123;183m", "\033[90m", "\033[91m", "\033[92m", "\033[93m", "\033[1m", "\033[0m"


def say(text="", colour="", end="\n"):
    sys.stdout.write(colour + text + (END if colour else "") + end)
    sys.stdout.flush()


# ---- the project ----------------------------------------------------------------------------------------------
class Project:
    def __init__(self, root, auto_yes):
        self.root = os.path.abspath(root)
        self.auto = {"write": auto_yes, "run": auto_yes}   # "always" answers, per kind
        self.mode = "normal"                                 # normal, accept edits, plan, auto (Shift+Tab)
        self.backups = []                                    # (path, old content or None) for /undo

    def path(self, p):
        """A path inside the project (relative ones from its root); refuses ones outside it."""
        full = os.path.abspath(os.path.join(self.root, os.path.expanduser(p or ".")))
        if os.path.commonpath([full, self.root]) != self.root:
            raise ValueError(f"{p} is outside the project ({self.root})")
        return full

    def rel(self, full):
        return os.path.relpath(full, self.root).replace("\\", "/")

    def ask(self, kind, question):
        if self.mode == "auto" or (self.mode == "accept edits" and kind == "write") or self.auto.get(kind):
            return True
        while True:
            say(f"{YELLOW}? {question} {END}[y]es / [n]o / [a]lways for {kind}: ", end="")
            try:
                a = input().strip().lower()
            except EOFError:
                return False
            if a in ("y", "yes"):
                return True
            if a in ("a", "always"):
                self.auto[kind] = True
                return True
            if a in ("n", "no", ""):
                return False

    def files(self, pattern="**/*"):
        for dirpath, dirs, names in os.walk(self.root):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
            for n in names:
                rel = self.rel(os.path.join(dirpath, n))
                if fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(n, pattern):
                    yield rel


# ---- the tools ------------------------------------------------------------------------------------------------
def tool(name, description, **params):
    required = [k for k, v in params.items() if not v.pop("optional", False)]
    return {"type": "function", "function": {"name": name, "description": description,
            "parameters": {"type": "object", "properties": params, "required": required}}}


TOOLS = [
    tool("read_file", "Read a text file with line numbers. Use offset and limit for big files.",
         path={"type": "string", "description": "File path, relative to the project"},
         offset={"type": "integer", "description": "First line (1-based)", "optional": True},
         limit={"type": "integer", "description": "How many lines", "optional": True}),
    tool("write_file", "Create or overwrite a file with the whole new content.",
         path={"type": "string"}, content={"type": "string"}),
    tool("edit_file", "Replace exact text in a file. old_text must appear exactly once unless replace_all is true; "
         "include enough surrounding lines to make it unique. Read the file first.",
         path={"type": "string"}, old_text={"type": "string"}, new_text={"type": "string"},
         replace_all={"type": "boolean", "optional": True}),
    tool("list_dir", "List a folder's files and folders.", path={"type": "string", "optional": True}),
    tool("find_files", "Find files by glob pattern, like **/*.py or src/*.cpp.", pattern={"type": "string"}),
    tool("search", "Search file contents with a regular expression. Returns file:line: text.",
         pattern={"type": "string"}, glob={"type": "string", "description": "Only files matching this, like *.js", "optional": True},
         ignore_case={"type": "boolean", "optional": True}),
    tool("run_command", "Run a shell command in the project folder (PowerShell 7 or cmd on Windows, sh elsewhere) and get its output.",
         command={"type": "string"}, timeout={"type": "integer", "description": "Seconds (default 120)", "optional": True}),
    tool("todo", "Keep a short checklist of the steps of a bigger task. Pass the whole list each time.",
         items={"type": "array", "items": {"type": "object", "properties": {"text": {"type": "string"}, "done": {"type": "boolean"}}}}),
]


def clip(text):
    return text if len(text) <= MAX_OUT else text[:MAX_OUT] + f"\n... ({len(text) - MAX_OUT} more characters cut)"


def reindent(body, old_text, new_text):
    """Small models copy a block with its indentation shifted (the line numbers they read blur into it). Finds the
    block whose lines match old_text's once stripped, and returns (the block as it is in the file, new_text with each
    line's indentation mapped the same way); None when there's no single such block."""
    want = [l.strip() for l in old_text.strip("\n").split("\n")]
    if not any(want):
        return None
    lines = body.split("\n")
    hits = [i for i in range(len(lines) - len(want) + 1) if [l.strip() for l in lines[i:i + len(want)]] == want]
    if len(hits) != 1:
        return None
    block = lines[hits[0]:hits[0] + len(want)]
    ind = lambda s: len(s) - len(s.lstrip(" "))
    olds = [l for l in old_text.strip("\n").split("\n")]
    mapping = {ind(o): ind(f) for o, f in zip(olds, block) if o.strip()}
    first = next((ind(o), ind(f)) for o, f in zip(olds, block) if o.strip())
    out = []
    for l in new_text.strip("\n").split("\n"):
        if not l.strip():
            out.append("")
            continue
        n = ind(l)
        to = mapping.get(n, max(0, n + first[1] - first[0]))
        out.append(" " * to + l.lstrip(" "))
    trail = "\n" if old_text.endswith("\n") else ""
    return "\n".join(block) + trail, "\n".join(out) + trail


STUB_PATTERNS = [r"\bplaceholder\b", r"//\s*implementation of", r"#\s*implementation of", r"\bTODO\b", r"\bnot implemented\b",
                 r"//\s*ported implementation", r"\.\.\.\s*rest of", r"//\s*\.\.\.$", r"pass\s*#\s*todo"]


def placeholders(text):
    """The kinds of stand-in a model leaves instead of code (to catch "finished" work that isn't)."""
    low = text.lower()
    return {p.strip("\\b").replace("\\s*", " ").replace("\\.", ".") for p in STUB_PATTERNS
            if re.search(p, low if p != r"\bTODO\b" else text, re.M)}


def calls_in_text(content):
    """Tool calls a model wrote out as text instead of as tool calls (Qwen2.5-Coder does: a ```json block, <tool_call>
    tags, or bare JSON with "name" and "arguments"). Only names of Koios's own tools count."""
    names = {t["function"]["name"] for t in TOOLS}
    chunks = re.findall(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", content, re.S)
    chunks += re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", content, re.S)
    if not chunks and content.strip().startswith("{"):
        chunks = [content.strip()]
    found = []
    for c in chunks:
        try:
            obj = json.loads(c)
        except ValueError:
            continue
        for o in obj if isinstance(obj, list) else [obj]:
            if isinstance(o, dict) and o.get("name") in names:
                args = o.get("arguments", o.get("parameters", {}))
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        args = {}
                found.append({"function": {"name": o["name"], "arguments": args}})
    return found


def unescape(text):
    """Small models sometimes send code with its line breaks written out as \\n: one long line. Turned back."""
    if "\n" not in text and text.count("\\n") >= 2:
        return text.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\t", "\t").replace('\\"', '"')
    return text


def broken(full, new, old):
    """Why the new content would break the file (Python that doesn't parse, JSON that doesn't load), or None.
    A file that was already broken isn't held to it."""
    ext = os.path.splitext(full)[1].lower()
    try:
        if ext in (".py", ".pyw"):
            compile(new, full, "exec")
        elif ext == ".json":
            json.loads(new)
        else:
            return None
    except SyntaxError as e:
        try:
            if old is not None:
                compile(old, full, "exec")
        except SyntaxError:
            return None
        return f"{type(e).__name__} on line {e.lineno}: {e.msg} ({(e.text or '').strip()[:80]})"
    except ValueError as e:
        if old is not None:
            try:
                json.loads(old)
            except ValueError:
                return None
        return f"invalid JSON: {e}"
    return None


def show_diff(old, new, name):
    lines = list(difflib.unified_diff(old.splitlines(), new.splitlines(), name, name, lineterm="", n=2))
    for line in lines[2:60]:
        say(line, GREEN if line.startswith("+") else RED if line.startswith("-") else DIM)
    if len(lines) > 60:
        say(f"... {len(lines) - 60} more diff lines", DIM)


def run_tool(proj, name, a, todos):
    if name == "read_file":
        full = proj.path(a["path"])
        with open(full, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
        start = max(1, int(a.get("offset") or 1))
        count = min(int(a.get("limit") or MAX_READ), MAX_READ)
        if len(lines) <= WHOLE_FILE:   # small models read a slice and never read on: a file this size comes whole
            start, count = 1, len(lines)
        part = lines[start - 1:start - 1 + count]
        out = "\n".join(f"{start + i:>6}\t{l}" for i, l in enumerate(part))   # cat -n: the tab keeps the number apart
        if start - 1 + count < len(lines):
            out += f"\n... ({len(lines)} lines in all; read on with offset {start + count})"
        return out or "(empty file)"
    if name in ("write_file", "edit_file", "run_command") and proj.mode == "plan":
        return ("Plan mode: nothing may be changed or run now. Finish looking with the read-only tools and give the "
                "plan, written as what you would do (nothing has been changed); the user switches modes (Shift+Tab) when it's "
                "time to do it.")
    if name in ("write_file", "edit_file"):
        full = proj.path(a["path"])
        old = None
        if os.path.exists(full):
            with open(full, encoding="utf-8", errors="replace", newline="") as f:
                old = f.read()
        if name == "write_file":
            new = unescape(a["content"])
        else:
            if old is None:
                return f"Error: {a['path']} doesn't exist (use write_file to create it)"
            old_text, new_text = a["old_text"], a["new_text"]
            if old_text not in old and unescape(old_text) in old:   # sent with \n written out
                old_text, new_text = unescape(old_text), unescape(new_text)
            elif "\n" in old_text:
                new_text = unescape(new_text)
            # matched without regard to line endings (the model sees the file without \r) or to spaces at line ends;
            # the file keeps its own line endings
            crlf = "\r\n" in old
            body, old_text, new_text = old.replace("\r\n", "\n"), old_text.replace("\r\n", "\n"), new_text.replace("\r\n", "\n")
            if old_text not in body:
                strip = lambda s: "\n".join(l.rstrip() for l in s.split("\n"))
                if strip(old_text) in strip(body):
                    body, old_text = strip(body), strip(old_text)
            if os.environ.get("KOIOS_DEBUG"):
                say("old_text=" + repr(a["old_text"])[:400], DIM)
            if old_text not in body:   # the right lines with the wrong indentation: matched by content, re-indented
                found = reindent(body, old_text, new_text)
                if found:
                    old_text, new_text = found
            n = body.count(old_text)
            if n == 0:
                return "Error: old_text isn't in the file. Read the file again and copy the text exactly."
            if n > 1 and not a.get("replace_all"):
                return f"Error: old_text is in the file {n} times. Add surrounding lines to make it unique, or set replace_all."
            new = body.replace(old_text, new_text) if a.get("replace_all") else body.replace(old_text, new_text, 1)
            if crlf:
                new = new.replace("\n", "\r\n")
        problem = broken(full, new, old)
        if problem:
            return f"Error: nothing was written, that would break {proj.rel(full)}: {problem}. Fix it and try again."
        say(f"{BOLD}{'edit' if old is not None else 'new file'}: {proj.rel(full)}{END}")
        show_diff(old or "", new, proj.rel(full))
        if not proj.ask("write", f"Write {proj.rel(full)}?"):
            return "The user said no to this change. Ask what they want instead."
        proj.backups.append((full, old))
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8", newline="") as f:
            f.write(new)
        stubs = placeholders(new) - placeholders(old or "")
        if stubs:
            return (f"Wrote {proj.rel(full)} ({len(new.splitlines())} lines), but it has placeholders instead of code ("
                    + ", ".join(sorted(stubs)[:4]) + "). The task isn't done: replace them with the real implementation, "
                    "one function at a time with edit_file.")
        return f"Wrote {proj.rel(full)} ({len(new.splitlines())} lines)"
    if name == "list_dir":
        full = proj.path(a.get("path") or ".")
        items = sorted(os.listdir(full), key=lambda n: (not os.path.isdir(os.path.join(full, n)), n.lower()))
        return "\n".join(n + ("/" if os.path.isdir(os.path.join(full, n)) else "") for n in items[:500]) or "(empty)"
    if name == "find_files":
        found = list(proj.files(a["pattern"]))
        return "\n".join(found[:300]) + (f"\n... {len(found) - 300} more" if len(found) > 300 else "") if found else "No files match."
    if name == "search":
        flags = re.IGNORECASE if a.get("ignore_case") else 0
        try:
            rx = re.compile(a["pattern"], flags)
        except re.error as e:
            return f"Error: bad regular expression ({e})"
        hits = []
        for rel in proj.files(a.get("glob") or "**/*"):
            try:
                with open(os.path.join(proj.root, rel), encoding="utf-8", errors="strict") as f:
                    for i, line in enumerate(f, 1):
                        if rx.search(line):
                            hits.append(f"{rel}:{i}: {line.rstrip()[:200]}")
                            if len(hits) >= 200:
                                break
            except (UnicodeDecodeError, OSError):
                continue
            if len(hits) >= 200:
                break
        return "\n".join(hits) if hits else "No matches."
    if name == "run_command":
        cmd = a["command"]
        say(f"{BOLD}run:{END} {cmd}")
        if not proj.ask("run", "Run it?"):
            return "The user said no to running this. Ask what they want instead."
        shell = SHELL + [cmd]
        try:
            r = subprocess.run(shell, cwd=proj.root, capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=int(a.get("timeout") or 120))
            out = (r.stdout + ("\n" + r.stderr if r.stderr.strip() else "")).strip()
            say(clip(out)[:1500] or "(no output)", DIM)
            return clip(f"exit code {r.returncode}\n{out}")
        except subprocess.TimeoutExpired:
            return "Error: the command timed out"
    if name == "todo":
        todos[:] = a.get("items") or []
        for t in todos:
            say(("  [x] " if t.get("done") else "  [ ] ") + str(t.get("text", "")), GREEN if t.get("done") else "")
        return "Checklist updated."
    return f"Error: no tool called {name}"


# ---- the model ------------------------------------------------------------------------------------------------
def post(host, path, body, stream):
    req = urllib.request.Request(host.rstrip("/") + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    try:
        return urllib.request.urlopen(req, timeout=600)
    except urllib.error.HTTPError as e:   # Ollama says why in the body
        try:
            why = json.loads(e.read().decode("utf-8", "replace")).get("error", "")
        except (ValueError, OSError):
            why = ""
        raise RuntimeError(f"HTTP {e.code}: {why or e.reason}") from None


def fit(messages, num_ctx):
    """Keep the conversation inside the context: the oldest tool outputs are cut short first (the last few stay),
    so a long job doesn't overflow the model. About 3 characters a token."""
    budget = int(num_ctx * 3 * 0.75)
    size = lambda: sum(len(m.get("content") or "") + len(json.dumps(m.get("tool_calls") or "")) for m in messages)
    for m in messages[1:-6]:
        if size() <= budget:
            return
        if m["role"] == "tool" and len(m["content"]) > 200:
            m["content"] = m["content"][:150] + "\n... (older output trimmed to save room; run the tool again if needed)"


def system_prompt(proj):
    notes = ""
    for name in ("KOIOS.md", "AGENTS.md", "CLAUDE.md"):
        p = os.path.join(proj.root, name)
        if os.path.exists(p):
            with open(p, encoding="utf-8", errors="replace") as f:
                notes += f"\n\n# {name} (the project's own instructions)\n" + f.read()[:6000]
    top = ", ".join(sorted(os.listdir(proj.root))[:60])
    return (
        "You are Koios (the Titan of intellect and inquiry), a coding agent working in the user's project on their own computer. You can read, search, "
        "edit and create files and run commands with your tools. Work like a careful senior engineer:\n"
        "- You can always see the project: never say you have no access to a file. Questions about the code are\n"
        "  answered by reading and searching it first (list_dir, find_files, read_file, search).\n"
        "- Look before you change: read the files involved and search for how things are used.\n"
        "- Make the smallest change that does the job, in the project's own style.\n"
        "- Use edit_file for changes to existing files (exact text, read first), write_file only for new files.\n"
        "- For bigger tasks keep a todo checklist and tick items off, and work one function at a time.\n"
        "- Never write placeholders, stubs or \"// implementation here\": write the real code. If a file is long, write\n"
        "  it in parts (write_file the start, then edit_file to add the rest), but every part real.\n"
        "- After changing code, build or test it with run_command when the project has a way to.\n"
        "- Never announce a step (\"now I'll run the tests\") and stop: call the tool in the same reply. Only answer\n"
        "  without a tool when the whole task is done, and then say what you changed and what the checks showed.\n"
        "- Answer briefly and plainly. Don't invent file contents or results: use the tools.\n"
        f"\nProject folder: {proj.root}\nSystem: {platform.system()} {platform.release()}"
        f" (commands run in {SHELL_NAME}; && and || chain commands there)\nTop of the project: {top}" + notes)


def chat(cfg, messages, think_shown=True):
    """One model turn, streamed: its text as it comes, then (content, tool_calls)."""
    body = {"model": cfg["model"], "messages": messages, "tools": TOOLS, "stream": True,
            "options": {"num_ctx": cfg["num_ctx"], "temperature": cfg["temperature"]}}
    if cfg.get("think"):
        body["think"] = True
    content, calls, thinking = "", [], False
    with post(cfg["host"], "/api/chat", body, True) as r:
        for raw in r:
            if not raw.strip():
                continue
            m = json.loads(raw)
            if m.get("error"):
                raise RuntimeError(m["error"])
            msg = m.get("message") or {}
            if msg.get("thinking") and think_shown:
                if not thinking:
                    say("thinking: ", DIM, end="")
                    thinking = True
                say(msg["thinking"], DIM, end="")
            if msg.get("content"):
                if thinking:
                    say("")
                    thinking = False
                content += msg["content"]
                say(msg["content"], end="")
            calls += msg.get("tool_calls") or []
            if m.get("done"):
                stats = (m.get("eval_count"), m.get("eval_duration"))
                break
    if content:
        say("")
    return content, calls, stats


# ---- the models and the graphics card ----------------------------------------------------------------------------
MODELS_FILE = os.path.join(HERE, "models.json")


def load_models():
    try:
        with open(MODELS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data
    except (OSError, ValueError):
        return {"models": []}


def save_models(data):
    with open(MODELS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


# AMD cards Ollama runs on (ROCm): on Windows the RX 6800 and up of the 6000 series, the 7000 and 9000 series and their
# Radeon PRO kin; on Linux also the smaller 6000s (with HSA_OVERRIDE_GFX_VERSION). Vega, Polaris and a Ryzen's own
# graphics aren't supported: the processor runs the model there.
AMD_OK_WINDOWS = re.compile(r"rx\s*(6800|6900|6950|7[0-9]{3}|9[0-9]{3})|radeon\s*pro\s*w(6800|7[0-9]{3}|9[0-9]{3})|radeon\s*vii", re.I)
AMD_OK_LINUX = re.compile(r"rx\s*(6[0-9]{3}|7[0-9]{3}|9[0-9]{3})|radeon\s*pro\s*w(6[0-9]{3}|7[0-9]{3}|9[0-9]{3})|radeon\s*vii|instinct", re.I)


def gpu_usable(name, vram, system=None):
    """Whether Ollama can run models on this card, and why not when it can't."""
    system = system or platform.system()
    n = name.lower()
    if "nvidia" in n or "geforce" in n or "quadro" in n or "tesla" in n or "rtx" in n and "radeon" not in n:
        return True, ""
    if "amd" in n or "radeon" in n:
        if (AMD_OK_LINUX if system == "Linux" else AMD_OK_WINDOWS).search(name):
            return True, ""
        if system == "Windows" and AMD_OK_LINUX.search(name):
            return False, "Ollama on Windows doesn't support this AMD card (on Linux it can, with HSA_OVERRIDE_GFX_VERSION)"
        return False, "Ollama doesn't support this AMD graphics (a Ryzen's own, Vega or Polaris)"
    if "intel" in n:
        return False, "Ollama doesn't run models on Intel graphics"
    return vram >= 2, ""


def _cards_nvidia():
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=10).stdout
        cards = []
        for line in out.strip().splitlines():
            name, mb = [s.strip() for s in line.rsplit(",", 1)]
            cards.append((name, float(mb) / 1024))
        return cards
    except (OSError, ValueError, subprocess.SubprocessError):
        return []


def _cards_windows():
    """Every display adapter with its real memory: the registry's 64-bit qwMemorySize (Windows' usual query stops at
    4 GB, so a 16 GB RX 6800 would show as 4)."""
    script = (r"Get-ChildItem 'HKLM:\SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}' "
              r"-ErrorAction SilentlyContinue | ForEach-Object { $p = Get-ItemProperty $_.PSPath -ErrorAction SilentlyContinue; "
              r"if ($p.DriverDesc) { $m = $p.'HardwareInformation.qwMemorySize'; if (-not $m) { $m = $p.'HardwareInformation.MemorySize' }; "
              r"if ($m -is [byte[]]) { $m = [BitConverter]::ToUInt32($m, 0) }; '{0}|{1}' -f $p.DriverDesc, $m } }")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    cards = []
    for line in out.strip().splitlines():
        name, _, size = line.rpartition("|")
        if name and "basic" not in name.lower() and "virtual" not in name.lower():
            try:
                cards.append((name.strip(), int(size or 0) / 1024 ** 3))
            except ValueError:
                cards.append((name.strip(), 0.0))
    return cards


def _cards_linux():
    """AMD cards from the kernel (amdgpu reports its VRAM in /sys), named by rocm-smi when it's there."""
    import glob
    cards = []
    for path in glob.glob("/sys/class/drm/card*/device/mem_info_vram_total"):
        try:
            vram = int(open(path).read()) / 1024 ** 3
            dev = os.path.dirname(path)
            name = "AMD Radeon"
            try:
                name = open(os.path.join(dev, "product_name")).read().strip() or name
            except OSError:
                pass
            cards.append((name if "amd" in name.lower() or "radeon" in name.lower() else "AMD " + name, vram))
        except (OSError, ValueError):
            pass
    return cards


def detect_gpu():
    """(name, GB of graphics memory) of the biggest card Ollama can run models on: NVIDIA (nvidia-smi), AMD (the
    registry on Windows, /sys on Linux), Apple silicon (its unified memory). With none it can use: the reason, 0 GB
    (the processor runs the model)."""
    system = platform.system()
    if system == "Darwin" and platform.machine() == "arm64":
        try:
            mem = int(subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=5).stdout) / 1024 ** 3
            return f"Apple silicon ({mem:.0f} GB shared)", mem * 0.65
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    cards = _cards_nvidia()
    seen = {c[0].lower() for c in cards}
    for c in (_cards_windows() if system == "Windows" else _cards_linux() if system == "Linux" else []):
        if c[0].lower() not in seen:
            cards.append(c)
    usable = [c for c in cards if gpu_usable(c[0], c[1], system)[0]]
    if usable:
        return max(usable, key=lambda c: c[1])
    if cards:
        name, vram = max(cards, key=lambda c: c[1])
        why = gpu_usable(name, vram, system)[1] or "Ollama can't use it"
        return f"{name} ({why}: the processor runs the model)", 0.0
    return "no graphics card found (the processor runs the model)", 0.0

def installed(cfg):
    with urllib.request.urlopen(cfg["host"].rstrip("/") + "/api/tags", timeout=10) as r:
        return [m["name"] for m in json.load(r).get("models", [])]


def is_installed(name, have):
    return name in have or name + ":latest" in have or (name.endswith(":latest") and name[:-7] in have)


def matches(m, want):
    w = want.lower()
    return w in (m.get("alias", "").lower(), m["name"].lower()) or w in [t.lower() for t in m.get("tags", [])]


def pick(models, have, vram, want=None):
    """The model to use: the first (best) in the list that matches `want` (an alias, a tag or a name; None: any),
    fits the card (on the processor: 3 GB or less) and is downloaded; else the best that fits, to download.
    Returns (model, downloaded)."""
    cands = [m for m in models if want is None or matches(m, want)]
    if not cands:
        return None, False
    limit = vram if vram > 0 else 3.0
    fits = [m for m in cands if m.get("vram", 0) <= limit] or [min(cands, key=lambda m: m.get("vram", 0))]
    for m in fits:
        if is_installed(m["name"], have):
            return m, True
    return fits[0], False


# ---- modes: Shift+Tab cycles them ----------------------------------------------------------------------------------
MODES = [("normal", "", "asks before edits and commands"),
         ("accept edits", GREEN, "edits without asking, asks before commands"),
         ("plan", BLUE, "reads and searches only, then gives a plan; changes nothing"),
         ("auto", YELLOW, "edits and runs without asking")]
PLAN_NOTE = ("\n\n(Plan mode: look around with the read-only tools (read_file, list_dir, find_files, search), then "
             "give a short step-by-step plan of what you WOULD change, written as a plan (\"1. In stats.py, remove ...\"), never as "
             "done. Don't edit files or run commands: the user switches modes to let you.)")


# ---- the line editor: history, arrows, Shift+Tab -------------------------------------------------------------------
def _key_nt():
    import msvcrt
    c = msvcrt.getwch()
    if c in ("\x00", "\xe0"):
        c2 = msvcrt.getwch()
        return {"H": "up", "P": "down", "K": "left", "M": "right", "G": "home", "O": "end", "S": "delete",
                "\x0f": "shift-tab"}.get(c2)
    return {"\r": "enter", "\n": "enter", "\x08": "backspace", "\x03": "ctrl-c", "\x04": "ctrl-d", "\x1a": "ctrl-d",
            "\x1b": "esc", "\t": "tab"}.get(c, c)


def _key_posix(fd):
    def ch():
        return os.read(fd, 1).decode("utf-8", "replace")
    c = ch()
    if c == "\x1b":
        c2 = ch()
        if c2 in ("[", "O"):
            c3 = ch()
            if c3.isdigit():
                ch()    # the ~ after 3 (delete)
                return {"3": "delete", "1": "home", "4": "end"}.get(c3)
            return {"A": "up", "B": "down", "C": "right", "D": "left", "H": "home", "F": "end", "Z": "shift-tab"}.get(c3)
        return "esc"
    return {"\r": "enter", "\n": "enter", "\x7f": "backspace", "\x08": "backspace", "\x03": "ctrl-c", "\x04": "ctrl-d",
            "\t": "tab"}.get(c, c)


def read_line(prompt, history, on_shift_tab):
    """One line of input with editing (arrows, Home/End, Backspace/Delete), history (up/down) and Shift+Tab, which
    calls on_shift_tab() and redraws the prompt (prompt is a function: the mode may change). Plain input() when
    the input isn't a terminal."""
    if not sys.stdin.isatty():
        line = input(prompt())
        return line
    buf, pos, hist = "", 0, len(history)

    def draw():
        tail = len(buf) - pos
        sys.stdout.write("\r" + prompt() + buf + "\033[K" + (f"\033[{tail}D" if tail else ""))
        sys.stdout.flush()

    if os.name == "nt":
        key = _key_nt
        restore = None
    else:
        import termios
        import tty
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        tty.setraw(fd)
        key = lambda: _key_posix(fd)
        restore = lambda: termios.tcsetattr(fd, termios.TCSADRAIN, old)
    try:
        draw()
        while True:
            k = key()
            if k is None:
                continue
            if k == "enter":
                sys.stdout.write("\r\n")
                if buf.strip():
                    history.append(buf)
                return buf
            if k == "ctrl-c":
                if buf:
                    buf, pos = "", 0
                else:
                    sys.stdout.write("\r\n")
                    raise KeyboardInterrupt
            elif k == "ctrl-d" and not buf:
                sys.stdout.write("\r\n")
                raise EOFError
            elif k == "shift-tab":
                on_shift_tab()
            elif k == "backspace" and pos:
                buf, pos = buf[:pos - 1] + buf[pos:], pos - 1
            elif k == "delete":
                buf = buf[:pos] + buf[pos + 1:]
            elif k == "left":
                pos = max(0, pos - 1)
            elif k == "right":
                pos = min(len(buf), pos + 1)
            elif k == "home":
                pos = 0
            elif k == "end":
                pos = len(buf)
            elif k == "up" and hist > 0:
                hist -= 1; buf = history[hist]; pos = len(buf)
            elif k == "down":
                hist = min(len(history), hist + 1)
                buf = history[hist] if hist < len(history) else ""; pos = len(buf)
            elif k == "esc":
                buf, pos = "", 0
            elif k == "tab":
                buf, pos = buf[:pos] + "    " + buf[pos:], pos + 4
            elif len(k) == 1 and k >= " ":
                buf, pos = buf[:pos] + k + buf[pos:], pos + 1
            draw()
    finally:
        if restore:
            restore()


# ---- the session ----------------------------------------------------------------------------------------------
HELP = f"""{BOLD}Modes{END} (Shift+Tab cycles them): normal asks before edits and commands - accept edits - plan (changes
  nothing, gives a plan) - auto (no asking)
{BOLD}Commands{END}
  /model NAME     switch model: an alias, a tag (qwen, coder) or a name   /models   the list, what fits this card
  /add NAME VRAM  add a model to the list (VRAM: GB it needs)             /pull     download the chosen model
  /ctx N          context size in tokens                                  /think    show the model's thinking
  /undo           take back the last file change                          /clear    start over
  /dir PATH       work in another folder                                  /exit     quit
  Anything else is a request. Ctrl+C stops an answer, Esc clears the line, up/down for earlier lines."""


def load_cfg():
    cfg = dict(DEFAULTS)
    if os.path.exists(CONFIG):
        try:
            with open(CONFIG, encoding="utf-8") as f:
                cfg.update(json.load(f))
        except (OSError, ValueError):
            pass
    return cfg


def save_cfg(cfg):
    with open(CONFIG, "w", encoding="utf-8") as f:
        json.dump({k: cfg[k] for k in DEFAULTS}, f, indent=1)


def list_models(data, have, vram):
    say(f"{BOLD}{'':2}{'alias':13}{'name':34}{'needs':>7}  {'':12}{END}")
    for m in data["models"]:
        fits = m.get("vram", 0) <= (vram if vram > 0 else 3.0)
        mark = (GREEN + "downloaded" if is_installed(m["name"], have) else DIM + "ollama pull") + END
        say(f"{'' if fits else DIM}  {m.get('alias', ''):13}{m['name']:34}{m.get('vram', 0):>5} GB  {mark}"
            f"{DIM}  {', '.join(m.get('tags', []))}{END}")


def add_model(data, name, vram, ctx=8192, tags=None, alias=None, about=""):
    """A model into the list, kept in order of how much memory it needs (the biggest, usually the best, first)."""
    data["models"] = [m for m in data["models"] if m["name"] != name]
    m = {"alias": alias or re.sub(r"[^a-z0-9]+", "", name.split("/")[-1].split(":")[0].lower())[:12], "name": name,
         "vram": float(vram), "ctx": int(ctx), "tags": tags or [], "about": about}
    data["models"].append(m)
    data["models"].sort(key=lambda x: -x.get("vram", 0))
    save_models(data)
    return m


def turn(cfg, proj, messages, todos):
    """The model works on the last request until it answers without a tool."""
    nudges, repeats, said = 0, 0, []
    for _ in range(cfg["max_steps"]):
        fit(messages, cfg["num_ctx"])
        t0 = time.time()
        content, calls, stats = chat(cfg, messages, cfg.get("think", False))
        if not calls:
            calls = calls_in_text(content)   # written out as text by models without proper tool calling
        messages.append({"role": "assistant", "content": content, **({"tool_calls": calls} if calls else {})})
        # going round in circles (the same words again): a different approach, then stop
        key = re.sub(r"\W+", " ", content.lower()).strip()[:300]
        if key and key in said:
            repeats += 1
            if repeats >= 3:
                say("Koios is going round in circles, so it stopped. Try a smaller step, or a bigger model.", YELLOW)
                return
            messages.append({"role": "user", "content": "You are repeating yourself. Stop, re-read the last error, and try a "
                             "different approach: read the file again and make one small edit_file change."})
            continue
        if key:
            said.append(key)
        # small models announce a step ("let me check the file") and stop: send them on, twice at most
        if not calls and nudges < 2 and re.search(r"\b(let me|i'll|i will|i need to|i would need to|i'm going to|next,? i)\b", content.lower()):
            nudges += 1
            messages.append({"role": "user", "content": "Go on: call the tool now instead of describing it."})
            continue
        if not calls:
            if stats[0] and stats[1]:
                say(f"({stats[0] / (stats[1] / 1e9):.0f} tokens a second, {time.time() - t0:.0f} s)", DIM)
            return
        for c in calls:
            fn = c.get("function", {})
            name, args = fn.get("name", ""), fn.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {}
            if name not in ("write_file", "edit_file", "run_command", "todo"):
                say(f"{DIM}> {name} {json.dumps(args)[:120]}{END}")
            try:
                result = run_tool(proj, name, args, todos)
            except (OSError, ValueError, KeyError) as e:
                result = f"Error: {type(e).__name__}: {e}"
            if name in ("write_file", "edit_file", "run_command") and result.startswith("Error"):
                say(f"  {result[:160]}", RED)
            messages.append({"role": "tool", "content": clip(result), "tool_name": name})
    say(f"Stopped after {cfg['max_steps']} steps; say 'go on' to continue.", YELLOW)


def choose(cfg, data, have, vram, want, explicit_ctx):
    """Sets cfg's model and context from `want` (alias, tag, name) or the card; says what it picked and why."""
    m, ok = pick(data["models"], have, vram, want)
    if m is None:
        if want and ":" in want or (want and is_installed(want, have)):   # a name not in the list: use it as it is
            cfg["model"] = want
            say(f"{want} isn't in models.json: using it as it is (/add {want} GB puts it in the list).", DIM)
            return
        say(f"No model in models.json matches '{want}'. /models lists them.", YELLOW)
        return
    cfg["model"] = m["name"]
    if not explicit_ctx:
        cfg["num_ctx"] = int(m.get("ctx", cfg["num_ctx"]))
    if not ok:
        say(f"{m['name']} fits this card but isn't downloaded: /pull (or ollama pull {m['name']}).", YELLOW)


def pull(cfg, name):
    say(f"Downloading {name} (ollama pull)...", DIM)
    try:
        subprocess.run(["ollama", "pull", name])
    except OSError as e:
        say(f"Couldn't run ollama: {e}", RED)


def main():
    ap = argparse.ArgumentParser(description="Koios: a local coding agent (Ollama). --<alias or tag> picks a model, "
                                 "like --qwen or --coder7; with none, the best that fits your graphics card.")
    ap.add_argument("prompt", nargs="*", help="a request to start with (then it stays open; with --once it quits)")
    ap.add_argument("--model", help="a model by alias, tag or Ollama name")
    ap.add_argument("--host"); ap.add_argument("--ctx", type=int)
    ap.add_argument("--dir", default=os.getcwd(), help="the project folder (default: here)")
    ap.add_argument("--yes", action="store_true", help="start in auto mode: no asking before edits and commands")
    ap.add_argument("--plan", action="store_true", help="start in plan mode")
    ap.add_argument("--once", action="store_true", help="do the prompt, then quit")
    ap.add_argument("--models", action="store_true", help="list the models, what fits this card, and quit")
    ap.add_argument("--add-model", metavar="NAME", help="add an Ollama model to models.json (with --vram, --tags...)")
    ap.add_argument("--vram", type=float, default=0); ap.add_argument("--tags", default=""); ap.add_argument("--alias")
    a, extra = ap.parse_known_args()
    # --qwen, --coder7, --qwen2.5-coder:14b ...: a model by alias, tag or name
    want = a.model
    for x in extra:
        if x.startswith("--") and len(x) > 2:
            want = x[2:]
        else:
            a.prompt.append(x)
    cfg = load_cfg()
    host = a.host or os.environ.get("OLLAMA_HOST")
    if host:
        cfg["host"] = host if host.startswith("http") else "http://" + host
    if a.ctx:
        cfg["num_ctx"] = a.ctx
    data = load_models()
    if a.add_model:
        if a.vram <= 0:
            say("Say how much graphics memory it needs: --vram GB (the download size plus about 1-3 GB).", YELLOW)
            return 2
        m = add_model(data, a.add_model, a.vram, a.ctx or 8192, [t for t in a.tags.split(",") if t], a.alias)
        say(f"Added {m['name']} as --{m['alias']}. It's picked when it fits your card.", GREEN)
        return 0
    gpu, vram = detect_gpu()
    try:
        have = installed(cfg)
    except (urllib.error.URLError, OSError):
        say(f"Ollama isn't answering at {cfg['host']}: start it (ollama serve), or --host for another PC.", RED)
        return 1
    if a.models:
        say(f"{gpu}, {vram:.0f} GB")
        list_models(data, have, vram)
        return 0
    choose(cfg, data, have, vram, want if want else (None if cfg.get("model", "auto") == "auto" else cfg["model"]), bool(a.ctx))
    proj = Project(a.dir, False)
    mode = [3 if a.yes else 2 if a.plan else 0]

    def apply_mode():
        proj.mode = MODES[mode[0]][0]

    def cycle():
        mode[0] = (mode[0] + 1) % len(MODES)
        apply_mode()

    def prompt():
        name, colour, _ = MODES[mode[0]]
        tag = "" if mode[0] == 0 else f"{colour}[{name}]{END} "
        return f"{tag}{BLUE}>{END} "

    apply_mode()
    say(f"{BLUE}{BOLD}Koios{END} {DIM}{VERSION} - {cfg['model']} ({cfg['num_ctx'] // 1024}k) on {gpu.split(' (')[0]}"
        f"{f', {vram:.0f} GB' if vram else ''} - {proj.root}{END}")
    say("Type a request, or /help. Shift+Tab: modes.", DIM)
    messages = [{"role": "system", "content": system_prompt(proj)}]
    todos, history = [], []
    first = " ".join(a.prompt).strip()
    while True:
        if first:
            line, first = first, ""
            say(f"{prompt()}{line}")
        else:
            if a.once:
                return 0
            try:
                line = read_line(prompt, history, cycle).strip()
            except (EOFError, KeyboardInterrupt):
                return 0
        if not line:
            continue
        if line.startswith("/"):
            cmd, _, arg = line[1:].partition(" ")
            arg = arg.strip()
            if cmd in ("exit", "quit", "q"):
                return 0
            elif cmd == "help":
                say(HELP)
            elif cmd == "models":
                have = installed(cfg); say(f"{gpu}, {vram:.0f} GB"); list_models(data, have, vram)
            elif cmd == "model" and arg:
                choose(cfg, data, installed(cfg), vram, arg, False); save_cfg(cfg)
                say(f"Model: {cfg['model']} ({cfg['num_ctx'] // 1024}k)", DIM)
            elif cmd == "model":
                cfg["model"] = "auto"; save_cfg(cfg); choose(cfg, data, installed(cfg), vram, None, False)
                say(f"Back to picking by the card: {cfg['model']}", DIM)
            elif cmd == "add":
                parts = arg.split()
                if len(parts) >= 2:
                    try:
                        m = add_model(data, parts[0], float(parts[1]))
                        say(f"Added {m['name']} as /model {m['alias']}.", GREEN)
                    except ValueError:
                        say("/add NAME GB, like /add qwen3-coder:30b 20", YELLOW)
                else:
                    say("/add NAME GB, like /add qwen3-coder:30b 20", YELLOW)
            elif cmd == "pull":
                pull(cfg, arg or cfg["model"])
            elif cmd == "ctx" and arg.isdigit():
                cfg["num_ctx"] = int(arg); save_cfg(cfg); say(f"Context: {arg} tokens", DIM)
            elif cmd == "think":
                cfg["think"] = not cfg.get("think"); save_cfg(cfg); say(f"Thinking shown: {cfg['think']}", DIM)
            elif cmd in ("yes", "auto"):
                mode[0] = 3; apply_mode(); say("Auto mode: no asking before edits and commands.", YELLOW)
            elif cmd in ("ask", "normal"):
                mode[0] = 0; apply_mode(); say("Normal mode: asking before edits and commands.", DIM)
            elif cmd == "plan":
                mode[0] = 2; apply_mode(); say("Plan mode: it reads and plans, and changes nothing.", BLUE)
            elif cmd == "clear":
                messages = [{"role": "system", "content": system_prompt(proj)}]; todos.clear(); say("Started over.", DIM)
            elif cmd == "dir" and arg:
                proj = Project(arg, False); apply_mode(); messages = [{"role": "system", "content": system_prompt(proj)}]
                say(f"Now in {proj.root}", DIM)
            elif cmd == "undo":
                if not proj.backups:
                    say("Nothing to undo.", DIM)
                else:
                    full, old = proj.backups.pop()
                    if old is None:
                        os.remove(full)
                    else:
                        with open(full, "w", encoding="utf-8", newline="") as f:
                            f.write(old)
                    say(f"Undid the change to {proj.rel(full)}", GREEN)
                    messages.append({"role": "user", "content": f"(I undid your last change to {proj.rel(full)}.)"})
            else:
                say(HELP)
            continue
        messages.append({"role": "user", "content": line + (PLAN_NOTE if proj.mode == "plan" else "")})
        try:
            turn(cfg, proj, messages, todos)
        except KeyboardInterrupt:
            say("\n(stopped)", YELLOW)
        except (urllib.error.URLError, OSError, RuntimeError) as e:
            say(f"\nOllama: {e}", RED)
        if a.once:
            return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
