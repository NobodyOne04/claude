---
name: roundtable-setup
description: Set up roundtable, my TUI that seats Claude Code and Codex at one table: which models sit there (models.toml), who may ask whom, and a live check that model-to-model `ask` works. Use when I ask to add, remove, rename or reconfigure models at the roundtable, when a model there says it has no `ask` tool or can't reach another, or when an `@` mention doesn't reach the model I meant.
---

# roundtable setup

Decision: ADR 0010 in my `claude` repo. The rules are in roundtable's README, section
"Setting up the table" (`~/projects/roundtable/README.md`): read it first, every time, and
follow it over this skill if they differ. This skill is the order of work and your role.

## Your role
You change my config, Codex doesn't (its companion skill only checks and proposes). Never
edit roundtable's code here: a bug in roundtable goes through its own repo (`github-flow`,
ADR first).

## Steps
1. **Read** `models.toml`: macOS `~/Library/Application Support/roundtable/`, Linux
   `~/.config/roundtable/`. List the seats as I'd say them: id, name, model, role, who is
   `writer`, `default`, and the `[talk] allow` matrix.
2. **Tools**: `command -v roundtable`; for each seat's `cmd`, `--version` against the README's
   Requirements (Claude Code 2.1.333 or later for the note telling a model whom it may ask).
3. **Propose** the change as a short table (id, name, model, role) plus the `allow` matrix,
   and say what it costs:
   - a renamed id means a fresh session for that model; change `writer`, `default` and both
     sides of `allow` with it;
   - an empty `allow` list means no `ask` tool, silently;
   - each edge lets my prompts reach another provider, also along chains;
   - `@` routes by id, never by name.
   Wait for my go unless I already gave the exact layout.
4. **Apply**: copy the file to the session scratchpad first and tell me the backup's full
   path, then edit. Keep my comments. Roundtable applies the file live; a file it can't accept
   is refused in its chat and the old registry stays.
5. **Check**: parse errors show only in roundtable's chat, so ask me to look, or check the
   file against the README's rules yourself (ids lowercase `a-z0-9-`, not `all`/`user`/`router`/
   `you`; names unique; every `allow` id defined; `writer` an enabled CLI seat).
6. **Live check**: give me the exact messages from the README's step 5 (fresh session per CLI,
   then resumed), with my ids filled in, and what a pass looks like. Suggest running it with
   the `writer` line commented out. Don't claim `ask` works until I've seen the nested
   question, the reply and the asker's answer.

## When something is off
- A model says it has no `ask` tool: its `allow` list, `/talk show` (talk off?), `ask = false`,
  or a Claude Code below 2.1.333. None of these shows an error.
- `no one called @X: X is @y`: I used a name; the id is `y`.
- A Codex seat refused: no git checkout (`--outside-repo`), or a `.codex/config.toml` in the
  folder, its parents, or the mirror.
