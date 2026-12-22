#!/usr/bin/env python3
"""Log every shell command an agent runs, one line each, secrets masked (ADR 0013).

  command-log.py claude|codex|agy   the agent's post-tool hook: its JSON on stdin
  command-log.py show [--days N] [--agent A] [--repo R] [--failed] [text]
  command-log.py doctor             is each agent's hook installed, when did it last log
  command-log.py --test             self-check

Lines go to ~/.local/state/llm-log/YYYY-MM-DD.log:
  03:15:40  codex   archminimal-security   exit 1  make lint
As a hook it never blocks an agent: always exits 0 and prints nothing (agy: `{}`).
"""
import argparse
import contextlib
import datetime
import fcntl
import json
import os
import re
import shlex
import signal
import stat
import sys
import time
import unicodedata

KEEP_DAYS, MAX_CHARS, MAX_INPUT, SHOW_LINES = 30, 2000, 20000, 200
AGENTS = ("claude", "codex", "agy")
HIDDEN, MASK = "(not shown)", "[masked]"
FILE = re.compile(r"(\d{4}-\d\d-\d\d)\.log")
LINE = re.compile(r"(\d\d:\d\d:\d\d) +(\S+) +(\S+) +(ok|exit -?\d+|failed|bg|done) +(.*)")


def log_dir():
    return os.path.expanduser("~/.local/state/llm-log")


# ── What may be written ──────────────────────────────────────────────────────────────────
HEREDOC = re.compile(r"""(?<!<)<<(?!<)(-?)[ \t]*(?:'([^'\n]+)'|"([^"\n]+)"|(\\?)(?!\d+\b)([^\s;|&<>()'"`\\]+))(?=[\s;|&<>()]|$)""")


def drop_heredocs(cmd):
    """Replace each heredoc's body by its line count; None when its end isn't certain.
    `<<` in a quoted string is taken for one too: that only hides more."""
    lines, out, i = cmd.split("\n"), [], 0
    while i < len(lines):
        line, i, pos, shown = lines[i], i + 1, 0, ""
        found = list(HEREDOC.finditer(line))
        if i < len(lines) and len(found) != len(re.findall(r"(?<!<)<<(?!<|\s*\d+\b)", line)):
            return None
        for m in found:
            end, start = m[2] or m[3] or m[5], i
            while i < len(lines) and (lines[i].lstrip("\t") if m[1] else lines[i]) != end:
                i += 1
            if i == len(lines):
                if start < len(lines):
                    return None
                continue  # nothing follows, so nothing can leak
            if m[5] and not m[4] and i > start and lines[i - 1].endswith("\\"):
                return None  # a continued line: this may not be the end
            shown += line[pos:m.end()] + f" ({i - start} lines)"
            pos, i = m.end(), i + 1
        out.append(shown + line[pos:])
    return "\n".join(out)


def skip(s, i):
    """The index after the quoted or bracketed piece at i. An unclosed one raises."""
    c = s[i]
    if c == "\\":
        return min(i + 2, len(s))
    if c == "'" and s[i - 1:i] != "$":
        return s.index("'", i + 1) + 1
    if c in "'`":
        i += 1
        while s[i] != c:
            i += 2 if s[i] == "\\" else 1
        return i + 1
    if c == '"':
        i += 1
        while s[i] != '"':
            i = skip(s, i) if s[i] in "\\`" or s.startswith("$(", i) else i + 1
        return i + 1
    i += 2 if c == "$" else 1  # `$(` or `(`
    while s[i] != ")":
        if s[i] == "#" and s[i - 1] in " \t\n;(":
            i = s.index("\n", i)
        i = skip(s, i) if s[i] in "\\'\"`(" or s.startswith("$(", i) else i + 1
    return i + 1


SPACE = re.compile(r"[ \t]+")
REDIRECT = re.compile(r"&>>?|<<<|[<>]+[&|]?")
SEPARATOR = re.compile(r"\|\|?|&&?|[;\n⏎()]")


def split(s):
    """[(kind, text)]: kind is `space`, `sep`, `redirect` or `word`; joined, they are s again."""
    out, i = [], 0
    while i < len(s):
        for kind, rule in (("space", SPACE), ("redirect", REDIRECT), ("sep", SEPARATOR)):
            if m := rule.match(s, i):
                out.append((kind, m[0]))
                i = m.end()
                break
        else:
            start = i
            if s[i] == "#":
                i = (s + "\n").index("\n", i)
            while i < len(s) and (s[i] not in " \t\n;|&()<>⏎" or s[i] == "(" and s[i - 1] == "="):
                i = skip(s, i) if s[i] in "\\'\"`(" or s.startswith("$(", i) else i + 1
            out.append(("word", s[start:i]))
    return out


# looked up once, then taken whole: backtracking inside a long word would be quadratic
NAME = (r"(?<![\w.-])(?=[\w.-]*(?:TOKEN|SECRET|PASS|PWD|KEY|CREDENTIAL|_AUTH|AUTHORIZATION|COOKIE|X-AUTH))"
        r"[\w.-]++")
NAMED = re.compile(r"(?!key=lambda|(?-i:\A(?:OLD)?PWD=[/~.$]))" + NAME + r"(?:\\?[\"'])?\]?\s*[=:]\s*", re.I)
FLAG = re.compile(r"--?(?:" + NAME.replace(r"(?<![\w.-])", "") + ")", re.I)
HAS_NAME = re.compile(NAME, re.I)
# tool: its short options whose value is a secret, and long ones NAME doesn't catch
TOOLS = {"curl": ("uUb", ("--user", "--proxy-user", "--oauth2-bearer")), "sshpass": ("p", ()), "redis-cli": ("a", ()),
         "security": ("wp", ()), "mysql": ("p", ()), "mysqldump": ("p", ()), "mysqladmin": ("p", ()),
         "mariadb": ("p", ()), "mariadb-dump": ("p", ()), "ldapsearch": ("w", ()), "zip": ("P", ()),
         "7z": ("p", ()), "http": ("a", ("--auth",)), "https": ("a", ("--auth",))}
# echo and printf may be shown when piped into these; anything else may be reading a secret
PLAIN_READERS = {"grep", "rg", "sed", "awk", "jq", "tr", "cut", "wc", "sort", "uniq", "head", "tail",
                 "cat", "bc", "column", "nl", "rev", "xxd", "hexdump", "shasum", "sha256sum"}
SHAPES = [(re.compile(p, re.S | re.I), r) for p, r in (
    (r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)", MASK),
    (r"\b(bearer|basic)\s+[\w.~+/=-]{8,}", r"\1 " + MASK),
    (r"(://[^\s/:@\"']*:)[^\s/\"']+@", r"\1" + MASK + "@"),
    (r"(\bhttps?://)[^\s/:@\"']+@", r"\1" + MASK + "@"),
    (r"\b(?:gh[pousr]_\w{16,}|github_pat_\w+|glpat-[\w-]+|npm_\w{20,}|hf_\w{16,}|"
     r"[sr]k[-_][\w-]{16,}|(?:AKIA|ASIA)[0-9A-Z]{12,}|AIza[\w-]{20,}|xox[a-z]-[\w-]+|"
     r"xapp-[\w-]+|eyJ[\w-]{8,}\.[\w.-]+)", MASK),
)]


def shapes(s):
    for pattern, repl in SHAPES:
        s = pattern.sub(repl, s)
    return s


def bare(word):
    return word.strip("'\"")


def first(words):
    """The program a simple command runs, past assignments, wrappers and their options."""
    wrappers = {"command", "builtin", "exec", "env", "sudo", "time", "nohup"}
    return next((os.path.basename(bare(w)) for w in words
                 if not re.match(r"\w+=|-", w) and w not in wrappers), "")


def inner(text, depth):
    try:
        return mask(text, depth + 1)
    except (IndexError, ValueError, RecursionError):
        # prose with an apostrophe, not shell: fine unless it looks like it holds a secret
        risky = HAS_NAME.search(text) or any(re.search(rf"\b{t}\b", text) for t in TOOLS)
        return MASK if risky else text


def nested(word, depth):
    """Commands inside a word: `sh -c '…'`, "$(…)", `…`."""
    if word[0] == "#":
        return "#" + inner(word[1:], depth)
    if len(word) > 1 and word[0] in "'\"" and skip(word, 0) == len(word):
        return word[0] + inner(word[1:-1], depth) + word[0]
    out, i = "", 0
    while i < len(word):
        end = skip(word, i) if word[i] in "\\'\"`" or word.startswith("$(", i) else i + 1
        piece = word[i:end]
        if piece.startswith("$("):
            piece = "$(" + inner(piece[2:-1], depth) + ")"
        elif len(piece) > 2 and piece[0] in "'\"`":
            piece = piece[0] + inner(piece[1:-1], depth) + piece[0]
        out, i = out + piece, end
    return out


def mask_command(toks, depth, hide_args):
    """One simple command: whole arguments are masked, never parts of one."""
    words = [t for k, t in toks if k == "word"]
    names = [os.path.basename(bare(w)) for w in words]
    letters, longs = "", ()
    for tool in TOOLS.keys() & set(names):
        letters, longs = letters + TOOLS[tool][0], longs + TOOLS[tool][1]
    if {"docker", "podman", "helm"} & set(names) and "login" in names:
        letters += "p"
    short = re.compile(rf"(['\"]?-[A-Za-z0-9]*?[{letters}])(.*)", re.S) if letters else None
    out, hide_next, setter, named, n = [], False, False, False, 0
    for kind, w in toks:
        if kind != "word":
            hide_next = hide_next or w == "<<<"
            out.append(w)
            continue
        b, n = bare(w), n + 1
        login = {"vault": "login", "redis-cli": "auth"}
        rest = setter and named or hide_args and n > 1 or any(
            t in names and verb in map(str.lower, names[:n - 1]) for t, verb in login.items())
        if hide_next or rest:
            # an option here means the one before took no value: the secret is still to come
            hide_next = bool(FLAG.fullmatch(b) or b in longs or short and (m := short.fullmatch(w)) and not m[2])
            out.append(MASK)
            continue
        setter = setter or b in ("set", "put", "config") or b in ("create", "add") and bool({"secret", "secrets"} & set(names))
        named = named or bool(HAS_NAME.search(b))
        if m := NAMED.search(w):
            hide_next = m.end() == len(w)
            quote = w[0] if w[0] in "'\"" else ""
            before = quote + inner(w[len(quote):m.start()], depth)  # may hold a command of its own
            out.append(before + w[m.start():m.end()] + ("" if hide_next else MASK + quote))
        elif FLAG.fullmatch(b) or b in longs:
            hide_next = True
            out.append(w)
        elif any(b.startswith(x + "=") for x in longs):
            out.append(b.split("=")[0] + "=" + MASK)
        elif short and (m := short.fullmatch(w)):
            hide_next = not m[2]
            out.append(m[1] + (MASK if m[2] else ""))
        else:
            out.append(nested(w, depth))
    return "".join(out)


def mask(s, depth=0):
    """s with its secrets masked; raises when it can't be parsed as shell."""
    if depth > 8:
        raise ValueError("nested too deep")
    commands, seps = [[]], []
    for tok in split(shapes(s)):
        if tok[0] == "sep":
            seps.append(tok[1])
            commands.append([])
        else:
            commands[-1].append(tok)
    programs = [first([t for k, t in c if k == "word"]) for c in commands]
    out, reader = "", [False] * len(commands)  # does this pipeline go on to a possible secret reader?
    for i in range(len(seps) - 1, -1, -1):
        reader[i] = seps[i] == "|" and (programs[i + 1] not in PLAIN_READERS or reader[i + 1])
    # `(…) | x`, `{ …; } | x`, `done | x`: any echo before it may be what x reads
    starts = [next((t for k, t in c if k == "word"), "") for c in commands]
    grouped = any(reader[i] and (starts[i] in ("", "}", "done", "fi", "esac") or i and seps[i - 1] == ")")
                  for i in range(len(seps)))
    for i, c in enumerate(commands):
        echoes = any(k == "word" and os.path.basename(bare(t)) in ("echo", "printf") for k, t in c)
        out += mask_command(c, depth, echoes and (reader[i] or grouped))
        out += seps[i] if i < len(seps) else ""
    return out


def flat(s):
    """One line, without characters that could forge a line or drive a terminal."""
    s = s.strip().replace("\r\n", "\n").replace("\n", " ⏎ ").replace("\t", " ")
    return "".join(c for c in s if unicodedata.category(c)[0] != "C"
                   and unicodedata.category(c) not in ("Zl", "Zp"))


def clean(cmd):
    cmd = drop_heredocs(cmd)
    if cmd is None or len(cmd) > MAX_INPUT:
        return HIDDEN
    try:
        s = flat(mask(cmd.replace("\\\n", "")))  # continued lines joined, as the shell does
    except (IndexError, ValueError, RecursionError):
        return HIDDEN
    return s if len(s) <= MAX_CHARS else s[:MAX_CHARS] + "…"


def remask(s):
    """For `show`: a cut line may no longer parse."""
    try:
        return mask(s)
    except (IndexError, ValueError, RecursionError):
        return shapes(s)


def repo_name(cwd):
    """The folder holding the nearest .git, else cwd itself. No git call: nothing to wait for."""
    d = top = os.path.realpath(cwd)
    while True:
        if os.path.exists(os.path.join(d, ".git")):
            top = d
            break
        if os.path.dirname(d) == d:
            break
        d = os.path.dirname(d)
    return re.sub(r"\s", "_", flat(os.path.basename(top))) or "_"


# ── Files ────────────────────────────────────────────────────────────────────────────────
@contextlib.contextmanager
def folder(create=True):
    """The log folder as a descriptor: later opens can't be redirected by swapping it."""
    path = log_dir()
    if create:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with contextlib.suppress(FileExistsError):
            os.mkdir(path, 0o700)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if os.fstat(fd).st_uid != os.getuid():
            raise PermissionError("not mine")
        os.fchmod(fd, 0o700)
        yield fd
    finally:
        os.close(fd)


def open_file(dir_fd, name, flags):
    fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=dir_fd)
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1:
        os.close(fd)
        raise PermissionError("not a plain file of mine")
    return fd


def lock(fd):
    end = time.monotonic() + 1
    while True:
        try:
            return fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # freed when fd closes
        except BlockingIOError:
            if time.monotonic() > end:
                raise
            time.sleep(0.02)


def record(agent, cwd, result, command):
    now = datetime.datetime.now()
    line = f"{now:%H:%M:%S}  {agent:<6}  {repo_name(cwd):<21}  {result:<6}  {clean(command)}\n"
    with folder() as d:
        lock(d)
        fd = open_file(d, f"{now:%Y-%m-%d}.log", os.O_WRONLY | os.O_APPEND | os.O_CREAT)
        with open(fd, "wb") as f:
            f.write(line.encode())
        oldest = f"{now - datetime.timedelta(days=KEEP_DAYS):%Y-%m-%d}"
        for name in os.listdir(d):
            m = FILE.fullmatch(name)
            if m and m[1] < oldest:
                os.unlink(name, dir_fd=d)


def note_error(agent, error):
    """Time and error type only: the message could hold the command."""
    with contextlib.suppress(Exception), folder() as d:
        with open(open_file(d, "errors.log", os.O_RDWR | os.O_CREAT), "r+b") as f:
            old = f.read().splitlines(True)[-99:]
            f.seek(0)
            f.truncate()
            f.write(b"".join(old) + f"{datetime.datetime.now():%F %T}  {agent}  "
                                    f"{type(error).__name__}\n".encode())


def log(agent, cwd, result, command):
    """record(), but a failure is only noted: logging never stops the work."""
    try:
        record(agent, cwd, result, command)
    except Exception as e:
        note_error(agent, e)


# ── What each agent sends (payloads recorded 2026-12-23, see self_test) ──────────────────
def from_hook(agent, d):
    """(result, command), or None when the call wasn't a shell command."""
    if agent == "agy":
        call = d["toolCall"]
        if call["name"] != "run_command":
            return None
        # `error` stays empty on a failed command; agy's own status line leads `result`
        m = re.match(r"(?:Duration: [^\n]*\n)?Command exited with code (-?\d+)\.", d.get("result") or "")
        result = exit_result(int(m[1])) if m else "failed" if d.get("error") else "done"
        return result, call["args"]["CommandLine"]
    command = d["tool_input"].get("command")
    if d["tool_name"] not in ("Bash", "Monitor") or not isinstance(command, str):
        return None
    if agent == "codex":
        return "done", command  # its docs promise no exit code
    if d["hook_event_name"] == "PostToolUseFailure":
        m = re.match(r"Exit code (-?\d+)(?:\n|$)", d.get("error") or "")
        return (exit_result(int(m[1])) if m else "failed"), command
    r = d.get("tool_response")
    r = r if isinstance(r, dict) else {}
    if d["tool_name"] == "Monitor" or r.get("backgroundTaskId"):
        return "bg", command
    return ("failed" if r.get("interrupted") else "ok"), command


def exit_result(code):
    return "ok" if code == 0 else f"exit {code}"


def codex_event(ev, cwd):
    """Log a finished command from `codex exec --json` (called by codex.py)."""
    try:
        item = ev.get("item")
        if ev.get("type") != "item.completed" or item.get("type") != "command_execution":
            return
        code, command = item.get("exit_code"), item["command"]
        with contextlib.suppress(ValueError):  # unwrap `/bin/zsh -lc '…'`
            argv = shlex.split(command)
            if len(argv) == 3 and re.fullmatch(r"/\S*/(?:ba|z|da)?sh", argv[0]) and argv[1] in ("-lc", "-c"):
                command = argv[2]
        result = exit_result(code) if type(code) is int else \
            "failed" if item.get("status") == "failed" else "done"
    except Exception as e:
        return note_error("codex", e)
    log("codex", cwd, result, command)


def hook(agent):
    def late(*_):
        raise TimeoutError
    try:
        signal.signal(signal.SIGALRM, late)
        signal.alarm(4)  # the hook's own limit is 5 seconds
        d = json.load(sys.stdin)
        found = from_hook(agent, d)
        if found:
            record(agent, d.get("cwd") or os.getcwd(), *found)
    except Exception as e:
        note_error(agent, e)
    if agent == "agy":
        print("{}")


# ── Reading it ───────────────────────────────────────────────────────────────────────────
def entries(days):
    """(date, match) for every line, oldest first."""
    oldest = f"{datetime.date.today() - datetime.timedelta(days=days - 1):%Y-%m-%d}"
    try:
        with folder(create=False) as d:
            for name in sorted(os.listdir(d)):
                m = FILE.fullmatch(name)
                if m and m[1] >= oldest:
                    with open(open_file(d, name, os.O_RDONLY), encoding="utf-8", errors="replace") as f:
                        for line in f:
                            if e := LINE.fullmatch(line.rstrip("\n")):
                                yield m[1], e
    except FileNotFoundError:
        return


def show(a):
    text, found = (a.text or "").lower(), []
    for day, e in entries(a.days):
        _, agent, repo, result, command = e.groups()
        if (a.agent in (None, agent) and a.repo in (None, repo) and text in command.lower()
                and (not a.failed or result.startswith(("exit", "failed")))
                and not re.search(r"command-log\.py\S*\s+(?:show|doctor)\b", command)):
            found.append(f"{day} {e[0][:e.start(5) - e.start()]}{remask(command)}")
    if len(found) > SHOW_LINES:
        print(f"(newest {SHOW_LINES} of {len(found)})")
    print("\n".join(found[-SHOW_LINES:]) or "nothing found")


def doctor():
    home = os.path.expanduser("~")
    read = lambda p: open(p, encoding="utf-8").read()
    last = {}
    for day, e in entries(KEEP_DAYS + 1):
        last[e[2]] = f"{day} {e[1]}"
    copy = os.path.join(home, ".local/share/llm-log/command-log.py")
    for agent in AGENTS:
        try:
            if agent == "claude":
                plugins = json.loads(read(f"{home}/.claude/plugins/installed_plugins.json"))["plugins"]
                files = [p["installPath"] + "/hooks/hooks.json" for k, v in plugins.items()
                         if k.startswith("workflow@") for p in v]
            else:
                files = [home + {"codex": "/.codex/hooks.json", "agy": "/.gemini/config/hooks.json"}[agent]]
            ok = any("command-log.py" in read(f) for f in files)
        except (OSError, ValueError, KeyError, TypeError):
            ok = False
        print(f"{agent:<6}  hook {'installed' if ok else 'MISSING':<9}  last logged: {last.get(agent, 'never')}")
    try:
        print("copy    " + ("current" if read(copy) == read(__file__) else "DIFFERS from this script: make command-log"))
    except OSError:
        print("copy    MISSING, codex and agy run it: make command-log")
    print("codex: last logged includes codex.py calls; trust its hook in /hooks")
    with contextlib.suppress(FileNotFoundError), folder(create=False) as d:
        with open(open_file(d, "errors.log", os.O_RDONLY)) as f:
            print("lines not written (newest 5):\n" + "".join(f.readlines()[-5:]), end="")


def main(argv):
    if argv == ["--test"]:
        return self_test()
    if len(argv) == 1 and argv[0] in AGENTS:
        return hook(argv[0])
    ap = argparse.ArgumentParser(prog="command-log.py")
    sub = ap.add_subparsers(required=True, dest="cmd")
    s = sub.add_parser("show")
    s.add_argument("--days", type=int, default=1, choices=range(1, KEEP_DAYS + 2), metavar="N")
    s.add_argument("--agent", choices=AGENTS)
    s.add_argument("--repo")
    s.add_argument("--failed", action="store_true")
    s.add_argument("text", nargs="?")
    sub.add_parser("doctor")
    a = ap.parse_args(argv)
    show(a) if a.cmd == "show" else doctor()


def self_test():
    import io
    import subprocess
    import tempfile

    # nothing marked S3CR3T may survive, whatever the shape around it
    for cmd in (
        "API_TOKEN=%% make", "export DB_PASSWORD='%% with %%' && x", "x --password %%",
        "x --api-key=%% y", 'x --token "a %%"', "x --token \\\n  %%", "TOKEN=a\\ %% x",
        "%c %u https://h", "%c -su 'me:%%' https://h", "sshpass -p %% ssh h",
        "sshpass -p%% ssh h", "mysql -u root -p%% db", "git clone https://me:%%@h/r",
        "git clone https://%%@h/r", '%c -H "Authorization: Bearer %%" u',
        "%c -H 'X-Api-Key: %% %%' u", '%c -d \'{"password": "a %%"}\' u',
        '%c -d "{\\"token\\": \\"a %%\\"}" u', "%c 'https://h/?a=1&token=%%&b=2'",
        "echo %% | docker login --password-stdin", "echo '%%' | sudo -S id",
        "gh secret set NAME --body %%", "psql <<< '%% x'", "KEY=$(echo %%) x",
        "python3 -c \"token = '%%'\"", "x ghp_%%aaaaaaaaaaaaaaaaaa", "x sk-ant-%%aaaaaaaaaaaa",
        "x AKIA%%AAAAAAAAAA", "x eyJhbGciOiJ9.%%.x", "x xoxb-1-%%",
        "x '-----BEGIN PRIVATE KEY-----\n%%\n-----END PRIVATE KEY-----'",
        "cat <<EOF\n%%\nEOF", "cat <<'A' <<-\"B\"\n%%\nA\n%%\n\tB\nls", "cat <<\\E\n%%\nE",
        "codex.py ask <<'CODEX_PROMPT_END'\n%% don't\nCODEX_PROMPT_END",
        "git commit -m \"$(cat <<'EOF'\n%%\nEOF\n)\"",
        "docker run -e 'API_KEY=abc %%' app", "%c --user-agent demo %u https://a",
        "%c > out %u https://a 2>&1", "%c https://a --user=alice:%%", "%c -ume:'a %%' u",
        "redis-cli -p 6379 -a %% ping", "security add-generic-password -a alice -s demo -w %%",
        "gh secret set API --body 'abc;%%'", "printf '%s' 'abc|%%' | docker login --password-stdin",
        "echo %% | gh secret set API", "echo %% | gh auth login --with-token", "printf %% | cat | vault login -",
        "%c -H 'Authorization: Digest username=\"a\", response=\"%%\"' url",
        "cat <<EOF\nfoo\\\nEOF\n%%\nEOF", "cat <<'END'_DOC\nEND\n%%\nEND_DOC",
        "aws configure set aws_secret_access_key %%", "npm config set //r/:_authToken %%",
        "kubectl create secret generic db --from-literal=a=%%", "vault login %%", "sudo mysql -hh -p%% db",
        "bash -c '%c %u https://h'", "ssh h \"mysql -p%% db\"", "x=\"$(%c -u \"me:%%\" h)\"",
        "x=$(sshpass -p %% ssh h)", "x `sshpass -p %% ssh h`", "KEYS=(a %%) x", "x -k 'don\"t' --password '%%'",
        "git commit -m \"don't\" && x --token %%", "env -S \"it's --password %%\"", "TOKEN= %%",
        "sh -c '%c %u https://a/?key=demo'", "%c --oauth2-bearer %% https://a",
        "%c -b 'session=%%' https://a", "redis-cli AUTH %%", "git config --global github.token %%",
        "python -c 'import os; os.environ[\"API_TOKEN\"]=\"%%\"'",
        "command printf '%s' %% | docker login --password-stdin",
        "MYSQL_PWD=%% mysql", "x --pwd %%", "gpg --no-symkey-cache --passphrase %%",
        "if true; then echo %% | docker login --password-stdin; fi", "sudo -u bob echo %% | gh auth login",
        "(echo %%) | gh auth login", "{ echo a; echo %%; } | gh auth login",
        "(echo %%) 2>/dev/null | gh auth login", "{ echo %%; } 2>&1 | gh auth login",
        "for i in 1; do echo %%; done 2>&1 | gh auth login", "isql -k 'DRIVER=x;UID=sa;PWD=%%'", "x 'a PWD=%%'",
        "for i in 1; do printf %%; done | gh auth login", "cat <<EOF\n%%", "cat <<E\"O\"F\n%%\nEOF", "cat << $(x)\n%%", "echo '%%",
    ):
        cmd = cmd.replace("%c", "curl").replace("%u", "-u me:%%").replace("%%", "S3CR3T")  # spelled out, the fixtures would trip gitleaks
        assert "S3CR3T" not in clean(cmd), (cmd, clean(cmd))
        assert "S3CR3T" not in remask(clean(cmd)), clean(cmd)
    # ordinary commands stay readable
    for cmd in ("cargo test --locked", "mkdir -p a/b", "git log --author me", "echo \"it's\" # don't",
                "ssh git@host", "curl -sS https://h/x -o out", "redis-cli -p 6379 ping",
                "echo 'a|b' | grep a && echo done", "git commit -m \"it's done\"", "docker run -p 80:80 app",
                "x=\"$(git rev-parse \"HEAD\")\" && echo \"$x\" 2>&1 >/dev/null", "git add src/keys.rs a b",
                "python3 -c \"sorted(x, key=lambda y: y)\"", "for i in 1 2; do echo $i; done", "ls # it's", "PWD=/tmp ls", "(echo a; echo b) | sort", "python3 -c 'print(1 << 10)' ⏎ ls", "rg 'a|b' src", "echo $'it\\'s'", "echo $((1<<2))", "grep -n KEY f"):
        assert clean(cmd) == cmd, clean(cmd)
    assert clean("cat <<'EOF' > f\na\nb\nEOF\nls") == "cat <<'EOF' (2 lines) > f ⏎ ls"
    assert clean("echo a\x1b[31m\u2028\u202eb\tc") == "echo a[31mb c"
    assert clean("x" * 3000) == "x" * MAX_CHARS + "…" and clean("x" * (MAX_INPUT + 1)) == HIDDEN
    t0 = time.monotonic()
    for piece in ("key", "a.", "-p ", "curl ", '\\"', "echo ", "x:", "$(", "(", "'a' ", "echo x|", "\"$(a)\"", "a=("):
        clean(piece * (MAX_INPUT // len(piece)))
    assert time.monotonic() - t0 < 3, "masking must not hang on odd input"

    # payloads as each agent sent them, cut to the fields that matter
    claude = lambda ev, cmd, **kw: {"hook_event_name": ev, "tool_name": "Bash",
                                    "tool_input": {"command": cmd}, "cwd": "/", **kw}
    agy = lambda cmd, result, error="": {"hookEventName": "PostToolUse", "error": error, "result": result,
                                         "cwd": "/", "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}
    reply = {"stdout": "", "stderr": "", "interrupted": False}
    for agent, payload, want in (
        ("claude", claude("PostToolUse", "echo hi", tool_response=reply), "ok"),
        ("claude", claude("PostToolUse", "x", tool_response={**reply, "backgroundTaskId": "b"}), "bg"),
        ("claude", claude("PostToolUse", "x", tool_response={**reply, "interrupted": True}), "failed"),
        ("claude", claude("PostToolUseFailure", "x", error="Exit code 2\nno such file"), "exit 2"),
        ("claude", claude("PostToolUseFailure", "x", error="timed out\nExit code 0"), "failed"),
        ("codex", claude("PostToolUse", "x", tool_response="Exit code 1"), "done"),
        ("agy", agy("x", "Command exited with code 0.\n\nCommand output:\nhi\r\n"), "ok"),
        ("agy", agy("x", "Duration: 2s\nCommand exited with code 1.\n\nNo output"), "exit 1"),
        ("agy", agy("x", "Command output:\nCommand exited with code 0."), "done"),
        ("agy", agy("x", "", "boom"), "failed"),
    ):
        assert from_hook(agent, payload)[0] == want, (agent, payload)
    assert from_hook("claude", {**claude("PostToolUse", "x"), "tool_name": "Edit"}) is None

    home0 = os.environ.get("HOME")
    with tempfile.TemporaryDirectory() as home:
        os.environ["HOME"] = home
        try:
            d, today = log_dir(), f"{datetime.date.today():%Y-%m-%d}.log"
            repo = os.path.join(home, "my repo")
            os.makedirs(os.path.join(repo, ".git"))
            os.makedirs(os.path.join(repo, "sub"))
            me = [sys.executable, "-I", os.path.abspath(__file__)]
            run = lambda *a, data="": subprocess.run([*me, *a], input=data, capture_output=True, text=True)
            p = run("claude", data=json.dumps({**claude("PostToolUse", "TOKEN=S3CR3T make", tool_response=reply),
                                               "cwd": repo + "/sub"}))
            assert (p.returncode, p.stdout, p.stderr) == (0, "", ""), p
            line = open(os.path.join(d, today)).read()
            assert re.fullmatch(r"\d\d:\d\d:\d\d  claude  my_repo {14}  ok      TOKEN=\[masked\] make\n", line), line
            assert stat.S_IMODE(os.stat(d).st_mode) == 0o700
            assert stat.S_IMODE(os.stat(os.path.join(d, today)).st_mode) == 0o600
            # bad input: silent, noted by type only
            p = run("agy", data="not json S3CR3T")
            assert (p.returncode, p.stdout, p.stderr) == (0, "{}\n", ""), p
            err = open(os.path.join(d, "errors.log")).read()
            assert "JSONDecodeError" in err and "S3CR3T" not in err
            for _ in range(120):
                note_error("agy", ValueError())
            assert len(open(os.path.join(d, "errors.log")).readlines()) == 100
            # cleanup: only dated logs past 30 days
            day = lambda n: f"{datetime.date.today() - datetime.timedelta(days=n):%Y-%m-%d}.log"
            for name in (day(31), day(30), "notes.log", "1999-01-01.log.txt"):
                open(os.path.join(d, name), "w").close()
            for code, status, want in ((0, "completed", "ok"), (1, "failed", "exit 1"),
                                       (None, "failed", "failed"), (None, "?", "done")):
                codex_event({"type": "item.completed", "item": {
                    "type": "command_execution", "command": f"/bin/zsh -lc 'echo {want}'",
                    "exit_code": code, "status": status}}, repo)
                last = open(os.path.join(d, today)).read().splitlines()[-1]
                assert LINE.fullmatch(last).groups()[1:] == ("codex", "my_repo", want, f"echo {want}"), last
            codex_event({"type": "item.completed", "item": "a string"}, repo)
            assert sorted(os.listdir(d)) == sorted([today, day(30), "notes.log", "1999-01-01.log.txt", "errors.log"])
            # several writers at once: every line whole
            ps = [subprocess.Popen([*me, "codex"], stdin=subprocess.PIPE) for _ in range(8)]
            for n, p in enumerate(ps):
                p.stdin.write(json.dumps(claude("PostToolUse", f"job{n} " + "y" * 1500)).encode())
                p.stdin.close()
            assert [p.wait() for p in ps] == [0] * 8
            lines = open(os.path.join(d, today)).read().splitlines()
            assert len(lines) == 13 and all(LINE.fullmatch(x) for x in lines), len(lines)
            # reading
            log("claude", repo, "ok", "python3 command-log.py show job")
            out = run("show", "--agent", "codex", "JOB3").stdout
            assert out.count("\n") == 1 and "job3" in out, out
            assert run("show", "--failed", "--repo", "my_repo").stdout.count("\n") == 2
            assert run("show", "command-log").stdout == "nothing found\n"
            assert "claude  hook MISSING" in run("doctor").stdout
            # a held lock is given up on, a link or a pipe is refused
            with folder() as held:
                lock(held)
                t0 = time.monotonic()
                log("claude", repo, "ok", "x")
                assert 0.9 < time.monotonic() - t0 < 2
            victim = os.path.join(home, "victim")
            open(victim, "w").close()
            for make in (lambda p: os.symlink(victim, p), lambda p: os.link(victim, p), os.mkfifo):
                os.unlink(os.path.join(d, today))
                make(os.path.join(d, today))
                log("claude", repo, "ok", "x")
                assert os.path.getsize(victim) == 0
            os.rename(d, d + ".real")
            os.symlink(d + ".real", d)
            n = os.listdir(d + ".real")
            log("claude", repo, "ok", "x")
            assert os.listdir(d + ".real") == n
        finally:
            os.environ.pop("HOME") if home0 is None else os.environ.update(HOME=home0)
    print("command-log: all checks pass")


if __name__ == "__main__":
    main(sys.argv[1:])
