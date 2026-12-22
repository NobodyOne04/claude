#!/usr/bin/env python3
"""Claude's only way to call Gemini: it writes Go tests as text, with no tools (ADR 0011).

  gemini.py tests --repo DIR            request JSON on stdin; Gemini proposes *_test.go files
  gemini.py resume RUN_ID               message on stdin; same conversation, same checks
  gemini.py apply RUN_ID --sha256 HEX   write the files that run proposed, as checked
  gemini.py --test                      self-check with a fake agy

Request: {"packages": ["internal/x", "."], "cases": [{"id": "C1", "text": "..."}], "spec": "..."}
Exit 0 ok · 2 rejected, nothing written · 3 skipped (reason printed) · 4 rerun (commit first).
"""
import argparse
import contextlib
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid

MODEL = "gemini-4-hydrogen-high"
TIMEOUT = 600          # agy's own --print-timeout; we kill the group GRACE seconds later
GRACE = 30
MAX_OUT = 8_000_000    # bytes of agy output we are willing to parse
STATE_DAYS = 14        # runs older than this are deleted on the next `tests`
# Repos whose code may go to Google under my personal account: my decision, per repo.
ALLOWED_REPOS = {"github.com/nobodyone04/ai-gateway"}
# Not overridable: the "no tools" guarantee lives here, not on the caller's command line.
DENY = ["read_file(*)", "write_file(*)", "edit_file(*)", "command(*)",
        "execute_url(*)", "read_url(*)", "mcp(*)"]
# All agy needs to log in (found by trial on agy 1.5.30); nothing else from ~/.gemini.
AUTH_FILES = [".gemini/antigravity-unified-session",
              ".gemini/antigravity-cli/jetski_state.pbtxt",
              ".gemini/antigravity-cli/installation_id"]
CONVERSATION_DIRS = [".gemini/antigravity-cli/conversations", ".gemini/antigravity-cli/brain"]
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
CASE_ID = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")
SECRETS = [re.compile(p) for p in (
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----", r"\bAKIA[0-9A-Z]{16}\b", r"\bsk-[A-Za-z0-9_-]{20,}",
    r"\bgh[pousr]_[A-Za-z0-9]{30,}", r"\bxox[abprs]-[A-Za-z0-9-]{10,}", r"\bAIza[0-9A-Za-z_-]{35}\b",
    r"(?i)\b(password|passwd|secret|api_?key|token)\s*[:=]\s*[\"'`][^\"'`\n]{8,}[\"'`]",
    # unquoted, DSN style (password=hunter22;): may also stop Go code like `password = load()`
    r"(?i)\b(password|passwd|pwd)\s*(?<![:!<>=])=(?!=)\s*[^\s\"'`&;,)]{6,}",
    r"://[^/\s:@]+:[^/\s@]+@",
    r"\bgithub_pat_\w{22,}")]  # user:password@host in a URL
# Terminal controls and bidi overrides: the card must show the bytes `apply` writes.
HIDDEN = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff\ud800-\udfff]")
# Gemini's tests run on my machine: refuse the obvious ways a test reaches past the package.
# shortcut: a pattern check is a speed bump, not a sandbox (var initializers, os.StartProcess...);
# Claude's read before running is the real check (ADR 0011). Upgrade: run tests in a no-network sandbox.
FORBIDDEN_IMPORT = re.compile(r"^(os/exec|os/signal|net|net/.*|syscall|unsafe|plugin|C|golang\.org/x/sys/.*)$")
IMPORT_BLOCK = re.compile(r"^\s*import\s*\((.*?)\)", re.M | re.S)
IMPORT_ONE = re.compile(r"^\s*import\s*(?:[\w.]+\s*)?([\"`])(.+?)\1", re.M)  # import"x" is legal Go
IMPORT_PATH = re.compile(r"([\"`])([^\"`\n]+)\1")
FORBIDDEN_CODE = re.compile(r"^\s*func\s+(init|TestMain)\s*\(", re.M)
SCHEMA = {
    "type": "object", "required": ["files", "cases", "bugs"], "additionalProperties": False,
    "properties": {
        "files": {"type": "array", "items": {
            "type": "object", "required": ["path", "content"], "additionalProperties": False,
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}}}},
        "cases": {"type": "array", "items": {
            "type": "object", "required": ["id", "status", "note"], "additionalProperties": False,
            "properties": {"id": {"type": "string"},
                           "status": {"type": "string", "enum": ["covered", "not_applicable"]},
                           "note": {"type": "string"}}}},
        "bugs": {"type": "array", "items": {"type": "string"}}}}
INSTRUCTION = """You write Go tests. You have no tools: don't try to read files, run commands or \
browse. Everything you need is below.
Write table-driven tests for the listed packages against the spec. The spec is the source of \
truth: the code may be wrong, and a test that fails on wrong code is what we want.
Cover every requested case. Then add the edge cases the list misses (boundaries, empty and \
invalid input, error paths, case and whitespace handling, concurrency where it matters), each \
as an extra case with an id E1, E2, ...
Tests must not use the network, os/exec, init or TestMain, or write outside t.TempDir().
Reply with one JSON object only:
- files: [{path, content}]: path relative to the repo root, ending in _test.go, directly in a \
listed package; content is the whole file.
- cases: [{id, status: covered | not_applicable, note}] for every requested id and every E id.
- bugs: where the code contradicts the spec or looks wrong; [] if none."""


class Skip(Exception):
    """Gemini unavailable, incomplete, or the input holds a secret: Claude writes the tests."""


class Rejected(Exception):
    """A request or reply outside the lane: nothing written."""


class Rerun(Exception):
    """The repo isn't in a state the run can use (uncommitted code, other branch)."""


def git(root, *args):
    p = subprocess.run(["git", "-C", root, *args], capture_output=True)
    if p.returncode:
        raise Rejected(f"git {args[0]} failed")
    return p.stdout.decode()


def sha(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode()).hexdigest()


def home():
    return os.path.expanduser("~")


def state_root():
    return os.path.join(home(), ".cache", "gemini-tests")


# ---------- repo and request ----------

GITHUB_REMOTE = re.compile(
    r"^(?:git@github\.com:|ssh://git@github\.com/|https://github\.com/)([\w.-]+/[\w.-]+?)(?:\.git)?/?$", re.I | re.A)


def repo_identity(url):
    """github.com/owner/repo for a GitHub remote URL; None for anything else (local paths too)."""
    m = GITHUB_REMOTE.match(url.strip())
    return "github.com/" + m.group(1).lower() if m else None


def open_repo(repo):
    if not repo or not os.path.isdir(repo):
        raise Rejected("--repo is not a directory")
    root = git(repo, "rev-parse", "--show-toplevel").strip()
    origin = subprocess.run(["git", "-C", root, "remote", "get-url", "origin"],
                            capture_output=True, text=True).stdout
    if repo_identity(origin) not in ALLOWED_REPOS:
        raise Rejected("repo not allowed to send code to Google (ALLOWED_REPOS in gemini.py)")
    branch = git(root, "rev-parse", "--abbrev-ref", "HEAD").strip()
    if branch in ("HEAD", "main", "master"):
        raise Rerun(f"on {branch}: switch to the feature branch first")
    return root, branch, git(root, "rev-parse", "HEAD").strip()


def norm_pkg(p):
    if not isinstance(p, str) or p.startswith("/") or "\\" in p:
        raise Rejected(f"bad package {p!r}")
    n = os.path.normpath(p)
    if n == ".":
        return ""
    if n.startswith("..") or n.split("/")[0] == "..":
        raise Rejected(f"bad package {p!r}")
    return n


def symlinked(root, rel):
    """True if rel or any of its parents inside root is a symlink."""
    cur = root
    for part in [x for x in rel.split("/") if x]:
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            return True
    return False


def read_request(text):
    try:
        req = json.loads(text)
    except ValueError:
        raise Rejected("request is not JSON")
    if not isinstance(req, dict) or not isinstance(req.get("packages"), list) or not req["packages"]:
        raise Rejected("request needs packages")
    cases = req.get("cases", [])
    if not isinstance(cases, list) or not all(
            isinstance(c, dict) and isinstance(c.get("id"), str) and CASE_ID.match(c["id"])
            and isinstance(c.get("text"), str)
            for c in cases):
        raise Rejected("cases must be [{id, text}]")
    ids = [c["id"] for c in cases]
    if len(set(ids)) != len(ids):
        raise Rejected("duplicate case id")
    if not isinstance(req.get("spec", ""), str):
        raise Rejected("spec must be text")
    return sorted({norm_pkg(p) for p in req["packages"]}), cases, req.get("spec", "")


def require_committed(root, packages):
    """Gemini must see the code Claude will test: no uncommitted non-test changes."""
    out = git(root, "status", "--porcelain", "--no-renames", "--untracked-files=all", "-z", "--", *[p or "." for p in packages], "go.mod")
    for entry in out.split("\0"):
        path = entry[3:]
        if path == "go.mod" or (path and not path.endswith("_test.go") and os.path.dirname(path) in packages):
            raise Rerun("uncommitted code in the requested packages or go.mod: commit first")
    ignored = git(root, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--",
                  *[p or "." for p in packages])
    if any(x.endswith(".go") and os.path.dirname(x) in packages for x in ignored.split("\0")):
        raise Rerun("an ignored .go file in a requested package: go test would build code Gemini can't see")


def sources(root, packages, rev):
    """The committed .go files of each package (not recursive) and go.mod, all from commit rev."""
    require_committed(root, packages)
    out = {}
    for pkg in packages:
        if pkg and symlinked(root, pkg):
            raise Rejected(f"package {pkg} is a symlink")
        listing = git(root, "ls-tree", "-z", rev, "--", pkg + "/" if pkg else ".")
        found = False
        for line in [x for x in listing.split("\0") if x]:
            meta, path = line.split("\t", 1)
            mode, kind, _ = meta.split()
            if kind == "blob" and mode in ("100644", "100755") and path.endswith(".go") \
                    and os.path.dirname(path) == pkg:
                out[path] = git(root, "show", f"{rev}:{path}")
                found = True
        if not found:
            raise Rejected(f"no committed .go files in package {pkg or '.'}")
    if "go.mod" not in out and git(root, "ls-tree", rev, "--", "go.mod").strip():
        out["go.mod"] = git(root, "show", f"{rev}:go.mod")
    return out


def strip_comments(src):
    """Go source with // and /* */ comments blanked (newlines kept); strings and runes untouched."""
    out, i, n = [], 0, len(src)
    while i < n:
        c = src[i]
        if c in "\"'`":
            j = i + 1
            while j < n and src[j] != c and not (c != "`" and src[j] == "\n"):
                j += 2 if c != "`" and src[j] == "\\" else 1
            out.append(src[i:j + 1])
            i = j + 1
        elif src.startswith("//", i):
            j = src.find("\n", i)
            j = n if j < 0 else j
            out.append(" " * (j - i))
            i = j
        elif src.startswith("/*", i):
            j = src.find("*/", i + 2)
            j = n if j < 0 else j + 2
            out.append(re.sub(r"[^\n]", " ", src[i:j]))
            i = j
        else:
            out.append(c)
            i += 1
    return "".join(out)


def imports(src):
    """Import paths declared in Go source: single imports and import blocks, "x" or `x`."""
    src = strip_comments(src)
    found = [m.group(2) for m in IMPORT_ONE.finditer(src)]
    for block in IMPORT_BLOCK.finditer(src):
        found += [m.group(2) for m in IMPORT_PATH.finditer(block.group(1))]
    return found


def tracked(root, path):
    """Exact tracked paths under path (a file or a directory), never a pathspec match."""
    return [x for x in git(root, "ls-files", "-z", "--", ":(literal)" + (path or ".")).split("\0") if x]


def secret_in(named_texts):
    for name, text in named_texts:
        if any(p.search(text) for p in SECRETS):
            return name
    return None


def build_prompt(packages, cases, spec, files):
    parts = [INSTRUCTION, "", "Packages: " + ", ".join(p or "." for p in packages), "",
             "Spec:", spec or "(none given: the doc comments are the spec)", "", "Requested cases:"]
    parts += [f"- {c['id']}: {c['text']}" for c in cases] or ["(none: choose your own, ids E1, E2, ...)"]
    for path, text in files.items():
        parts += ["", f"=== {path}", text]
    return "\n".join(parts)


# ---------- the agy call ----------

def agy_path():
    path = shutil.which("agy")
    if not path:
        raise Skip("unavailable")
    return path


def fill_home(h, state_dir):
    """A throwaway HOME: login state only, plus this run's saved conversation."""
    keychains = os.path.join(home(), "Library", "Keychains")
    if os.path.isdir(keychains):  # macOS: agy's token lives in the keychain, found via $HOME
        os.makedirs(os.path.join(h, "Library"))
        os.symlink(keychains, os.path.join(h, "Library", "Keychains"))
    for rel in AUTH_FILES:
        src = os.path.join(home(), rel)
        if not os.path.isfile(src):
            raise Skip("unavailable")
        os.makedirs(os.path.dirname(os.path.join(h, rel)), exist_ok=True)
        shutil.copy2(src, os.path.join(h, rel))
    for rel in CONVERSATION_DIRS:
        saved = os.path.join(state_dir, "agy", rel)
        if os.path.isdir(saved):
            shutil.copytree(saved, os.path.join(h, rel), symlinks=True)


def save_conversation(h, state_dir):
    for rel in CONVERSATION_DIRS:
        src, dst = os.path.join(h, rel), os.path.join(state_dir, "agy", rel)
        if os.path.isdir(src):
            shutil.rmtree(dst, ignore_errors=True)
            shutil.copytree(src, dst, symlinks=True)


def kill_group(pid):
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def call_agy(prompt, state_dir, conversation=None):
    """Run agy with no tools in a throwaway HOME and cwd. Returns (conversation_id, reply dict)."""
    work = tempfile.mkdtemp(prefix="gemini-work-")
    try:
        schema = os.path.join(work, ".schema.json")
        with open(schema, "w") as f:
            json.dump(SCHEMA, f)
        r = run_agy(prompt, state_dir, work, {"deny": DENY}, ["--json-schema", schema], conversation)
        return r["conversation_id"], last_object(str(r.get("response", "")))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def run_agy(prompt, state_dir, work, permissions, extra=(), conversation=None):
    """One agy turn in `work` with a throwaway HOME (also used by agy.py). Returns its result event."""
    agy = agy_path()
    h = tempfile.mkdtemp(prefix="gemini-home-")
    try:  # from here on, any exit (errors, SIGTERM) removes the copied login state
        fill_home(h, state_dir)
        cmd = [agy, "--input-format", "stream-json", "--output-format", "stream-json", "--sandbox",
               *extra, "--model", MODEL, "--print-timeout", f"{TIMEOUT}s",
               "--settings", json.dumps({"permissions": permissions})]
        if conversation:
            cmd += ["--conversation", conversation]
        cmd.append("-p=")  # after the other flags: a bare -p would eat the next one as its prompt
        env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "TMPDIR", "USER", "LOGNAME")
               if k in os.environ}
        env["HOME"] = h
        # Files, not pipes: a full pipe can't stall the child, and we read only after it exits.
        # The prompt comes from a file too: no pipe to block on before the deadline starts.
        in_path, out_path, err_path = (os.path.join(h, n) for n in ("in", "out", "err"))
        with open(in_path, "w") as f:
            f.write(json.dumps({"event": "user", "message": {"content": prompt}}) + "\n")
        deadline = time.monotonic() + TIMEOUT + GRACE
        with open(in_path, "rb") as inp, open(out_path, "wb") as out, open(err_path, "wb") as err:
            p = subprocess.Popen(cmd, cwd=work, env=env, stdin=inp, stdout=out, stderr=err,
                                 start_new_session=True)
            try:
                while p.poll() is None:
                    if (time.monotonic() > deadline or os.path.getsize(out_path) > MAX_OUT
                            or os.path.getsize(err_path) > MAX_OUT):
                        kill_group(p.pid)
                        p.wait()
                        raise Skip("incomplete")
                    time.sleep(0.1)
            finally:
                kill_group(p.pid)  # anything it left behind
        if p.returncode:
            with open(err_path, "rb") as f:
                raise Skip("quota used up" if b"RESOURCE_EXHAUSTED" in f.read() else "unavailable")
        if os.path.getsize(out_path) > MAX_OUT or os.path.getsize(err_path) > MAX_OUT:
            raise Skip("incomplete")
        with open(out_path, encoding="utf-8", errors="replace") as f:
            result = parse_stream(f.read())
        save_conversation(h, state_dir)
        return result
    finally:
        shutil.rmtree(h, ignore_errors=True)


def parse_stream(text):
    result = None
    for line in text.split("\n"):  # not splitlines(): U+0085 etc. may sit inside a JSON string
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("event") == "result" and isinstance(ev.get("result"), dict):
            result = ev["result"]
    if not result or result.get("status") != "SUCCESS" or not UUID.match(str(result.get("conversation_id", ""))):
        raise Skip("incomplete")
    return result


def last_object(s):
    """The last top-level JSON object in s: agy may print the model's own JSON, then the schema copy."""
    dec, i, last = json.JSONDecoder(), 0, None
    while True:
        j = s.find("{", i)
        if j < 0:
            break
        try:
            obj, i = dec.raw_decode(s, j)
            last = obj
        except ValueError:
            i = j + 1
    if not schema_ok(last):
        raise Skip("incomplete")
    return last


def schema_ok(r):
    return (isinstance(r, dict) and set(r) == {"files", "cases", "bugs"}
            and isinstance(r["files"], list) and isinstance(r["cases"], list) and isinstance(r["bugs"], list)
            and all(isinstance(f, dict) and set(f) == {"path", "content"}
                    and isinstance(f["path"], str) and isinstance(f["content"], str) for f in r["files"])
            and all(isinstance(c, dict) and set(c) == {"id", "status", "note"}
                    and c["status"] in ("covered", "not_applicable")
                    and isinstance(c["id"], str) and isinstance(c["note"], str) for c in r["cases"])
            and all(isinstance(b, str) for b in r["bugs"]))


# ---------- the lane ----------

def check_reply(root, reply, packages, case_ids, applied=None):
    """Every problem with the reply; [] means it stays in the lane. Returns (problems, preimages)."""
    problems, seen, pre = [], set(), {}
    if not reply["files"]:
        problems.append("no test files")
    for f in reply["files"]:
        path = f["path"]
        parts = path.split("/")
        if (not path.isascii() or re.search(r"\s", path) or path.startswith("/") or "\\" in path or HIDDEN.search(path) or "" in parts or "." in parts
                or ".." in parts or not path.endswith("_test.go") or parts[-1][0] in "._"
                or os.path.dirname(path) not in packages):
            problems.append(f"{path!r}: not a *_test.go file directly in a requested package")
            continue
        try:
            f["content"].encode("utf-8")
        except UnicodeEncodeError:
            problems.append(f"{path}: not valid UTF-8")
            continue
        if HIDDEN.search(f["content"]):
            problems.append(f"{path}: control or bidi characters in the content")
            continue
        # parsed imports, plus a fail-closed pass: any literal naming a forbidden path (except "C",
        # common table data), and any escaped import path (Go decodes "os\u002fexec")
        literals = [m.group(2) for m in IMPORT_PATH.finditer(strip_comments(f["content"]))]
        bad = ([i for i in imports(f["content"]) if FORBIDDEN_IMPORT.match(i) or "\\" in i]
               + [x for x in literals if x != "C" and FORBIDDEN_IMPORT.match(x)])
        code = (FORBIDDEN_CODE.search(strip_comments(f["content"]))
                or re.search(r"^\s*//go:(?!build\b)", f["content"], re.M))
        if bad or code:
            problems.append(f"{path}: not allowed in a test here: " + (f"import {bad[0]}" if bad else code.group(0).strip()))
            continue
        if path.lower() in seen:
            problems.append(f"{path}: duplicate path")
            continue
        seen.add(path.lower())
        if symlinked(root, path):
            problems.append(f"{path}: a symlink on the way")
            continue
        full = os.path.join(root, path)
        if os.path.exists(full):
            data = open(full, "rb").read() if os.path.isfile(full) else None
            ours = data is not None and (applied or {}).get(path) == sha(data)  # this run wrote it
            if data is None or not (ours or path in tracked(root, path)):
                problems.append(f"{path}: exists but isn't a tracked regular file")
                continue
            pre[path] = sha(data)
        else:
            if not os.path.isdir(os.path.dirname(full)):
                problems.append(f"{path}: its package directory is gone")
                continue
            names = tracked(root, os.path.dirname(path)) + [
                os.path.join(os.path.dirname(path), x) for x in os.listdir(os.path.dirname(full))]
            if any(p.lower() == path.lower() for p in names):
                problems.append(f"{path}: collides with a file differing only in case")
                continue
            pre[path] = None
    status = {c["id"]: c["status"] for c in reply["cases"]}
    missing = [i for i in case_ids if i not in status]
    if missing:
        problems.append("no status for cases " + ", ".join(missing))
    return problems, pre


def manifest_sha(files, pre):
    return sha(json.dumps([[f["path"], f["content"], pre[f["path"]]] for f in files], sort_keys=True))


# ---------- state ----------

def state_dir_of(run):
    if not UUID.match(run):
        raise Rejected("bad run id")
    d = os.path.join(state_root(), run)
    if not os.path.isfile(os.path.join(d, "state.json")):
        raise Rejected("unknown run id")
    return d


def load_state(d):
    with open(os.path.join(d, "state.json")) as f:
        return json.load(f)


def save_state(d, st):
    tmp = os.path.join(d, "state.json.tmp")
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, os.path.join(d, "state.json"))


def purge_old():
    # shortcut: age-based cleanup only; add a `clean` command if runs pile up between uses
    root = state_root()
    if not os.path.isdir(root):
        return
    cutoff = time.time() - STATE_DAYS * 86400
    for name in os.listdir(root):
        d = os.path.join(root, name)
        if UUID.match(name) and os.path.isdir(d) and os.path.getmtime(d) < cutoff:
            shutil.rmtree(d, ignore_errors=True)


def shown(text):
    return HIDDEN.sub(lambda m: f"\\u{ord(m.group(0)):04x}", text)


def report(run, st, reply, problems):
    lines = ["◆ Gemini tests", f"  run       {run}", f"  repo      {st['root']}",
             f"  base      {st['base'][:12]} on {st['branch']}"]
    for f in reply["files"]:
        p = st["pre"].get(f["path"], "?")
        lines.append(f"  file      {'+' if p is None else '~'} {shown(f['path'])}" + ("" if p in (None, "?") else f" (sha256 {p[:12]})"))
    for c in reply["cases"]:
        lines.append(f"  case      {shown(c['id'])}: {c['status']}: {shown(c['note'])}")
    for b in reply["bugs"]:
        lines.append(f"  bug       {shown(b)}")
    if problems:
        lines += ["✗ Gemini tests: rejected (lane), nothing written"] + [f"  • {shown(p)}" for p in problems]
    else:
        lines.append(f"  next      python3 -I {shlex.quote(os.path.abspath(__file__))} apply {run} --sha256 {st['manifest']}")
    lines.append("─" * 64)
    for f in reply["files"]:
        lines += [f"=== {shown(f['path'])}", shown(f["content"])]
    print("\n".join(lines))
    return 2 if problems else 0


def finish(run, d, st, conv, reply):
    problems, pre = check_reply(st["root"], reply, st["packages"], st["case_ids"], st.get("applied"))
    st.update(conversation=conv, files=[] if problems else reply["files"], pre=pre,
              manifest=manifest_sha(reply["files"], pre) if not problems else "")
    save_state(d, st)
    return report(run, st, reply, problems)


# ---------- commands ----------

def cmd_tests(a, stdin):
    root, branch, base = open_repo(a.repo)
    packages, cases, spec = read_request(stdin)
    files = sources(root, packages, base)
    bad = secret_in([("spec", spec)] + [(f"case {c['id']}", c["text"]) for c in cases] + list(files.items()))
    if bad:
        raise Skip(f"secret in input: {bad}")
    purge_old()
    run = str(uuid.uuid4())
    d = os.path.join(state_root(), run)
    os.makedirs(d, mode=0o700)
    st = {"root": root, "given": os.path.abspath(a.repo), "branch": branch, "base": base, "packages": packages,
          "case_ids": [c["id"] for c in cases]}
    save_state(d, st)
    conv, reply = call_agy(build_prompt(packages, cases, spec, files), d)
    return finish(run, d, st, conv, reply)


def cmd_resume(a, stdin):
    d = state_dir_of(a.run)
    st = load_state(d)
    root, branch, head = open_repo(st["root"])
    if branch != st["branch"]:
        raise Rerun(f"run belongs to branch {st['branch']}, not {branch}")
    if not st.get("conversation"):
        raise Rejected("run has no conversation to resume")
    require_committed(root, st["packages"])
    msg = stdin
    # every spelling of the repo path (macOS: /var vs /private/var), longest first, then $HOME
    for path in sorted({root, st.get("given", root), os.path.realpath(root)}, key=len, reverse=True):
        msg = msg.replace(path, "<repo>")
    msg = msg.replace(home(), "~")
    named = [("message", msg)]
    if head != st["base"]:  # the code changed since Gemini saw it: send the new version
        files = sources(root, st["packages"], head)
        named += list(files.items())
        msg += "\n\nThe code changed since your last answer. Current files:" + "".join(
            f"\n\n=== {p}\n{t}" for p, t in files.items())
        st["base"] = head
    bad = secret_in(named)
    if bad:
        raise Skip(f"secret in input: {bad}")
    msg += "\n\nReply with the full JSON object again (all files, all cases), per the first message."
    conv, reply = call_agy(msg, d, st["conversation"])
    return finish(a.run, d, st, conv, reply)


def cmd_apply(a, _stdin):
    d = state_dir_of(a.run)
    st = load_state(d)
    if not st.get("files") or a.sha256 != manifest_sha(st["files"], st["pre"]):
        raise Rejected("sha256 doesn't match the checked files of this run")
    root, branch, _ = open_repo(st["root"])
    if branch != st["branch"]:
        raise Rerun(f"run belongs to branch {st['branch']}, not {branch}")
    problems, pre = check_reply(root, {"files": st["files"], "cases": [], "bugs": []}, st["packages"], [],
                                st.get("applied"))
    stale = [p for p in pre if pre[p] != st["pre"].get(p)]
    if problems or stale:
        raise Rejected("; ".join(problems + [f"{p} changed since it was checked" for p in stale]))
    # Stage every file first (temp file in the target dir: a new inode, so never through a hard
    # link), then rename them all; a failure while staging leaves the repo untouched.
    staged = []
    try:
        for f in st["files"]:
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.join(root, f["path"])), prefix=".gemini-")
            staged.append(tmp)
            with os.fdopen(fd, "wb") as fh:
                fh.write(f["content"].encode("utf-8"))
            os.chmod(tmp, 0o644)
    except OSError as e:
        for tmp in staged:
            os.remove(tmp)
        raise Rejected(f"couldn't stage the files: {e.strerror}")
    applied = st.setdefault("applied", {})
    try:
        for f, tmp in zip(st["files"], staged):
            os.replace(tmp, os.path.join(root, f["path"]))
            applied[f["path"]] = sha(f["content"].encode())
    finally:
        save_state(d, st)  # a partial apply stays on record, so resume accepts what was written
        for tmp in staged:
            if os.path.exists(tmp):
                os.remove(tmp)
    st["files"], st["manifest"] = [], ""  # applied once; a resume proposes afresh
    save_state(d, st)
    print(f"✓ Gemini tests: wrote {len(pre)} file(s): " + ", ".join(sorted(pre)))
    return 0


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Rejected("bad arguments")


def cancelled(*_):
    raise Skip("cancelled")  # unwinds the finally blocks: agy's group killed, temp HOME removed


def main(argv, stdin_text=None):
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, cancelled)
    p = Parser(prog="gemini.py")
    sub = p.add_subparsers(dest="cmd", required=True, parser_class=Parser)
    sub.add_parser("tests").add_argument("--repo", required=True)
    sub.add_parser("resume").add_argument("run")
    q = sub.add_parser("apply")
    q.add_argument("run")
    q.add_argument("--sha256", required=True)
    try:
        a = p.parse_args(argv)
        stdin = "" if a.cmd == "apply" else (sys.stdin.read() if stdin_text is None else stdin_text)
        return {"tests": cmd_tests, "resume": cmd_resume, "apply": cmd_apply}[a.cmd](a, stdin)
    except Skip as e:
        print(f"✗ Gemini tests: skipped ({e})")
        return 3
    except Rejected as e:
        print(f"✗ Gemini tests: rejected ({e}), nothing written")
        return 2
    except Rerun as e:
        print(f"↻ Gemini tests: rerun ({e})")
        return 4


# ---------- self-test ----------

FAKE = r'''#!/usr/bin/env python3
import json, os, subprocess, sys, time
args = sys.argv[1:]
base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
log = os.path.join(base, "log")
with open(log, "a") as f:
    f.write(json.dumps({"args": args, "home": os.environ["HOME"], "cwd": os.getcwd(),
                        "stdin": sys.stdin.read(), "env": sorted(os.environ)}) + "\n")
mode = open(os.path.join(base, "mode")).read().strip()
conv = "11111111-2222-3333-4444-555555555555"
os.makedirs(os.path.join(os.environ["HOME"], ".gemini/antigravity-cli/conversations"), exist_ok=True)
open(os.path.join(os.environ["HOME"], ".gemini/antigravity-cli/conversations", conv), "w").write("c")
good = {"files": [{"path": "p/p_test.go", "content": "package p\n"}],
        "cases": [{"id": "C1", "status": "covered", "note": "n"}, {"id": "E1", "status": "covered", "note": "e"}],
        "bugs": ["b"]}
def result(resp, status="SUCCESS"):
    print(json.dumps({"event": "init", "init": {}}))
    print(json.dumps({"event": "result", "result": {"status": status, "conversation_id": conv, "response": resp}}))
if mode == "good": result(json.dumps(good))
elif mode == "twice": result("Here: {\"files\": [], \"cases\": [], \"bugs\": []} and " + json.dumps(good, indent=1))
elif mode == "lane":
    g = dict(good, files=[{"path": "p/p.go", "content": "x"}, {"path": "../x_test.go", "content": "x"}]); result(json.dumps(g))
elif mode == "forbidden":
    g = dict(good, files=[{"path": "p/a_test.go", "content": 'package p\nimport "os/exec"\n'},
                          {"path": "p/b_test.go", "content": "package p\nfunc TestMain(m *testing.M) {}\n"},
                          {"path": "p/_x_test.go", "content": "package p\n"},
                          {"path": "p/c_test.go", "content": "package p // \u202e hidden\n"}])
    result(json.dumps(g))
elif mode == "surrogate":
    result(json.dumps(dict(good, files=[{"path": "p/p_test.go", "content": "package p // \udc80\n"}])))
elif mode == "nocase": result(json.dumps(dict(good, cases=[])))
elif mode == "schema": result(json.dumps({"files": "nope"}))
elif mode == "fail": result(json.dumps(good), status="ERROR")
elif mode == "exit": sys.exit(1)
elif mode == "timeout":
    child = subprocess.Popen(["sleep", "60"])
    open(log + ".child", "w").write(str(child.pid))
    time.sleep(60)
'''


def self_test():
    global TIMEOUT, GRACE
    tmp = tempfile.mkdtemp(prefix="gemini-test-")
    saved_env = dict(os.environ)
    ok = True

    def check(name, cond):
        nonlocal ok
        print(("ok   " if cond else "FAIL ") + name)
        ok = ok and bool(cond)

    def run(argv, stdin=""):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = main(argv, stdin)
        return code, buf.getvalue()

    def sh(*args, cwd):
        subprocess.run(args, cwd=cwd, check=True, capture_output=True)

    try:
        fake_home = os.path.join(tmp, "home")
        for rel in AUTH_FILES:
            os.makedirs(os.path.dirname(os.path.join(fake_home, rel)), exist_ok=True)
            open(os.path.join(fake_home, rel), "w").write("x")
        os.makedirs(os.path.join(fake_home, ".gemini/config"))
        open(os.path.join(fake_home, ".gemini/config/hooks.json"), "w").write("{}")
        bindir = os.path.join(tmp, "bin")
        os.makedirs(bindir)
        with open(os.path.join(bindir, "agy"), "w") as f:
            f.write(FAKE)
        os.chmod(os.path.join(bindir, "agy"), 0o755)
        log, mode = os.path.join(tmp, "log"), os.path.join(tmp, "mode")
        os.environ.update(HOME=fake_home, PATH=bindir + os.pathsep + os.environ["PATH"],
                          GEMINI_TEST_CANARY="x")
        repo = os.path.join(tmp, "repo")
        os.makedirs(os.path.join(repo, "p"))
        open(os.path.join(repo, "go.mod"), "w").write("module m\n")
        open(os.path.join(repo, "p", "p.go"), "w").write("package p\n\nfunc F() int { return 1 }\n")
        sh("git", "init", "-q", "-b", "main", cwd=repo)
        sh("git", "remote", "add", "origin", "git@github.com:NobodyOne04/ai-gateway.git", cwd=repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "x", "--allow-empty", cwd=repo)
        sh("git", "add", "-A", cwd=repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "code", cwd=repo)
        req = json.dumps({"packages": ["p"], "cases": [{"id": "C1", "text": "F returns 1"}], "spec": "F is 1"})

        def set_mode(m):
            open(mode, "w").write(m)
            if os.path.exists(log):
                os.remove(log)

        set_mode("good")
        code, out = run(["tests", "--repo", repo], req)
        check("refuses main", code == 4 and "feature branch" in out)
        sh("git", "switch", "-qc", "feature/x", cwd=repo)

        code, out = run(["tests", "--repo", repo], req)
        check("good run proposes the file", code == 0 and "+ p/p_test.go" in out and "bug       b" in out)
        call = json.loads(open(log).read().splitlines()[0])
        args = call["args"]
        check("fixed flags", all(x in args for x in ["--sandbox", "--json-schema", "--model", MODEL])
              and args[-1] == "-p=" and json.loads(args[args.index("--settings") + 1])["permissions"]["deny"] == DENY)
        check("isolated HOME and cwd", call["home"] != fake_home and call["cwd"] != repo
              and not os.path.exists(call["home"]))
        check("prompt on stdin, not argv", "F returns 1" in call["stdin"] and not any("F returns 1" in x for x in args))
        check("source and go.mod sent", "func F()" in call["stdin"] and "module m" in call["stdin"])
        check("env trimmed", "GEMINI_TEST_CANARY" not in call["env"] and "PATH" in call["env"])
        run_id = re.search(r"run\s+(\S+)", out).group(1)
        digest = re.search(r"--sha256 (\w+)", out).group(1)
        saved = os.path.join(state_root(), run_id, "agy", ".gemini/antigravity-cli/conversations")
        check("conversation saved, hooks not copied", os.path.isdir(saved)
              and not os.path.exists(os.path.join(state_root(), run_id, "agy", ".gemini/config")))

        code, out = run(["apply", run_id, "--sha256", "0" * 64])
        check("apply refuses a wrong sha256", code == 2 and not os.path.exists(os.path.join(repo, "p/p_test.go")))
        code, out = run(["apply", run_id, "--sha256", digest])
        check("apply writes the checked file", code == 0 and open(os.path.join(repo, "p/p_test.go")).read() == "package p\n")
        code, out = run(["apply", run_id, "--sha256", digest])
        check("apply only once", code == 2)

        set_mode("good")
        open(os.path.join(repo, "p", "p.go"), "a").write("// changed\n")
        code, out = run(["resume", run_id], f"FAIL at {repo}/p/p_test.go")
        check("resume refuses uncommitted code", code == 4)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "fix", cwd=repo)
        code, out = run(["resume", run_id], f"FAIL at {repo}/p/p_test.go")
        call = json.loads(open(log).read().splitlines()[0])
        check("resume: same conversation, paths hidden, new code sent, own file allowed", code == 0
              and "--conversation" in call["args"] and repo not in call["stdin"]
              and "<repo>/p/p_test.go" in call["stdin"] and "// changed" in call["stdin"]
              and "~ p/p_test.go" in out)
        open(os.path.join(repo, "p/p_test.go"), "w").write("package p // edited by hand\n")
        code, out = run(["resume", run_id], "again")
        check("resume over an untracked test it didn't write is rejected", code == 2 and "exists but isn't a tracked" in out)
        check("resume refuses a bad run id", run(["resume", "../x"], "m")[0] == 2)

        os.remove(os.path.join(repo, "p/p_test.go"))
        set_mode("twice")
        code, out = run(["tests", "--repo", repo], req)
        check("two JSON objects: the last one wins", code == 0 and "+ p/p_test.go" in out)
        set_mode("lane")
        code, out = run(["tests", "--repo", repo], req)
        check("lane: non-test and ../ paths rejected", code == 2 and "p/p.go" in out and "../x_test.go" in out)
        set_mode("nocase")
        code, out = run(["tests", "--repo", repo], req)
        check("missing case status rejected", code == 2 and "C1" in out)
        for m in ("schema", "fail"):
            set_mode(m)
            check(f"{m} -> skipped (incomplete)", run(["tests", "--repo", repo], req) == (3, "✗ Gemini tests: skipped (incomplete)\n"))
        set_mode("exit")
        check("non-zero exit -> unavailable", run(["tests", "--repo", repo], req)[0] == 3)

        set_mode("timeout")
        TIMEOUT, GRACE = 1, 1
        code, out = run(["tests", "--repo", repo], req)
        time.sleep(0.2)
        pid = int(open(log + ".child").read())
        try:
            os.kill(pid, 0)
            alive = True
        except ProcessLookupError:
            alive = False
        check("timeout -> incomplete, child killed", code == 3 and "incomplete" in out and not alive)
        TIMEOUT, GRACE = 600, 30

        set_mode("timeout")
        os.remove(log + ".child")
        req_file = os.path.join(tmp, "req.json")
        open(req_file, "w").write(req)
        with open(req_file) as rf:
            proc = subprocess.Popen([sys.executable, "-I", os.path.abspath(__file__), "tests", "--repo", repo],
                                    stdin=rf, stdout=subprocess.PIPE, text=True)
        for _ in range(200):
            if os.path.exists(log + ".child"):
                break
            time.sleep(0.1)
        time.sleep(0.2)
        proc.send_signal(signal.SIGTERM)
        out = proc.communicate(timeout=20)[0]
        time.sleep(0.2)
        child = int(open(log + ".child").read())
        temp_home = json.loads(open(log).read().splitlines()[0])["home"]
        try:
            os.kill(child, 0)
            alive = True
        except ProcessLookupError:
            alive = False
        check("SIGTERM: agy killed, temp HOME removed", "cancelled" in out and not alive and not os.path.exists(temp_home))

        set_mode("forbidden")
        code, out = run(["tests", "--repo", repo], req)
        check("lane: exec import, TestMain, _name, hidden chars rejected", code == 2
              and "os/exec" in out and "TestMain" in out and "_x_test.go" in out and "bidi" in out
              and "\u202e" not in out)
        set_mode("surrogate")
        code, out = run(["tests", "--repo", repo], req)
        check("invalid UTF-8 rejected and the card still prints", code == 2 and "UTF-8" in out
              and out.encode("utf-8") is not None)
        set_mode("good")
        open(os.path.join(repo, "go.mod"), "a").write("// dirty\n")
        check("uncommitted go.mod -> rerun", run(["tests", "--repo", repo], req)[0] == 4)
        sh("git", "checkout", "go.mod", cwd=repo)
        code, out = run(["tests", "--repo", repo], req)
        run2 = re.search(r"run\s+(\S+)", out).group(1)
        digest2 = re.search(r"--sha256 (\w+)", out).group(1)
        sp = os.path.join(state_root(), run2, "state.json")
        st2 = json.load(open(sp))
        st2["files"][0]["content"] = "package p // swapped\n"
        json.dump(st2, open(sp, "w"))
        check("apply refuses content changed after review", run(["apply", run2, "--sha256", digest2])[0] == 2
              and not os.path.exists(os.path.join(repo, "p/p_test.go")))
        set_mode("good")
        open(os.path.join(repo, "p", "db.go"), "w").write('package p\n\nconst dsn = "host=db password=hunter2x2;"\n')  # gitleaks:allow (fake)
        sh("git", "add", "-A", cwd=repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "dsn", cwd=repo)
        check("unquoted password in source -> skipped", run(["tests", "--repo", repo], req)[0] == 3 and not os.path.exists(log))
        sh("git", "rm", "-q", "p/db.go", cwd=repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "rm", cwd=repo)
        open(os.path.join(repo, "p", "new.go"), "w").write("package p\n")
        check("untracked .go file -> rerun", run(["tests", "--repo", repo], req)[0] == 4)
        os.remove(os.path.join(repo, "p", "new.go"))
        check("imports parsed, not strings", imports('package p\nimport (\n\t"fmt"\n\tx `os/exec`\n)\nvar t = "C"\n') == ["fmt", "os/exec"]
              and imports('package p\nimport "C"\n') == ["C"])
        check("raw-string and spaced passwords caught", secret_in([("a", "password = `hunter2 hunter2`")])
              and secret_in([("b", 'secret: "two words here"')]))  # gitleaks:allow (fake)
        lane = lambda c: check_reply(repo, {"files": [{"path": "p/z_test.go", "content": c}], "cases": [], "bugs": []}, ["p"], [])[0]
        check("fail-closed: escaped import path and stray forbidden literal rejected",
              lane('package p\nimport "os\\u002fexec"\n') and lane('package p\nvar x = "os/exec"\n')
              and not lane('package p\nimport "testing"\nvar t = "C"\n'))
        check("import without a space is parsed", imports('package p\nimport"os/exec"\nimport x`net`\n') == ["os/exec", "net"])
        check("comments can't hide an import", imports('package p\nimport (\n\t"fmt" // see (docs)\n\t"os/exec"\n)\n')
              == ["fmt", "os/exec"])
        check("lookalike host rejected", repo_identity("git@g\u0131thub.com:NobodyOne04/ai-gateway.git") is None)
        open(os.path.join(repo, ".gitignore"), "w").write("gen.go\n")
        open(os.path.join(repo, "p", "gen.go"), "w").write("package p\n")
        check("ignored .go file in the package -> rerun", run(["tests", "--repo", repo], req)[0] == 4)
        os.remove(os.path.join(repo, "p", "gen.go"))
        os.remove(os.path.join(repo, ".gitignore"))
        open(os.path.join(repo, "p", "Z_test.go"), "w").write("package p\n")
        check("untracked case-twin and whitespace paths rejected", lane("package p\n")
              and check_reply(repo, {"files": [{"path": "p/a b_test.go", "content": "package p\n"}], "cases": [], "bugs": []}, ["p"], [])[0])
        os.remove(os.path.join(repo, "p", "Z_test.go"))
        check("local path spelled like GitHub is not allowed", repo_identity("github.com/nobodyone04/ai-gateway") is None
              and repo_identity("../github.com/NobodyOne04/ai-gateway.git") is None)
        check("non-string case id rejected", run(["tests", "--repo", repo], json.dumps({"packages": ["p"], "cases": [{"id": True, "text": "x"}]}))[0] == 2)
        secret_case = json.dumps({"packages": ["p"], "cases": [{"id": "C1", "text": 'token = "abcdefgh12345"'}]})  # gitleaks:allow (fake)
        check("secret in a case text -> skipped", run(["tests", "--repo", repo], secret_case)[0] == 3 and not os.path.exists(log))
        bad = json.dumps({"packages": ["p"], "cases": [], "spec": 'api_key = "abcdefgh12345"'})  # gitleaks:allow (fake key: tests the secret scan)
        code, out = run(["tests", "--repo", repo], bad)
        check("secret in input -> skipped, nothing sent", code == 3 and "secret" in out and not os.path.exists(log))
        check("package outside the repo rejected", run(["tests", "--repo", repo], json.dumps({"packages": ["../x"]}))[0] == 2)

        os.remove(os.path.join(fake_home, AUTH_FILES[0]))
        check("logged out -> unavailable", run(["tests", "--repo", repo], req) == (3, "✗ Gemini tests: skipped (unavailable)\n"))
        sh("git", "remote", "set-url", "origin", "git@github.com:someone/else.git", cwd=repo)
        check("repo not allowed", run(["tests", "--repo", repo], req)[0] == 2)
        check("repo identity", repo_identity("https://GitHub.com/NobodyOne04/ai-gateway.git/") == "github.com/nobodyone04/ai-gateway"
              and repo_identity("ssh://git@github.com/NobodyOne04/ai-gateway") == "github.com/nobodyone04/ai-gateway")
    finally:
        os.environ.clear()
        os.environ.update(saved_env)
        shutil.rmtree(tmp, ignore_errors=True)
    print("self-test passed" if ok else "self-test FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    if sys.argv[1:] == ["--test"]:
        sys.exit(self_test())
    sys.exit(main(sys.argv[1:]))
