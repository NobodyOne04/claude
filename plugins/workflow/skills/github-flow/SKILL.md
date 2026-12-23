---
name: github-flow
description: Branches, pull requests, changelog, CLAUDE.md and review rules for my GitHub repos. Use whenever you start a change in a repo with a GitHub remote, before the first edit when resuming or continuing interrupted work on a branch (agy may have written on it), before creating a branch, committing, pushing, opening or updating a PR, answering PR review comments, cleaning up after I say a PR is merged, or cutting a release/version.
---

# GitHub flow

Applies to every repo with a GitHub remote. Commit messages still follow `commit-style`.

## Never touch `main` yourself
- Never commit to `main`, never push to `main`, never merge into it.
- Never merge a PR: no `gh pr merge` (not even `--auto`), no `merge_pull_request` MCP call,
  no merge button through a browser. **Only I merge.** A hook in this plugin blocks these;
  if it fires, don't look for a way around it.
- When the PR is ready, stop and give me the link.

## One branch per change
Start from an up-to-date `main` (`git switch main && git pull --ff-only`), then
`git switch -c <type>/<short-slug>`. Lowercase, hyphens, 2-5 words.

| Type | For |
|---|---|
| `feature/` | new functionality |
| `bug/` | fixing something broken |
| `hotfix/` | urgent fix for something broken right now |
| `minor/` | small tweak: wording, a value, a one-line change |
| `refactor/` | restructuring, no behaviour change |
| `docs/` | documentation only |
| `chore/` | deps, config, CI, tooling |

If the work comes from a GitHub issue, put its number first in the slug and close it from the
PR body: `bug/42-login-crash` + `Closes #42`.

One branch is one topic. Something unrelated comes up: new branch, new PR.

Back on a branch after a break, or resuming an interrupted session: agy or Codex may have written on
it meanwhile (ADRs 0012, 0015; what follows about agy holds for Codex too). First, who has the task: if agy has it (I handed it over and
haven't handed it back), only look, change nothing, and wait for me to hand it back, even
if agy has stopped. Then, before editing:
- `git fetch origin refs/heads/<branch>`, then compare `HEAD` with what it fetched
  (`git rev-list --left-right --count HEAD...FETCH_HEAD`; not `origin/<branch>`, which a
  single-branch clone leaves stale): only behind, fast-forward (keeping local changes)
  before editing; diverged, resolve it first;
  if the branch isn't on `origin`, check `gh pr list --head <branch> --state all`: a merged
  or closed PR means stop and ask me. No PR proves nothing (a writer can be cut off
  between push and PR): if a tracking ref, the reflog, a handoff or the session log shows
  it was ever pushed, stop and ask me; only with no sign of a push, carry on;
- after a known or suspected takeover, also check the other writer's checkout (worktree
  path from the handoff, or `git worktree list`) for local commits and any uncommitted
  work (staged, unstaged, untracked). Found some: continue from it, or ask me before
  editing without it. Can't find the checkout: ask me;
- read `git status` and the staged and unstaged diff of your own checkout;
- where ai-memory is installed: find the interrupted session (by its id in the handoff, or
  by branch and time; none after a normal break is fine) and read
  its newest raw observations in ai-memory, not only its notes (a cutoff can leave notes
  and handoffs older than the last work);
- use a handoff from agy only if its recorded branch and commit match.
Tell me what you found before the first edit. If it's unclear who has the branch, stop and
ask me. When
you hand a branch back, commit, push it (after the Codex review, like any push) and record
repo, branch, worktree and commit in the ai-memory handoff. Out of quota before the review:
don't push; the worktree path in the handoff lets the next writer find the work.

A `bug/` or `hotfix/` branch: before fixing, get Codex's own root-cause analysis (`codex`
skill) and note in the PR body where you and Codex agreed or differed.

A PR that changes non-test `.go` code in a repo allowed in `gemini.py`: Gemini writes the
tests (`gemini` skill) before the Codex review, and again if that code changes later; results
go under `## Gemini tests` in the PR body.

A feature in a repo agy may see (`agy.py`): give agy the part that stands on its own (`agy` skill), and say in the
PR body under `## agy` what it did or why it wasn't used. Never leave that section out.

A feature or major change: its ADR comes first and I approve it before any code
(`adr-manager`). Then one branch and one PR per ADR, carrying the ADR and its implementation.
Several dependent ADRs: lower number first, one PR each.

## Changelog: every PR adds a line
- The repo keeps `CHANGELOG.md` at its root ([Keep a Changelog](https://keepachangelog.com)
  format). Create it if missing:
  ```
  # Changelog

  ## Unreleased
  ```
- Every PR adds one line under `## Unreleased`, in the matching section
  (`### Added` for feature, `### Fixed` for bug/hotfix, `### Changed` for
  minor/refactor/docs/chore, `### Removed` when something goes away):
  `- github-flow skill: branch, PR and changelog rules`.
  Plain words, same voice as the commit subject, no 🤖.
- **Releasing a version** (only when I ask): rename `## Unreleased` to
  `## [x.y.z] - YYYY-MM-DD`, add a fresh empty `## Unreleased` above it, bump the version
  where the repo keeps one (`plugin.json`, `package.json`, `Cargo.toml`, ...). Semver: anything
  under Added → minor bump, otherwise patch; breaking changes → ask me. This goes through its
  own `chore/release-x.y.z` PR. After I merge it, tag `vx.y.z` on `main` only if I ask.
- **Repo of Claude plugins** (has `.claude-plugin/marketplace.json`): no release PRs. An
  installed plugin only updates when its version changes, so every PR bumps `version` in the
  `plugin.json` of each plugin it touches (same semver rule) and names it in the changelog
  line: `- workflow 0.4.0: plugin-audit skill`.

## CLAUDE.md: keep it true for the next session
- The repo keeps `CLAUDE.md` at its root: what Claude needs to work in it without
  rediscovering it. Create it if missing, from what you can read in the repo:
  ```
  # <repo>

  <one line: what this is>

  ## Commands
  <build, test, lint, run: the exact commands>

  ## Layout
  <the dirs and files that matter, one line each>

  ## Conventions
  <rules not obvious from the code: style, gotchas, things to never do>
  ```
- Every PR that changes a command, the layout, or a convention updates it in the same PR.
  A PR that changes none of these leaves it alone.
- Keep it short (under ~100 lines) and factual. No changelog, no history, nothing the code
  or README already says plainly; link to them instead.

## Commits on the branch: squash when needed
- Before opening the PR, look at `git log main..HEAD`. If there are fixups, WIP or
  "oops" commits, squash them into one (or a few that each make sense alone):
  `git reset --soft $(git merge-base main HEAD)` then commit again with a proper message.
  Interactive rebase isn't available.
- After the branch is pushed, rewriting it needs `git push --force-with-lease`, and only on
  your own branch, never on `main`.
- I merge with **Squash and merge**, so the PR title becomes the commit on `main`: write it
  like a commit subject (`commit-style`, ending in ` 🤖`).

## Opening the PR
- Every PR, every time, **before the first push**: run the Codex review (`codex` skill) on
  the branch, verify each finding, commit the fixes, review again until a review needs no
  more code changes, and keep the results for
  `## Codex review` ("nothing found", or "skipped (<reason>)" only if Codex is unavailable).
  CI then checks the reviewed code. Commits added later get reviewed again before you push,
  and each re-review's results are added to `## Codex review` (earlier entries stay).
  **Nobody reviews their own code** (ADR 0015). Codex wrote the branch: Claude reviews it, and everything this skill says
  about `## Codex review`, the template and re-reviews included, goes under `## Claude review` instead. Both wrote on it:
  both review the whole branch, both sections. The reviewer is out of quota: "skipped (<reason>)", and it reviews once
  it's back.
- Push with `git push -u origin <branch>`, then `gh pr create --base main`. Run every
  `git push` as a command of its own, not chained with `&&`: the merge guard refuses pushes it
  can't parse.
- Use the repo's PR template if it has one (`.github/pull_request_template.md` or
  `.github/PULL_REQUEST_TEMPLATE/`). Otherwise the body is:
  ```
  ## Why
  <what was wrong or missing>

  ## What changed
  - <bullet per change>

  ## Testing
  <how you checked it, or "not tested" and why>

  ## Changelog
  <the line you added>

  ## CLAUDE.md
  <what you updated, or "no change">

  ## agy
  <wrote / reviewed / rejected (why) / failed (why) / not used (why)>

  ## Codex review
  - fixed: <finding> (<sha>)
  - dismissed: <finding>: <why>
  ```
  With a repo template, append `## Codex review` to it if it has none: every PR carries it.
- Right after creating it, open it in my browser: `gh pr view <n> --web`.
- Check that CI passes (`gh pr checks <n>`) before telling me it's ready.

## Review comments: answer each, then summarize
When I (or anyone) leave comments on the PR and ask you to address them:
1. Read all of them: `gh pr view <n> --comments` plus inline ones,
   `gh api repos/{owner}/{repo}/pulls/<n>/comments`.
2. Fix on the same branch, new commits (squash before I merge only if I ask).
3. Reply to each inline comment with what you did, or why you didn't.
4. Post **one summary comment** on the PR: one line per comment, `fixed in <sha>`,
   `won't fix: <why>` or `question for you: <...>`. Update the PR body if the change grew,
   and always add each re-review's results to `## Codex review` (keep the earlier entries).
5. Give me the link again. Don't resolve threads opened by others; I resolve them.

## After I merge
When I say it's merged ("done", "merged"):
1. Check it really is: `gh pr view <n> --json state` says `MERGED`. If not, say so and stop.
2. `git switch main && git pull --ff-only`, then `git branch -D <branch>` (squash merges
   leave it looking unmerged, so `-d` refuses). GitHub deletes the remote branch itself.
3. In a repo of Claude plugins, remind me to run `/plugin marketplace update <marketplace>`
   and `/reload-plugins`. Never leave such a repo on a feature branch: a marketplace added
   from a local folder installs whatever is checked out.
4. If the PR implemented a new major ADR (subject tagged `[ADR-NNNN]`, no minor version, see
   `commit-style`), tag the merge commit on `main` with that number and push the tag on its own:
   `git tag -a ADR-0011 -m "ADR 0011: <title>"`, then `git push origin ADR-0011`.
   Minor `[ADR-NNNN.N]` changes get no tag.
