# Architecture Decision Records

Format and lifecycle: `docs/adr/NNNN-short-title.adr`, statuses Proposed, Accepted, Rejected, Deprecated, Superseded.

| ADR | Title | Status |
|---|---|---|
| [0001](0001-repo-is-a-plugin-marketplace.adr) | The setup repo is a Claude Code plugin marketplace | Accepted |
| [0002](0002-pin-third-party-plugins-by-sha.adr) | Pin third-party plugins by commit, audit before bumping | Accepted |
| [0003](0003-only-the-owner-merges-to-main.adr) | Only the owner merges to main, enforced by a hook | Accepted |
| [0004](0004-stdlib-python-scripts-with-self-tests.adr) | Plugin scripts are stdlib Python with a built-in self-test | Accepted |
| [0005](0005-adr-before-code-one-adr-per-pr.adr) | ADR before code, granular ADRs, one ADR per PR | Accepted |
| [0006](0006-codex-read-only-second-agent.adr) | Codex is a read-only second agent, called through its CLI | Superseded by 0012 (in part by 0011 earlier) |
| [0007](0007-where-codex-runs-in-the-flow.adr) | Where Codex runs in the flow | Accepted |
| [0008](0008-codex-calls-go-through-one-launcher.adr) | Codex calls go through one tested launcher | Accepted (`review` command amended by 0013) |
| [0009](0009-codex-proposes-docs-as-file-text.adr) | Codex proposes docs as file text from a read-only session | Accepted |
| [0010](0010-roundtable-setup-skill.adr) | A roundtable-setup skill for Claude (Codex gets a companion) | Accepted |
| [0011](0011-gemini-writes-tests.adr) | Gemini writes the tests, as text Claude applies | Accepted |
| [0012](0012-agy-is-the-backup-writer.adr) | agy is the backup writer when Claude is out | Accepted (in part superseded by 0014, 0015 and 0016) |
| [0013](0013-command-log.adr) | Every shell command an agent runs is logged by a hook | Accepted |
| [0014](0014-agy-is-the-second-coder.adr) | agy is the second coder: Claude gives it tasks | Accepted (in part superseded by 0015 and 0016) |
| [0015](0015-codex-is-the-third-coder.adr) | Codex is the third coder and takes over when Claude is out | Accepted |
| [0016](0016-agy-has-the-same-access-as-claude.adr) | agy has the same access as Claude | Proposed |
