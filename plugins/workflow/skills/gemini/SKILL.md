---
name: gemini
description: Have Google Gemini write the Go tests for code Claude wrote, through the gemini.py launcher (agy CLI, no tools, text only). Use on every PR in an allowed repo that changes non-test .go files (github-flow), when I say "ask Gemini for tests" or "have Gemini write the tests", or when another skill tells you to bring in Gemini.
---

# Gemini: writes the tests

Decision: ADR 0011 in my `claude` repo.

## Roles
- **Me**: design decisions, ADR approvals, which repos may send code to Google.
- **You (Claude)**: write all non-test code; check, apply and run Gemini's tests; commit.
- **Gemini**: writes `*_test.go` files and lists bugs it suspects, **as text only**: no file
  access, no shell, no web. You verify every bug in the code before acting.
- **Codex**: reviews the whole PR, Gemini's tests included (`codex` skill).

## When: every time, not when it seems useful
- Every PR in an allowed repo whose diff changes non-test `.go` files. Allowed repos are
  `ALLOWED_REPOS` in `gemini.py` (now: ai-gateway). Adding one is my decision, never yours.
- Before each push: if non-test `.go` files changed since Gemini's last run (first run,
  Codex fixes, later edits), run it again on the changed packages; then the Codex review.
- `bug/` and `hotfix/`: Codex's root-cause analysis comes first (ADR 0007); then Gemini
  writes the regression test, which must fail on the buggy commit and pass on the fix.

## Commands
Every call goes through the launcher next to this file. It sets the deny rules, the
isolated `HOME` (login only: no hooks, MCP servers, plugins or settings), the pinned
model and the timeout itself. Never call `agy` directly for this.

| Need | Command |
|---|---|
| Ask for tests | `python3 -I <this skill's dir>/gemini.py tests --repo <repo root>`, request on stdin |
| Send failures back | `python3 -I <this skill's dir>/gemini.py resume <run>`, message on stdin |
| Write the checked files | the exact `next` command the card prints (`apply <run> --sha256 <hex>`) |

- Commit the code first: Gemini sees `HEAD`, and the launcher refuses uncommitted code
  (exit 4) or running on `main`.
- Request, as a quoted heredoc with this exact delimiter:
  ```
  python3 -I <dir>/gemini.py tests --repo . <<'GEMINI_REQUEST_END'
  {"packages": ["internal/x"], "cases": [{"id": "C1", "text": "..."}], "spec": "..."}
  GEMINI_REQUEST_END
  ```
  `packages`: directories relative to the repo root (`.` for the root package); Gemini gets
  their committed `.go` files (not subpackages) and `go.mod`, nothing else. `cases`: what
  must be covered, each with an ID. `spec`: the ADR excerpt or behaviour the tests check;
  it's the source of truth, not the code. Gemini adds its own edge cases as `E1`, `E2`, ...
- Output is a card: `run`, `base`, one `file` line per test file (`+` new, `~` changed),
  one `case` line per case, one `bug` line per suspected bug, the `next` command, then each
  file in full. Keep `run` for `resume`.

## After the card
1. Read every file. For a `~` file, review it as a diff. Before running anything, check
   each test for side effects: `init`, `TestMain`, network, `os/exec`, writes outside
   `t.TempDir()`. Anything there: send it back with `resume`, don't run it. The launcher
   already refuses the obvious ones (`os/exec`, `net`, `syscall`, `init`, `TestMain`, …),
   but that's a pattern check, not a sandbox: your read is the real check.
2. Run the `next` command, then `go vet ./...` and `go test ./...`.
3. A failing test is a code bug (fix the code) or a wrong test (say why and `resume`, or fix
   it yourself and record it). Never weaken an assertion silently.
4. `resume` messages: the failing output and what you want changed. The launcher hides
   repo and home paths and sends the new code if `HEAD` moved.
5. Commit the tests as their own commit. PR body:
   ```
   ## Gemini tests
   - added: <file> (<n> cases); not applicable: <case>: <why>
   - bugs found: <finding>: fixed (<sha>) | dismissed: <why>
   - tests changed by Claude: <test>: <why>
   ```
   No raw replies or logs in it. No `Co-Authored-By` trailer: this section is the record.

## Exits
- 0: proposed (or written, for `apply`).
- 2, `rejected (...)`: a path outside the lane, a missing case status, a bad request, a
  repo not allowed, a file changed since it was checked. Nothing written. Tell me, then
  write the tests yourself.
- 3, `skipped (unavailable | incomplete | secret in input: <file>)`: write the tests
  yourself and put `Gemini tests: skipped (<reason>)` in the PR body. For a secret, tell me
  which file.
- 4, `rerun (...)`: commit first, or switch to the run's branch; then run it again.
  Not a skip.

## Showing me the exchange
Show me the card's case and bug lines as they are, then what you did with each bug:
fixed (how) or dismissed (why). Gemini is a second author, not an authority.
