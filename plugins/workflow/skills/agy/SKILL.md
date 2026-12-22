---
name: agy
description: Give work to agy (Antigravity CLI), my second coder, through its launcher - a coding task in its own worktree, or its view on a design. Use on every feature in a repo agy may see (github-flow), on every ADR draft there (adr-manager), when I say "ask agy", "give it to agy" or "have agy build this", or when another skill tells you to bring in agy.
---

# agy: the second coder

Decision: ADR 0014 in my `claude` repo. I was annoyed that agy was never asked anything: use it.

## Roles
- **You (Claude)**: split the work, read every line agy wrote before it runs, test, commit, open the PR.
- **agy**: writes the parts you give it, with file tools in its own worktree. No shell, web, MCP or git.
- **Codex**: reviews the whole PR, agy's code included. **Me**: ADRs, merging, which repos agy sees.

## When: every time, not when it seems useful
- **Every feature**: a part that stands on its own and is bigger than its description. Work on your own part meanwhile.
  No such part: keep it, don't split for the sake of it.
- **Every ADR draft**: `ask`, next to Codex's critique; tell me what you took and what you didn't.
- **Not for agy**: code that handles login, keys, secrets or permissions, migrations, guards and launchers, and
  `ai-gateway` (Gemini, the same model family, writes its tests).
- Repos: `ALLOWED_REPOS` in `agy.py` (now: nvim, claude). Adding one is my decision, never yours: its code goes to Google.
- The PR body always has `## agy`: `wrote`, `reviewed`, `rejected (<why>)`, `failed (<why>)` or `not used (<why>)`, with the
  rounds it took and what you had to fix.

## Commands
Never call `agy` directly for this. `L` is `python3 -I <this skill's dir>/agy.py`; text goes on stdin, as a quoted
heredoc ending in `AGY_TASK_END`.

| Need | Command |
|---|---|
| Give a task | `L task --repo <root> --files <path> ... [--base REF]` (default `HEAD`; commit first, agy sees only commits) |
| Send problems back | `L resume <run>`, at most twice |
| Take the diff you read | the `next` line the card prints (`apply <run> --sha256 <hex>`), on your feature branch |
| Clean up once it's committed | `L drop <run>` |
| Ask for its view | `L ask --repo <root>` |

- A good task: what to change and why (paste the ADR excerpt if it isn't committed), the interfaces it must fit, how you will
  test it. Name every file it may touch, new ones too; anything else is refused. agy can't run or search with a shell.
- `Makefile`, CI, hooks, `.git*`, `.env*`, `docs/adr/` and agent instruction files are yours; the launcher refuses them.
- "quota used up": it can take days to reset. Write `failed (quota)` under `## agy`, do the work yourself; never wait for it.
- Exit 2: rejected, the `✗` lines say why. 3: skipped, or agy stopped early (what it left is shown, not applicable). 4: do what it
  says and run it again. Rejected or stopped runs can be resumed or dropped.

## After the card
1. Read the whole diff before anything runs it: Neovim, tests and make all execute it.
2. `apply`, test, commit it on its own, with "Written by agy" in the body. Your own fixes are a separate commit.
3. A failure: `resume` with the exact output. After two rounds, finish it yourself.
4. Quote agy's closing notes to me; check its claims like anyone's.
