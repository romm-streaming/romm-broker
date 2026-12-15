# webstation-broker: repository guide for contributors and agents

Session broker and collaboration interface for the RomM webstation container. It launches emulators over REST, restores and archives save data, and runs the collab room (chat, webcam fanout, input routing) that the Selkies stream is embedded into.

## The stack at a glance

| Path                 | Language                 | Notes                                               |
| -------------------- | ------------------------ | --------------------------------------------------- |
| `webstation_broker/` | Python 3.11+ (FastAPI)   | pip-installable, console script `webstation-broker` |
| `frontend/`          | Vanilla JS (Vite)        | room UI, served under the `SUBFOLDER` prefix        |
| `tests/`             | pytest                   | one test module per emulator/subsystem              |
| `docs/`              | Fumadocs (Next.js)       | documentation site, deployed to GitHub Pages        |
| `docker/`            | Dockerfile, bash, pytest | the container image: overlay in `root/`, smoke tests in `tests/`, build scripts in `scripts/` |

`README.md` has the full request flow and the save-archive layout.

## Repo-wide rules

- **Read `CONTRIBUTING.md` first.** It holds the house rules for this repo and it is strict. Most of it is enforced in CI.
- **Nothing leaves your hands without the user signing off.** No commit, push, pull request or comment. A direct request ("commit this", "open the PR") is the sign-off for that action and for nothing after it. One exception: when the user runs `broker-opening-a-pr` by name, that is the sign-off for the local commits the flow makes and for nothing else. The pull request description, with its "AI assistance" sentence, is part of what the user signs off.
- **Write the pull request description from `.github/PULL_REQUEST_TEMPLATE.md`.** Command-line tools do not apply the template, and the `pr description` check fails a description without its "AI assistance" section.
- **Keep your own by-products out of commits.** Specs, plans and scratch notes are not part of a change.
- **Disclose AI assistance in the PR.** Mandatory. What to write, and what to leave out: `CONTRIBUTING.md` # AI assistance.
- Branching, issue links, signed commits: `CONTRIBUTING.md` # Workflow.
- Routes and fields RomM sees: `CONTRIBUTING.md` # RomM compatibility.

## Quick command reference

The toolchain lives in `.venv/`; `ruff` and `pytest` are not on `PATH`. The first line below creates it. The other four are the `ci` gates: lint, the `create_app()` import check, the tests, and the room helper tests.

```bash
uv venv && uv pip install -e . pytest pytest-asyncio "ruff==0.16.1"
.venv/bin/ruff check webstation_broker tests
BROKER_DEV_MODE=true .venv/bin/python -c "from webstation_broker.app import create_app; create_app()"
.venv/bin/pytest -q
(cd frontend && npm test)
```

```bash
.venv/bin/pytest tests/test_flycast.py                # run a subset
.venv/bin/webstation-broker                           # run the app (console script)
(cd frontend && npm ci && npm run build)              # room UI build, not covered by CI
```

Do not start a full image build to check a change: without prebuilt emulator images it compiles four emulators and takes hours. `broker-changing-the-image` has the cached build.

## Skills

Load the skill that matches the task. In a tool without skill support, open the file.

| Skill | Use it when | Path |
| --- | --- | --- |
| `broker-house-rules` | writing or editing Python, tests, comments, docstrings or log lines | `.agents/skills/broker-house-rules/SKILL.md` |
| `broker-opening-a-pr` | about to commit, push or open a PR, or a CI check failed | `.agents/skills/broker-opening-a-pr/SKILL.md` |
| `broker-adding-an-emulator` | adding a launcher, or extending one with states, imports or a platform | `.agents/skills/broker-adding-an-emulator/SKILL.md` |
| `broker-romm-compatibility` | changing a route, field or behaviour RomM sees, or a `tests/compat` failure | `.agents/skills/broker-romm-compatibility/SKILL.md` |
| `broker-changing-the-image` | touching `docker/`, or a change that needs a binary, default or overlay file | `.agents/skills/broker-changing-the-image/SKILL.md` |
| `broker-reviewing-a-change` | reviewing a diff or PR, your own or someone else's | `.agents/skills/broker-reviewing-a-change/SKILL.md` |
| `broker-investigating-a-bug` | a launch, save, state, audio or display failure, or a report to reproduce | `.agents/skills/broker-investigating-a-bug/SKILL.md` |
| `broker-updating-the-docs` | behaviour a reader is told about changes, or editing under `docs/` | `.agents/skills/broker-updating-the-docs/SKILL.md` |
| `broker-room-frontend` | touching `frontend/` | `.agents/skills/broker-room-frontend/SKILL.md` |
