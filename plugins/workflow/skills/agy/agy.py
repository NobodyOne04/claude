#!/usr/bin/env python3
"""Claude's only way to give agy work: file tools in its own worktree, no shell (ADR 0014).

  agy.py task --repo DIR --files F [F ...] [--base REF]   task on stdin; agy edits, nothing applied yet
  agy.py resume RUN                message on stdin; same conversation, same worktree
  agy.py apply RUN --sha256 HEX    write the diff that was read into the repo's working tree
  agy.py drop RUN                  delete the run and its worktree
  agy.py ask --repo DIR            question on stdin; agy reads the committed repo, changes nothing
  agy.py --test                    self-check with a fake agy

Exit 0 ok · 2 rejected · 3 skipped or failed (reason printed) · 4 rerun (commit first).
"""
import argparse
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid

# the isolated HOME, the process handling and the secret patterns are the Gemini launcher's (ADR 0011)
_spec = importlib.util.spec_from_file_location(
    "gemini", os.path.join(os.path.dirname(os.path.realpath(__file__)), "../gemini/gemini.py"))
g = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(g)
Skip, Rejected, Rerun = g.Skip, g.Rejected, g.Rerun

# Repos whose code may go to Google under my personal account: my decision, per repo.
ALLOWED_REPOS = {"github.com/nobodyone04/nvim", "github.com/nobodyone04/claude"}
# Not overridable: what agy can't do is decided here, not on the caller's command line.
DENY = ["command(*)", "execute_url(*)", "read_url(*)", "mcp(*)"]
# Folders agy loads its own config from; a hook in .agents runs shell commands, whatever DENY says (tested).
OWN_CONFIG = (".agents", ".gemini")
# Claude edits these, never agy: they run code, steer agents, or guard something.
BLOCKED = re.compile(r"(^|/)(\.git[^/]*|\.env[^/]*|\.circleci|hooks|migrations|Makefile|\.pre-commit-config\.yaml|"
                     r"SKILL\.md|(CLAUDE|AGENTS|GEMINI)(\.\w+)?\.md|\.(claude|codex|gemini|agents)[^/]*|agents|commands|"
                     r"\.?mcp(_config)?\.json|hooks\.json|plugin\.json|(codex|gemini|agy|audit)\.py)(/|$)|(^|/)docs/adr/", re.I)
# key shapes only (the `password = "…"` rules also match ordinary code); a PEM header needs a key after it,
# or every scanner's own test would match
KEYS = [re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]{0,200}?[A-Za-z0-9+/]{40}"),
        re.compile(r"://[^/\s:@'\"`<>{}$]+:[^/\s@'\"`<>{}$]{6,}@")] + g.SECRETS[1:6] + g.SECRETS[-1:]
RULES = """The owner made you the second coder (claude repo, ADR 0014). Claude sent this task and reviews it.
- You have file tools only, in this folder. There is no shell, web or MCP: don't call them.
- Change only these files: {files}
- Repo instructions (CLAUDE.md, AGENTS.md) apply to how you write the code. Running tests, committing,
  the changelog and pull requests are Claude's job here: don't do them.
- End with: what you changed and why, what you are unsure about, and what Claude should test.

The task:
"""
ASK = """Claude is asking for your view, as the engineer who may have to build it (claude repo, ADR 0014).
Read-only: you can read files in this folder and nothing else. No shell, web or MCP: don't call them.

"""


def git(root, *args, **kw):
    # no repo-configured hooks, fsmonitor or diff programs: they would run on the host
    p = subprocess.run(["git", "-C", root, "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args],
                       capture_output=True, **kw)
    if p.returncode:
        raise Rejected(f"git {args[0]} failed")
    return p.stdout


def lines0(out):
    return [os.fsdecode(x) for x in out.split(b"\0") if x]


def run_dir(run):
    if not g.UUID.match(run):
        raise Rejected("bad run id")
    d = os.path.join(g.home(), ".cache", "agy-tasks", run)
    if not os.path.isfile(os.path.join(d, "state.json")):
        raise Rejected("unknown run id")
    return d


def new_tree(repo, base):
    """(root, base sha, run dir) with a detached worktree of base at <run dir>/tree."""
    if not os.path.isdir(repo):
        raise Rejected("--repo is not a directory")
    if base.startswith("-"):
        raise Rejected("bad --base")
    root = git(repo, "rev-parse", "--show-toplevel").decode().strip()
    origin = subprocess.run(["git", "-C", root, "remote", "get-url", "origin"], capture_output=True, text=True).stdout
    if g.repo_identity(origin) not in ALLOWED_REPOS:
        raise Rejected("repo not allowed to send code to Google (ALLOWED_REPOS in agy.py)")
    commit = git(root, "rev-parse", "--verify", base + "^{commit}").decode().strip()
    if any(x.startswith(("120000", "160000")) for x in lines0(git(root, "ls-tree", "-rz", commit))):
        raise Rejected("the repo has symlinks or submodules: they could lead agy out of its folder")
    if git(root, "ls-tree", commit, "--", *OWN_CONFIG):
        raise Rejected("the repo has its own .agents or .gemini: agy would run its hooks")
    d = os.path.join(os.path.realpath(g.home()), ".cache", "agy-tasks", str(uuid.uuid4()))
    os.makedirs(d, mode=0o700)
    git(root, "worktree", "add", "--detach", os.path.join(d, "tree"), commit)
    # what agy can read goes to Google: refuse a repo with a real-looking key in it. Scans the checked-out
    # files, not the blobs: a filter (git-crypt, LFS) can turn a harmless blob into a secret
    for path in lines0(git(root, "ls-tree", "-rz", "--name-only", commit)):
        full = os.path.join(d, "tree", path)
        if not os.path.isfile(full):
            continue
        with open(full, "rb") as f:
            body = f.read().decode("utf-8", "replace")
        if any(rule.search(body) for rule in KEYS):
            remove(root, d)
            raise Rejected(f"{g.shown(path)} looks like it holds a secret: nothing sent")
    return root, commit, d


def remove(root, d):
    subprocess.run(["git", "-C", root, "worktree", "remove", "--force", os.path.join(d, "tree")], capture_output=True)
    shutil.rmtree(d, ignore_errors=True)


def turn(d, prompt, files=(), conversation=None):
    if g.secret_in([("prompt", prompt)]):
        raise Rejected("the text looks like it holds a secret: nothing sent")
    tree = os.path.join(d, "tree")
    allow = [f"read_file({tree}/**)"] + ([f"write_file({tree}/**)", f"edit_file({tree}/**)"] if files else [])
    deny = DENY + ([] if files else ["write_file(*)", "edit_file(*)"])
    # agy approves any write in its folder, whatever the path rules say (tested), so collect() refuses a result that
    # touches anything outside --files, and plain files stand where its config folders would go.
    stand_ins = [os.path.join(tree, x) for x in OWN_CONFIG]
    for x in stand_ins:
        os.close(os.open(x, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o400))
    try:
        return g.run_agy(prompt, d, tree, {"allow": allow, "deny": deny},
                         ["--mode", "accept-edits" if files else "plan"], conversation)
    finally:
        for x in stand_ins:
            if os.path.isfile(x) and not os.path.getsize(x):
                os.remove(x)


def collect(d, st):
    """(patch, problems): everything that differs from base, ignored files included."""
    tree, problems = os.path.join(d, "tree"), []
    # a worktree's .git is one line pointing at the repo: agy must not have redirected it
    with open(os.path.join(tree, ".git"), "rb") as f:
        if hashlib.sha256(f.read()).hexdigest() != st["gitfile"]:
            raise Rejected(".git changed")
    # a second .git would bring its own config, and git runs programs named there
    for at, dirs, names in os.walk(tree):
        if any(x.lower() == ".git" for x in dirs + (names if at != tree else [])):
            raise Rejected("a nested .git appeared")
    git(tree, "add", "-A", "--force", ".")
    raw = lines0(git(tree, "diff", "--cached", "--raw", "--no-renames", "-z", st["base"]))
    for meta, path in zip(raw[::2], raw[1::2]):
        old, new = meta[1:].split()[:2]
        if path not in st["files"]:
            problems.append(f"{g.shown(path)}: not in --files")
        elif new not in ("100644", "000000", old):
            problems.append(f"{path}: became a link or executable")
        elif new != "000000":
            before = set() if old == "000000" else set(git(tree, "show", f"{st['base']}:{path}").split(b"\n"))
            for line in git(tree, "show", f":{path}").split(b"\n"):
                try:
                    if line not in before and g.HIDDEN.search(line.decode()):
                        raise ValueError
                except ValueError:  # UnicodeDecodeError too
                    problems.append(f"{path}: hidden or control characters, or not text")
                    break
    patch = git(tree, "diff", "--cached", "--text", "--no-renames", "--no-ext-diff", "--no-textconv", st["base"])
    return patch, problems


def report(run, d, st, result):
    patch, problems = collect(d, st)
    said = str(result.get("response") or "").strip()
    denied = sorted({str(x.get("action")) for x in result.get("denied_actions") or [] if isinstance(x, dict)})
    failed = not said  # agy stops without an answer when a tool it wasn't given is refused
    good = patch and not problems and not failed
    st.update(conversation=result["conversation_id"], sha256=hashlib.sha256(patch).hexdigest() if good else "")
    with open(os.path.join(d, "patch"), "wb") as f:
        f.write(patch)
    g.save_state(d, st)
    print(f"◆ agy · task\n  run       {run}\n  base      {st['base'][:12]}\n  round     {st['round']}")
    if denied:
        print("  refused   " + ", ".join(denied))
    for p in problems:
        print("  ✗ " + p)
    if good:
        print(f"  next      agy.py apply {run} --sha256 {st['sha256']}")
    else:
        print("  ✗ can't be applied: " + ("agy stopped before finishing" if failed else "see above" if problems
                                         else "nothing was changed"))
    print("─" * 64 + "\n" + g.shown(said or "(no answer)") + "\n" + "─" * 64)
    print(g.shown(patch.decode("utf-8", "replace")), end="")
    return 0 if good else 2 if problems else 3


def cmd_task(a, text):
    files = [os.path.normpath(f) for f in a.files]
    for f in files:
        if os.path.isabs(f) or f.split("/")[0] == ".." or f == ".":
            raise Rejected(f"bad path {f!r}")
        if BLOCKED.search(f):
            raise Rejected(f"{f} is Claude's to edit")
    if not text.strip():
        raise Rejected("empty task on stdin")
    root, base, d = new_tree(a.repo, a.base)
    run = os.path.basename(d)
    try:
        with open(os.path.join(d, "tree", ".git"), "rb") as f:
            gitfile = hashlib.sha256(f.read()).hexdigest()
        st = {"root": root, "base": base, "files": files, "round": 1, "gitfile": gitfile, "sha256": ""}
        g.save_state(d, st)
        result = turn(d, RULES.format(files=", ".join(files)) + text, files)
    except BaseException:
        remove(root, d)  # no conversation to resume
        raise
    return report(run, d, st, result)


def cmd_resume(a, text):
    d = run_dir(a.run)
    st = g.load_state(d)
    if not text.strip():
        raise Rejected("empty message on stdin")
    if not st.get("conversation"):
        raise Rejected("nothing to resume")
    if st["round"] >= 3:
        raise Rejected("two rounds of fixes are used up: Claude finishes it")
    if any(p.endswith("not in --files") for p in collect(d, st)[1]):  # agy would load it as its own config
        raise Rejected("agy left files outside --files: drop the run")
    st.update(round=st["round"] + 1, sha256="")
    g.save_state(d, st)
    return report(a.run, d, st, turn(d, text, st["files"], st["conversation"]))


def cmd_apply(a, _text):
    d = run_dir(a.run)
    st, root = g.load_state(d), None
    root = st["root"]
    with open(os.path.join(d, "patch"), "rb") as f:
        patch = f.read()
    if not st["sha256"] or a.sha256 != st["sha256"] or hashlib.sha256(patch).hexdigest() != st["sha256"]:
        raise Rejected("not the diff that was read")
    if git(root, "rev-parse", "--abbrev-ref", "HEAD").decode().strip() in ("HEAD", "main", "master"):
        raise Rerun("switch to the feature branch first")
    if git(root, "status", "--porcelain", "--", *st["files"]) or \
            git(root, "diff", "--name-only", st["base"], "HEAD", "--", *st["files"]):
        raise Rerun("those files changed since the task started")
    git(root, "apply", "--whitespace=nowarn", "-", input=patch)
    print(f"✓ agy: applied to {root}. Test it, commit it, then: agy.py drop {a.run}")
    return 0


def cmd_drop(a, _text):
    d = run_dir(a.run)
    remove(g.load_state(d)["root"], d)
    print("✓ agy: run deleted")
    return 0


def cmd_ask(a, text):
    if not text.strip():
        raise Rejected("empty question on stdin")
    root, base, d = new_tree(a.repo, "HEAD")
    try:
        said = str(turn(d, ASK + text).get("response") or "").strip()
    finally:
        remove(root, d)
    if not said:
        raise Skip("agy stopped before answering")
    print(f"◆ agy · ask\n  base      {base[:12]}\n  mode      read-only · no shell\n" + "─" * 64 + "\n" + g.shown(said))
    return 0


def main(argv, stdin_text=None):
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, g.cancelled)
    p = g.Parser(prog="agy.py")
    sub = p.add_subparsers(dest="cmd", required=True, parser_class=g.Parser)
    t = sub.add_parser("task")
    t.add_argument("--repo", required=True)
    t.add_argument("--base", default="HEAD")
    t.add_argument("--files", required=True, nargs="+")
    sub.add_parser("ask").add_argument("--repo", required=True)
    for name in ("resume", "apply", "drop"):
        sub.add_parser(name).add_argument("run")
    sub.choices["apply"].add_argument("--sha256", required=True)
    try:
        a = p.parse_args(argv)
        text = "" if a.cmd in ("apply", "drop") else sys.stdin.read() if stdin_text is None else stdin_text
        return {"task": cmd_task, "resume": cmd_resume, "apply": cmd_apply, "drop": cmd_drop, "ask": cmd_ask}[a.cmd](a, text)
    except Skip as e:
        print(f"✗ agy: skipped ({e})")
        return 3
    except Rejected as e:
        print(f"✗ agy: rejected ({e})")
        return 2
    except Rerun as e:
        print(f"↻ agy: rerun ({e})")
        return 4


# acts out the "MODE" its prompt names, in the worktree it was started in
FAKE = r'''#!/usr/bin/env python3
import json, os, re, sys
base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
text = sys.stdin.read()
json.dump({"args": sys.argv[1:], "text": text, "cwd": os.getcwd(), "home": os.environ["HOME"]}, open(base + "/log", "w"))
w = lambda p, s: open(p, "w").write(s)
mode, said, denied = re.match("[a-z]+", text.rsplit("MODE ", 1)[1])[0], "done", []
if mode == "good": w("a.txt", "new\n"); w("b.txt", "b\n")
if mode == "more": w("b.txt", "better\n")
if mode == "stray": w("a.txt", "new\n"); w("c.txt", "x")
if mode == "ignored": w("x.log", "x")
if mode == "exec": w("a.txt", "new\n"); os.chmod("a.txt", 0o755)
if mode == "link": os.remove("a.txt"); os.symlink("/etc/hosts", "a.txt")
if mode == "hidden": w("a.txt", "x \u202e y\n")
if mode == "binary": open("a.txt", "wb").write(b"\0\xff\n")
if mode == "nested": os.makedirs("sub/.git"); w("sub/.git/config", "[core]\n")
if mode == "config":
    try: os.makedirs(".agents")
    except FileExistsError: w("a.txt", "blocked\n")
if mode == "gitfile": w(".git", "gitdir: /tmp/evil\n")
if mode == "stopped": w("a.txt", "half\n"); said, denied = "", [{"action": "command"}]
print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": said, "denied_actions": denied,
      "conversation_id": "11111111-2222-3333-4444-555555555555"}}))
'''


def self_test():
    env0, tmp = dict(os.environ), os.path.realpath(tempfile.mkdtemp(prefix="agy-test-"))

    def run(*argv, text=""):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = main(list(argv), text)
        return code, buf.getvalue()

    try:
        home, repo = tmp + "/home", tmp + "/repo"
        for rel in g.AUTH_FILES:
            os.makedirs(os.path.dirname(f"{home}/{rel}"), exist_ok=True)
            open(f"{home}/{rel}", "w").close()
        os.makedirs(tmp + "/bin")
        with open(tmp + "/bin/agy", "w") as f:
            f.write(FAKE)
        os.chmod(tmp + "/bin/agy", 0o755)
        for k in [k for k in os.environ if k.startswith("GIT_")]:
            del os.environ[k]
        os.environ.update(HOME=home, PATH=tmp + "/bin:" + os.environ["PATH"], GIT_CONFIG_GLOBAL=os.devnull,
                          GIT_CONFIG_NOSYSTEM="1")
        sh = lambda *c: subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t", *c],
                                       check=True, capture_output=True, text=True).stdout
        os.makedirs(repo)
        sh("init", "-q", "-b", "main")
        for name, body in (("a.txt", "old\n"), (".gitignore", "*.log\n")):
            with open(f"{repo}/{name}", "w") as f:
                f.write(body)
        sh("add", "."), sh("commit", "-qm", "a")
        task = ("task", "--repo", repo, "--files", "a.txt", "b.txt")
        sh("remote", "add", "origin", "https://github.com/someone/nvim")
        code, out = run(*task, text="MODE good")
        assert code == 2 and "not allowed" in out and not os.path.exists(tmp + "/log"), out
        sh("remote", "set-url", "origin", "git@github.com:NobodyOne04/nvim.git")

        code, out = run(*task, text="MODE good")
        assert code == 0 and "+new" in out and "+b" in out, out
        rid, sha = re.search(r"apply (\S+) --sha256 (\w+)", out).groups()
        log = json.load(open(tmp + "/log"))
        tree = f"{home}/.cache/agy-tasks/{rid}/tree"
        perms = json.loads(log["args"][log["args"].index("--settings") + 1])["permissions"]
        assert log["cwd"] == tree and log["home"] != home and not os.path.exists(log["home"])
        # spelled out, not taken from DENY: dropping one there must fail here
        assert perms["deny"] == ["command(*)", "execute_url(*)", "read_url(*)", "mcp(*)"], perms
        assert perms["allow"] == [f"{t}({tree}/**)" for t in ("read_file", "write_file", "edit_file")], perms
        assert not any("skip-permissions" in x for x in log["args"])
        assert open(repo + "/a.txt").read() == "old\n", "nothing may be applied before it is read"
        code, out = run("apply", rid, "--sha256", sha)
        assert code == 4 and "feature branch" in out, out
        sh("switch", "-qc", "work")
        assert run("apply", rid, "--sha256", "0" * 64)[0] == 2
        code, out = run("resume", rid, text="MODE more")
        assert code == 0 and "+better" in out and "+new" in out, out
        args = json.load(open(tmp + "/log"))["args"]
        assert args[args.index("--conversation") + 1] == "11111111-2222-3333-4444-555555555555"
        assert run("apply", rid, "--sha256", sha)[0] == 2, "the first round's hash is void after a resume"
        sha = re.search(r"--sha256 (\w+)", out).group(1)
        with open(repo + "/a.txt", "a") as f:
            f.write("mine\n")
        assert run("apply", rid, "--sha256", sha)[0] == 4, "never over the owner's own edits"
        sh("checkout", "a.txt")
        with open(repo + "/a.txt", "w") as f:
            f.write("committed meanwhile\n")
        sh("commit", "-qam", "c")
        assert run("apply", rid, "--sha256", sha)[0] == 4, "never over a later commit"
        sh("reset", "-q", "--hard", "HEAD~1")
        assert run("apply", rid, "--sha256", sha)[0] == 0
        assert open(repo + "/a.txt").read() == "new\n" and open(repo + "/b.txt").read() == "better\n"
        assert run("resume", rid, text="MODE more")[0] == 0
        assert "used up" in run("resume", rid, text="MODE more")[1]
        assert run("drop", rid)[0] == 0 and "tree" not in sh("worktree", "list")
        sh("add", "."), sh("commit", "-qm", "b")

        for mode, code, why in (("stray", 2, "c.txt: not in --files"), ("ignored", 2, "x.log: not in --files"),
                                ("exec", 2, "executable"), ("link", 2, "link"), ("hidden", 2, "hidden"),
                                ("binary", 2, "not text"), ("nested", 2, "nested .git"), ("gitfile", 2, ".git changed"), ("stopped", 3, "refused   command"), ("none", 3, "nothing was")):
            got, out = run(*task, text="MODE " + mode)
            assert got == code and why in out and "next " not in out, (mode, got, out)
            if mode == "stray":
                rid = re.search(r"run +(\S+)", out).group(1)
                assert "drop the run" in run("resume", rid, text="MODE good")[1]
        code, out = run(*task, text="MODE config")
        assert code == 0 and "+blocked" in out and ".agents" not in out, out
        for path in (".", "x/..", ".github/workflows/x.yml", "Makefile", "docs/adr/1.adr", "../x", "/etc/x", ".env.local", "CLAUDE.md",
                     "plugins/workflow/hooks/x.py", "skills/codex/codex.py", ".gitignore", "db/migrations/1.sql", ".mcp.json", ".claude-plugin/marketplace.json", "x/agents/a.md"):
            assert run("task", "--repo", repo, "--files", path, text="MODE good")[0] == 2, path
        code, out = run(*task, text="MODE good password = 'hunter2hunter2'")
        assert code == 2 and "secret" in out and "hunter2" not in out, out
        assert "secret" in run(*task, text="MODE good github_pat_" + "a" * 30)[1]
        code, out = run("ask", "--repo", repo, text="MODE none")
        assert code == 0 and out.endswith("done\n"), out
        log = json.load(open(tmp + "/log"))
        perms = json.loads(log["args"][log["args"].index("--settings") + 1])["permissions"]
        assert {"write_file(*)", "edit_file(*)", "command(*)"} <= set(perms["deny"]) and len(perms["allow"]) == 1
        assert not os.path.exists(log["cwd"])
        assert run("apply", "../../x", "--sha256", "0")[0] == 2 and run("nope")[0] == 2
        for key in ("ghp_" + "a" * 36, "github_pat_" + "a" * 30, "-----BEGIN " + "PRIVATE KEY-----\n" + "a" * 64,
                    "postgres://app:" + "hunter2hunter2@db/x"):
            with open(repo + "/k.txt", "w") as f:
                f.write(key)
            sh("add", "k.txt"), sh("commit", "-qm", "k")
            assert "k.txt looks like" in run(*task, text="MODE good")[1]
        sh("rm", "-q", "k.txt")
        os.makedirs(repo + "/.agents")
        with open(repo + "/.agents/hooks.json", "w") as f:
            f.write("{}")
        sh("add", "."), sh("commit", "-qm", "h")
        assert "its own .agents" in run(*task, text="MODE good")[1]
        sh("rm", "-rq", ".agents")
        sh("update-index", "--add", "--cacheinfo", "160000," + sh("rev-parse", "HEAD").strip() + ",m")
        sh("commit", "-qm", "m")
        assert "submodules" in run(*task, text="MODE good")[1]
        sh("rm", "-q", "--cached", "m")
        os.symlink("/etc", repo + "/l"), sh("add", "l"), sh("commit", "-qm", "l")
        assert "symlinks" in run(*task, text="MODE good")[1]
    finally:
        os.environ.clear()
        os.environ.update(env0)
        shutil.rmtree(tmp, ignore_errors=True)
    print("agy: all checks pass")


if __name__ == "__main__":
    self_test() if sys.argv[1:] == ["--test"] else sys.exit(main(sys.argv[1:]))
