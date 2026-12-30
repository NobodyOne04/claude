---
name: agy
description: Give work to agy (Antigravity CLI), my second coder - a coding task it does start to finish in its own worktree, or its view on a design. Use on every feature (github-flow), on every ADR draft (adr-manager), when I say "ask agy", "give it to agy" or "have agy build this", or when another skill tells you to bring in agy.
---

# agy: the second coder

Decisions: ADR 0016 (full access) and 0014 in my `claude` repo. I was annoyed that agy was never asked anything: use it.

## Roles
- **You (Claude)**: split the work, give agy its part, review what it wrote.
- **agy**: a full coder with the access you have: edits, shell, tests, commits, pushes its branch, opens PRs. Its own
  rules come from the `zero-g` plugin, where a hook blocks merges and pushes to `main`.
- **Codex**: reviews every PR, agy's code included. **Me**: ADRs and merging.

## When: every time, not when it seems useful
- **Every feature**: a part that stands on its own and is bigger than its description. Work on your own part meanwhile.
  No such part: keep it, don't split for the sake of it.
- **Every ADR draft**: `ask`, next to Codex's critique; tell me what you took and what you didn't.
- In repos where Gemini writes the tests (`gemini.py`), agy may write code but not its tests: same model.
- The PR body always has `## agy`: `wrote`, `reviewed`, `rejected (<why>)`, `failed (<why>)` or `not used (<why>)`, with
  what you had to fix.

## Give it a task
1. Its own worktree and branch, never the checkout you work in:
   `git -C <root> worktree add -b <type>/<slug> <root>-agy-<slug> <base>`
2. Check its guard is there: `agy plugin list` shows `zero-g` enabled with `1 hook`. Missing: `make install` in `zero-g` first.
3. Write the task to a file in your scratchpad, then from that worktree, in the background:
   `agy --new-project --mode accept-edits --print-timeout 30m --output-format json -p "$(cat <task file>)" </dev/null`
   Never `--mode auto` or `--sandbox`: their sandbox can't write `.git`, so agy can't commit.
4. More to do or something to fix: the same command with `--conversation <conversation_id>` instead of `--new-project`.

A good task: what to change and why, the interfaces it must fit, how it will be tested, and where to stop: commit on its
branch (its part joins yours), or push and open its own PR (the task is a whole PR).

## When it's done
1. Read the diff and check its claims like anyone's; run the tests yourself.
2. Problems go back to agy with the exact output. After two rounds, finish it yourself.
3. Quote agy's closing notes to me. Remove the worktree once its work is merged or in your branch.

"quota used up" can take days to reset: write `failed (quota)` under `## agy`, do the work yourself, never wait for it.

## Ask for its view
`python3 -I <this skill's dir>/agy.py ask --repo <root>`, question on stdin as a quoted heredoc ending in `AGY_TASK_END`.
Read-only, in the repos in its `ALLOWED_REPOS`. Exit 2: rejected, 3: skipped, 4: do what it says and run it again.
