"""Koios - a coding agent in your terminal, on your own GPU: a local model (through Ollama) that reads, searches,
edits and runs things in your project, asking before it changes anything.

    python koios.py [--model qwen2.5-coder:14b] [--host http://127.0.0.1:11434] [--yes] [--dir PATH] [prompt]

Standard library only. Talks to Ollama's /api/chat with tools. Sized for a 16 GB Tesla P100 (qwen2.5-coder:14b);
a 6 GB card runs the 4B/7B models.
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
DEFAULTS = {"model": "qwen2.5-coder:14b", "host": "http://127.0.0.1:11434", "num_ctx": 16384, "temperature": 0.2,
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
        if self.auto.get(kind):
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
        out = "\n".join(f"{start + i:>5}  {l}" for i, l in enumerate(part))
        if start - 1 + count < len(lines):
            out += f"\n... ({len(lines)} lines in all; read on with offset {start + count})"
        return out or "(empty file)"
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
            n = old.count(old_text)
            if n == 0:
                return "Error: old_text isn't in the file. Read the file again and copy the text exactly."
            if n > 1 and not a.get("replace_all"):
                return f"Error: old_text is in the file {n} times. Add surrounding lines to make it unique, or set replace_all."
            new = old.replace(old_text, new_text) if a.get("replace_all") else old.replace(old_text, new_text, 1)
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
        "- For bigger tasks keep a todo checklist and tick items off.\n"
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


# ---- the session ----------------------------------------------------------------------------------------------
HELP = f"""{BOLD}Commands{END}
  /model NAME     switch the model (/models lists them)       /ctx N        context size
  /yes, /ask      stop or start asking before writes and commands
  /undo           take back the last file change               /clear        start over
  /think          show the model's thinking (models that have it)
  /dir PATH       work in another folder                       /exit         quit
  Anything else is a request. Ctrl+C stops an answer."""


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


def models(cfg):
    with urllib.request.urlopen(cfg["host"].rstrip("/") + "/api/tags", timeout=10) as r:
        return [m["name"] for m in json.load(r).get("models", [])]


def turn(cfg, proj, messages, todos):
    """The model works on the last request until it answers without a tool."""
    nudges, repeats, said = 0, 0, []
    for _ in range(cfg["max_steps"]):
        fit(messages, cfg["num_ctx"])
        t0 = time.time()
        content, calls, stats = chat(cfg, messages, cfg.get("think", False))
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
            messages.append({"role": "tool", "content": clip(result), "tool_name": name})
    say(f"Stopped after {cfg['max_steps']} steps; say 'go on' to continue.", YELLOW)


def main():
    ap = argparse.ArgumentParser(description="Koios: a local coding agent (Ollama)")
    ap.add_argument("prompt", nargs="*", help="a request to start with (then it stays open; with --once it quits)")
    ap.add_argument("--model"); ap.add_argument("--host"); ap.add_argument("--ctx", type=int)
    ap.add_argument("--dir", default=os.getcwd(), help="the project folder (default: here)")
    ap.add_argument("--yes", action="store_true", help="don't ask before writing files or running commands")
    ap.add_argument("--once", action="store_true", help="do the prompt, then quit")
    a = ap.parse_args()
    cfg = load_cfg()
    for k, v in (("model", a.model), ("host", a.host or os.environ.get("OLLAMA_HOST")), ("num_ctx", a.ctx)):
        if v:
            cfg[k] = v if k != "host" or v.startswith("http") else "http://" + v
    proj = Project(a.dir, a.yes)
    say(f"{BLUE}{BOLD}Koios{END} {DIM}{VERSION} - {cfg['model']} at {cfg['host']} - {proj.root}{END}")
    try:
        have = models(cfg)
    except (urllib.error.URLError, OSError):
        say(f"Ollama isn't answering at {cfg['host']}: start it (ollama serve), or --host for another PC.", RED)
        return 1
    if cfg["model"] not in have and cfg["model"] + ":latest" not in have:
        say(f"{cfg['model']} isn't downloaded here. Get it with: ollama pull {cfg['model']}", YELLOW)
        say("These are: " + ", ".join(have), DIM)
    say("Type a request, or /help.", DIM)
    messages = [{"role": "system", "content": system_prompt(proj)}]
    todos = []
    first = " ".join(a.prompt).strip()
    while True:
        if first:
            line, first = first, ""
            say(f"{BLUE}>{END} {line}")
        else:
            if a.once:
                return 0
            try:
                line = input(f"{BLUE}>{END} ").strip()
            except (EOFError, KeyboardInterrupt):
                say("")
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
                say("\n".join(models(cfg)))
            elif cmd == "model" and arg:
                cfg["model"] = arg; save_cfg(cfg); say(f"Model: {arg}", DIM)
            elif cmd == "ctx" and arg.isdigit():
                cfg["num_ctx"] = int(arg); save_cfg(cfg); say(f"Context: {arg} tokens", DIM)
            elif cmd == "think":
                cfg["think"] = not cfg.get("think"); save_cfg(cfg); say(f"Thinking shown: {cfg['think']}", DIM)
            elif cmd == "yes":
                proj.auto = {"write": True, "run": True}; say("Not asking before writes and commands.", YELLOW)
            elif cmd == "ask":
                proj.auto = {"write": False, "run": False}; say("Asking before writes and commands.", DIM)
            elif cmd == "clear":
                messages = [{"role": "system", "content": system_prompt(proj)}]; todos.clear(); say("Started over.", DIM)
            elif cmd == "dir" and arg:
                proj = Project(arg, False); messages = [{"role": "system", "content": system_prompt(proj)}]; say(f"Now in {proj.root}", DIM)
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
        messages.append({"role": "user", "content": line})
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
