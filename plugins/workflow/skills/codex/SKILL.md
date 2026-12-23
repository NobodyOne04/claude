---
name: codex
description: Talk to OpenAI Codex, my reviewer and third coder, through its CLI. Use whenever you call Codex for a review, an audit, a second opinion or docs, when I say "ask Codex", "have Codex review/check/write", or when another skill tells you to bring in Codex.
---

# Codex: reviewer and third coder

Decisions: ADRs 0007-0009, 0011 and 0012 (which replaced 0006) in my `claude` repo.

## Roles
- **Me**: design decisions, ADR approvals, and every writer handoff.
- **The active writer**: you (Claude) by default; agy (Antigravity CLI) in your place only while I have
  handed it a task, and only once agy's own merge guard is installed and verified (ADR 0012).
  Tasks you give agy yourself go through the `agy` skill (ADR 0014); you stay the active writer.
  The active writer is the only agent that writes code (except Go tests Gemini proposes as
  text for the active writer to apply: `gemini` skill, ADR 0011; agy's tasks; and Codex when I start it), and it
  makes the workflow calls below. (I can still talk to Codex directly, and roundtable seats
  can ask it per ADR 0010.)
- **Codex, started by me** (ADR 0015): a full writer in any repo, also when you are out of quota. It commits and opens PRs
  itself and may contact you with `claude -p`: answer it like a colleague. Never edit a branch it is working on; coming
  back, read its handoff and PRs first, and review its code if its PR says `Claude review: skipped`.
- **Codex, called by you**: reviews, audits, writes docs, read-only. Its findings come back to
  the active writer, who verifies each one and makes the fixes.

## When: every time, not when it seems useful (ADR 0007)
| Trigger | What Codex does | Where the result goes |
|---|---|---|
| Every PR, before the first push (`github-flow`) | `codex review` of the branch | `## Codex review` in the PR body |
| Every ADR draft, before I see it (`adr-manager`) | critiques the draft | your message to me: points taken, points rejected with why |
| Every bug fix (`bug/`, `hotfix/`), before you fix | its own root-cause analysis | PR body: where you and Codex agreed or differed |
| Every security audit, once I've asked for one (`security-audit`) | independent read-only audit | the Security Report, confirmed findings marked `found by: Codex` |

Code Codex wrote itself is the exception: you review it, or Codex asks you to with `claude -p`; you out of quota, the PR says
`Claude review: skipped (<reason>)` (ADR 0015).

The only skip: Codex unavailable (not installed, not logged in, the call fails). Then write
`Codex: skipped (<reason>)` where the result would have gone. Never skip because a change
looks small.

## Commands
Every call goes through the launcher next to this file (ADR 0008). It sets the sandbox,
approval policy, MCP and connector flags itself, checks `codex login status`, and works from
any directory. Never call `codex` directly. No Codex call can write: docs come back as text
(ADR 0009).

| Need | Command |
|---|---|
| Ask something (new thread) | `python3 -I <this skill's dir>/codex.py ask --repo <repo root>` |
| Continue that thread | `python3 -I <this skill's dir>/codex.py resume <thread_id> --repo <repo root>` |
| Review the branch | from the repo root: `python3 -I <this skill's dir>/codex.py review` (`--base REF`, default `origin/main`) |
| Propose docs | `python3 -I <this skill's dir>/codex.py docs --repo <repo root>` |
| Apply them | `python3 -I <this skill's dir>/codex.py docs-apply --repo <repo root> --sha256 <hex> <manifest>` |

- The prompt goes on stdin, as a quoted heredoc with this exact delimiter, which never
  appears inside a prompt:
  ```
  python3 -I <dir>/codex.py ask --repo . <<'CODEX_PROMPT_END'
  <prompt>
  CODEX_PROMPT_END
  ```
- `--model <slug>` and `--effort low|medium|high|xhigh|max` on `ask` and `resume`: only when I
  name a model or effort; otherwise Codex uses its own config. Slugs are in
  `~/.codex/models_cache.json` (e.g. "astra 6.3" is `gpt-6.3-astra`).
- `--repo`: the repo the question is about, so Codex reads its files and `AGENTS.md`. Leave it
  out only for a question about no repo.
- Output is a card: `◆ <title>`, aligned fields, a rule, then Codex's final message. Keep
  the `thread` field for `resume`. For a review, copy `Codex review of <base>..<head>` from
  the title into `## Codex review`. Colour only appears in a real terminal.
- Exit 3 prints only `✗ Codex: skipped (<reason>)`: Codex was unavailable or the call failed.
  Write that line where the result would have gone and carry on. Codex never blocks work.
- Exit 4 prints `↻ Codex: rerun (<reason>)`: the review would not match the branch (uncommitted
  changes, or the branch changed meanwhile). Not a skip: do what it says and run the review
  again; never push on it.
- Prompts: say what to look at, that it's read-only, and the answer shape you want
  ("list findings as `file:line: problem`; say 'nothing found' if none").

## Docs
- `docs` sends the task to a read-only Codex, which replies with each file's full new text.
  The launcher checks every path and builds the diff itself; nothing is written yet. Codex
  may write only `README.md` files, `.md` files at the repo root, and `.md` under `docs/`;
  never `docs/adr/`, agent instruction files (`SKILL.md`, `CLAUDE.md`, `AGENTS.md`, …),
  anything under `skills/`, `commands/`, `agents/` or a dot directory, symlinks,
  executables or untracked files.
- Output: a card with `repo`, `manifest`, `sha256`, `files` (`~` changed, `+` new), the exact
  `next` command, then the full diff. Show me the full diff (the redaction rule below
  applies), wait for my explicit approval, and only then run the `next` command. It refuses a changed manifest or a file changed meanwhile, re-checks the paths,
  writes the exact text, and deletes the manifest.
- Exit 2, `✗ Codex docs: rejected, nothing written`, then one `•` line per reason: tell me, and fix
  the prompt, run `docs` again (a file changed meanwhile), or write those files yourself.
  Agent instruction files and plugin prompts are always yours to write.
- Review the applied text like your own, then commit and open the PR (`github-flow`,
  `commit-style`). Codex never commits or pushes.

## Showing me the exchange
- I want to see the conversation: quote each Codex reply to me **in full** (as a block
  quote), then what you make of it. Don't replace it with a summary. Only exception:
  redact secrets, tokens and personal data, and say you did. The same goes for everything
  of Codex's you write elsewhere (PR body, Security Report): location and a redacted
  description, never the value.
- For every finding say what you did: fixed (how), or dismissed (why).
- Codex is a second opinion, not an authority: verify a finding in the code before acting.
