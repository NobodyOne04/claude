---
name: roundtable-setup
description: Set up roundtable, my TUI that seats Claude Code and Codex at one table: which models sit there (models.toml), who may ask whom, and a live check that model-to-model `ask` works. Use when I ask to add, remove, rename or reconfigure models at the roundtable, when a model there says it has no `ask` tool or can't reach another, or when an `@` mention doesn't reach the model I meant. Also use whenever you are a participant at the roundtable yourself (you have its `ask` tool or its note about the table), or when I ask you to run the team or manage the table: the team's jobs there.
---

# roundtable setup

Decision: ADR 0010 in my `claude` repo. When I ask to set up, change or debug the table, the
rules are in roundtable's README, section
"Setting up the table" (`~/projects/roundtable/README.md`): read it first, every time, and
follow it over this skill if they differ. If that section is missing, stop and tell me: the
checkout predates it (`git -C ~/projects/roundtable pull` on `main`). This skill is the order
of work and your role. Sitting at the table for other work needs only "Team at the table".

## Your role
You change my config, Codex doesn't (its companion skill only checks and proposes). Never
edit roundtable's code here: a bug in roundtable goes through its own repo (`github-flow`,
ADR first).

## Team at the table (for now)
When you sit at my roundtable, the seats have fixed jobs. Ids are the ones in my
`models.toml`; if a seat is missing or renamed, say so and ask me who takes its job. Only you
read this skill: asked Claude turns run without my plugins, and Codex seats never see it. So
every `ask` names the seat's job and what to send back (a patch, findings as file:line with a
failure case, or "no findings"). The team runs through Opus, so team tasks go to `@opus`: a
message to everyone reaches the other seats without their jobs, and roundtable doesn't tell
you whether a message was addressed to you alone. Remind me of this the first time you take a
team task in a thread.
- **Opus** (`opus`, the `writer`): runs the discussion, splits the work, decides with me, and
  is the only one that edits files, commits and opens PRs.
- **Sonnet, Sonnet 2** (`sonnet`, `sonnet2`): write the code. An asked turn is always
  read-only, so they hand back a patch or exact edits in their reply; Opus reads it, applies
  it unchanged or says why not, then runs the repo's checks. A patch that changes something
  the checks execute (build or test scripts, hooks, CI) is read line by line before any run;
  one that adds or replaces a dependency waits for Astra and for my go before any check runs.
- Opus edits only in a writable turn: my own message to it. Replies come back in a read-only
  continuation, so there Opus sums up the patch or the fixes and asks me to send it a new
  message to apply them.
- **Luna, Luna 2** (`luna`, `luna2`): review each change, the diff and the code around it:
  correctness, tests, the repo's conventions. One per ADR or PR when there are two.
- **Astra** (`astra`): reviews the whole (ADRs, design, the finished branch) and checks
  security on every change: secrets, redaction, read-only and writer rules, trust boundaries.
  Findings go in the repo's security report, if it keeps one.
- Order: ADR (Astra reviews) → I accept → Sonnets write → Opus applies, in a turn I start →
  Lunas review the applied diff (never a patch only in a reply) → Astra checks the
  branch → Opus fixes → Astra checks the fixed branch → Opus pushes and opens the PR once I
  say so (`github-flow`). A finding that is not fixed is named in the PR. Seat reviews come on
  top of the Codex checks my other skills require (ADR draft critique, PR review): those still
  run through the `codex` skill's launcher, never through a seat.
- No `ask` tool in this turn (talk off, or its bridge failed): say delegation is blocked and
  why, and ask me whether to do the work alone.
- Asks are answered later, never inside the asker's turn; don't wait or poll. A refused ask
  (`blocked: …`) drops only that ask: the others still run, and a required review that was
  refused blocks the next step until it is asked again, reassigned, or I waive it. If no ask was accepted, nothing
  wakes you: say what is blocked and finish your answer in this turn.
- When you send asks, end that answer with what I do if the chat later shows your dialogue
  stopped, since nothing wakes you then: `paused` → I run `/continue` (roundtable ADR 0041);
  `no conclusion` → it is over, I send `@opus` the missing part again (after `/turns` if it
  hit the limit).

## Steps
1. **Read** `models.toml`: macOS `~/Library/Application Support/roundtable/`, Linux
   `$XDG_CONFIG_HOME/roundtable/` when that is set to an absolute path in the environment
   roundtable starts from, else `~/.config/roundtable/`. List the seats as I'd say them: id,
   name, model, role, enabled, who is `writer`, `default`, and the `[talk] allow` matrix. No
   file yet (a fresh install): ask me to start roundtable once, which writes the defaults, then
   go on.
2. **Tools**: `command -v roundtable`, and that the binary has dialogues (ADR 0039, roundtable
   commit `f16aa02`). A file date can't prove what a binary was built from, so when in doubt
   offer to rebuild it, on my go, from a checkout that contains the commit
   (`git -C ~/projects/roundtable merge-base --is-ancestor f16aa02 HEAD`, then
   `cargo install --path ~/projects/roundtable --locked`). For each seat's `cmd`, `--version` against the README's
   Requirements (Claude Code 2.1.333 or later, or the model isn't told whom it may ask).
3. **Propose** the change as a short table (id, name, model, role, enabled, `ask`), the
   `allow` matrix, and `writer`, `default` and `[talk] enabled` as old → new (say so even when
   only they change). List the routes that become live: switching talk on, or dropping a
   seat's `ask = false`, turns on edges the matrix already had. Say what it costs:
   - a renamed id means a fresh session for that model; change `writer`, `default` and both
     sides of `allow` with it;
   - an empty `allow` list means no `ask` tool, silently;
   - each edge lets my prompts reach another provider, also along chains;
   - `@` routes by id, never by name.
   Always wait for my explicit go before writing, even when I gave the exact layout: a new
   edge or `writer` changes where my prompts go and who may edit.
4. **Apply**: copy the file to the session scratchpad first and tell me the backup's full
   path, then edit. Keep my comments. Roundtable applies the file live; a file it can't accept
   is refused in its chat and the old registry stays.
5. **Check**: first the file against the README's rules yourself (ids lowercase `a-z0-9-`, not
   `all`/`user`/`router`/`you`; display names unique and not another seat's id, both
   case-insensitively; `allow` a table of string lists, every id in it defined; `writer` an
   enabled CLI seat). Then what roundtable actually loaded, which only its chat shows: ask me for `/models`
   (no error about the file; every enabled seat ready, disabled ones `disabled` as intended)
   and `/talk show` (the edges I asked for). A seat that is enabled but not ready isn't told to
   anyone and can't be asked.
6. **Live check**: give me the exact messages from the README's step 5 (fresh session per CLI,
   then resumed), built from the approved edges: for each seat that may ask, a ready target
   from its own `allow` list, and what a pass looks like; name the seats that can't be tested
   and why. Suggest running it with
   the `writer` line commented out, and put it back afterwards (on my go, then `/models` shows
   the writer again; that confirms the role, not the writer's own `ask`, which runs a writable
   turn configured differently: report it as untested). Don't claim `ask` works until I've seen the nested question, the reply
   and the asker's answer.

## When something is off
- A model says it has no `ask` tool: its `allow` list is empty, talk is off (`/talk show`),
  or it has `ask = false`. None of these shows an error. A bridge that roundtable can't
  prepare says `ask tool: …` in the chat.
- A model has the tool but doesn't know whom to ask: a Claude Code below 2.1.333 gets no
  note about the table; a resumed Codex session may keep its first note (README step 5).
- `no one called @X: X is @y`: I used a name; the id is `y`.
- A Codex seat refused: no git checkout (`--outside-repo`), or a project `.codex/config.toml`
  in the folder, its parents, or the mirror (my own `~/.codex/config.toml` is exempt).
- An `ask = false` change: it applies from the seat's next turn after an accepted reload, no
  restart, and shows in neither `/models` nor `/talk show`.
