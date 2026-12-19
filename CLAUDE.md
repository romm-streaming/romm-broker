# webstation-broker - Repository Guide for Contributors & Agents

Session broker and collaboration interface for the RomM webstation container. It launches emulators over REST, restores/archives save data, and runs the collab room (chat, webcam fanout, input routing) that the Selkies stream is embedded into.

---

## The stack at a glance

| Path                | Language              | Notes                                                    |
| -------------------- | --------------------- | --------------------------------------------------------- |
| `webstation_broker/` | Python 3.11+ (FastAPI) | pip-installable, console script `webstation-broker`       |
| `frontend/`          | Vanilla JS (Vite)      | room UI, served under the `SUBFOLDER` prefix              |
| `tests/`             | pytest                 | one test module per emulator/subsystem                    |
| `docs/`              | Fumadocs (Next.js)     | documentation site, deployed to GitHub Pages              |
| `docker/`            | Dockerfile, bash, pytest | the container image: overlay in `root/`, smoke tests in `tests/`, build scripts in `scripts/` |

See [README.md](README.md) for the full request flow and save-archive layout.

---

## Conventions: read before touching code

[CONTRIBUTING.md](CONTRIBUTING.md) holds the house rules for this repo: test coverage, comment and docstring style, type hints, logging, secrets and configuration, the security invariants, and PR/commit conventions. Read it before writing, editing, or reviewing any code, comments, tests, log statements, or PR/commit descriptions here. These rules are strict, not suggestions: follow them exactly, every time, even when not reminded.

Most of them are enforced: `ruff`'s `D` and `ANN` rules make the docstring and type-hint rules a CI failure rather than a review note.

---

## Repo-wide rules

**Branch off `master`; open PRs against `master`.** Don't push to `master` directly.
**Lint:** `.venv/bin/ruff check webstation_broker tests` (CI runs exactly this, pinned to `ruff==0.16.1`, on every push/PR to `master`; see `.github/workflows/ci.yml`). The `D` and `ANN` rules feed the generated developer reference, so a malformed docstring is a docs regression as well as a lint failure.
**Tests travel with code.** New logic gets a test in `tests/`; new endpoints get endpoint tests.
**Say when you commit, push, or open a PR.** An agent may do all three without asking first, but must tell the user in the same reply: what was committed, which branch it was pushed to, and the PR link. Merging stays with the user.
**Link PRs to existing issues.** If an issue already exists for what the PR resolves, link it: `Fixes #XXXX` for bug fixes, `Closes #XXXX` for feature implementations. Don't open an issue just to have one to link.

Full detail on comments, docstrings, logging, secrets, and the security invariants lives in [CONTRIBUTING.md](CONTRIBUTING.md); read it, don't duplicate it here.

---

## Quick command reference

The toolchain lives in `.venv/`; `ruff` and `pytest` are not on `PATH`. Call
them by path, or activate the venv first.

```bash
uv venv && uv pip install -e . pytest pytest-asyncio "ruff==0.16.1"   # first time only

.venv/bin/ruff check webstation_broker tests          # lint
.venv/bin/pytest -q                                   # run tests (~5400)
.venv/bin/pytest tests/test_flycast.py                # run a subset
.venv/bin/webstation-broker                           # run the app (console script)

# CI's third gate: catches an import or syntax error that would otherwise
# only surface when s6 restarts the service in the container.
BROKER_DEV_MODE=true .venv/bin/python -c "from webstation_broker.app import create_app; create_app()"

cd frontend && npm test                               # room helper tests (node --test, no install)
cd frontend && npm ci && npm run build                # room UI build, not covered by CI

# The image. The build context is the repository root, and without the
# *_IMAGE build args it compiles Dolphin, Eden, Cemu and DuckStation, which takes hours.
docker build -f docker/Dockerfile --build-arg VERSION=local -t romm-webstation:local .
docker/scripts/run-local.sh romm-webstation:local     # smoke tests against any image
```

The four `ci` gates are lint, the `create_app()` import check, `pytest -q`, and
`npm test` in `frontend/`. The `frontend/` build is not one of them, so run it
yourself when you touch `frontend/src`. A pull request also runs `image-lint`,
and one that touches `docker/`, `webstation_broker/`, `frontend/`,
`pyproject.toml`, `.dockerignore`, `image.yml` or `ci.yml` builds the image and
runs the smoke suite against it, publishing nothing. See `docs/content/docs/developer/image-pipeline.mdx`.

**The HTTP API is additive, and RomM versions are gated through
`compat.FEATURES`.** See the "RomM compatibility" section of CONTRIBUTING.md.
@AGENTS.md
