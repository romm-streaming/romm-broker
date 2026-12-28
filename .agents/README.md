# Skills for coding agents

This folder holds skills for coding agents working on the broker. The guide an
agent loads first is `AGENTS.md` at the repository root. The rules themselves
are in `CONTRIBUTING.md` and on the docs site; nothing here replaces them.

## How each tool finds things

| Tool | Guide | Skills |
|---|---|---|
| Claude Code | `CLAUDE.md` import of `AGENTS.md` | `.claude/skills/*` symlinks |
| Codex | root `AGENTS.md` | `.agents/skills/` |
| Cursor | root `AGENTS.md` | `.agents/skills/` |
| Copilot | root `AGENTS.md` | `.agents/skills/` |
| opencode | root `AGENTS.md` | `.agents/skills/` |
| Gemini CLI | not by default. Set `context.fileName` to `AGENTS.md` in your own Gemini settings | `.agents/skills/` |
| Anything else | root `AGENTS.md` | the skill table in the guide, read as plain files |

## What a skill may say

A skill may say where a rule or procedure is, in what order to apply things,
what done looks like, and when to stop. It may not state a requirement. The
test when unsure: could this sentence be quoted in a review to block a human's
PR? If yes, it is a requirement. A rule found missing goes into
`CONTRIBUTING.md` or a docs page first, and the skill then names the heading.

## Adding or changing a skill

A skill is one directory under `.agents/skills/` holding a `SKILL.md`:

- Frontmatter of four lines: `---`, `name: `, `description: `, `---`.
- Four `##` headings in this order: Read first, Steps, Done when, Stop and ask.
- At most 120 lines.
- Each "Read first" item is one of four pointer kinds:
  - a whole file: `` - `README.md` ``
  - a heading: `` - `CONTRIBUTING.md` # Security invariants ``
  - a TOML table: `` - `pyproject.toml` table tool.ruff.lint ``
  - a workflow job: `` - `.github/workflows/ci.yml` job image-lint ``

  Any of them may end in ` -- ` and a note saying what to take from it.
- Another skill is named by its backticked name, never by a path.

Then link it for Claude Code, add a row to the skill table in `AGENTS.md`, and
run the drift test:

```bash
ln -s ../../.agents/skills/<name> .claude/skills/<name>
.venv/bin/pytest tests/test_agent_docs.py -q
```

## On Windows

A clone without symlink support gets the links under `.claude/skills/` as
one-line text files. Claude Code then finds no skills; every other tool is
unaffected. Turn on Developer Mode, run `git config core.symlinks true`, and
check the repository out again to fix it.
