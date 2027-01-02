# Contributing

Thanks for looking at romm-broker. A few ground rules before you open a PR.

## Workflow

- Branch off `master`; open PRs against `master`. Don't push to `master` directly.
- If an issue already exists for what your PR resolves, link it in the PR
  description: `Fixes #XXXX` for a bug fix, `Closes #XXXX` for a feature. A PR
  with no existing issue doesn't need one opened first.
- Keep commit messages short, concise, and accurate: what changed and why, no
  filler.
- Commit subjects and PR titles are conventional: `type: summary` or
  `type(scope): summary`. The `commit-subjects` check fails a pull request
  with any other subject and lists the types it accepts. The type also decides
  what the next release does; see
  [Releases](https://romm-streaming.github.io/romm-broker/docs/releases).
- Every commit must be signed, so GitHub marks it Verified. `commit.gpgsign` is
  the default for `git commit` and `git merge`, but plumbing such as
  `git commit-tree` ignores it: pass `-S`. Check with `git log --format='%h %G?'`
  (an `N` means unsigned).

## Before you open a PR

```bash
uv venv && uv pip install -e . pytest pytest-asyncio "ruff==0.16.1"
.venv/bin/ruff check webstation_broker tests
BROKER_DEV_MODE=true .venv/bin/python -c "from webstation_broker.app import create_app; create_app()"
.venv/bin/pytest -q
(cd frontend && npm test)
```

CI runs four gates on every push and PR to `master`: lint, a `create_app()`
import check under `BROKER_DEV_MODE=true` (catching an import or syntax error
before it would otherwise only surface when s6 restarts the service in the
container), the test suite, and `npm test` in `frontend/`. That last one only
covers the helpers split out of `room.js` with a `*.test.js` beside them.
There is no frontend lint or build step in CI, so if you touch `frontend/`,
read your diff carefully and build it before opening the PR.

A PR also runs `image-lint` (shellcheck, actionlint and ruff over the image's
scripts, the workflows and the smoke suite). When it touches `docker/`,
`webstation_broker/`, `frontend/`, `pyproject.toml`, `.dockerignore`,
`image.yml` or `ci.yml`, it also
builds the container image and runs the smoke suite against it, publishing
nothing. A PR from a fork gets the lint only; a maintainer runs the image
tests for it as described in
[Image pipeline](https://romm-streaming.github.io/romm-broker/docs/developer/image-pipeline#fork-pull-requests).

## AI assistance

Using AI tools to contribute is fine. Saying so is required.

- **Disclose it in the pull request.** If an AI tool helped with a PR, say
  so in the PR description under "AI assistance": which tool, and how much
  of the work it did (for example the investigation only, the tests, all of
  the code, this description). If replies on the PR are written by an AI as
  well, say that too. Trivial tab-completion is the one exception. If no AI
  was used, write "None".
- **Write it as a plain sentence.** For example: "AI assistance: Claude Code
  wrote the code and the tests. I reviewed the diff and ran the gates." Or:
  "AI assistance: I asked ChatGPT how the save flow works and wrote the
  change myself."
- **Leave out tool-generated attribution.** A "Generated with ..." footer, a
  badge, a byline or a `Co-Authored-By` trailer naming a tool is not a
  disclosure and is not wanted, in the PR description or in a commit
  message. Commits need no AI marker of any kind: the disclosure is made
  once, in the PR.
- **You answer for the change.** You must be able to explain what it does
  and how it fits the rest of the broker without the tool's help.

A check on every pull request (`pr description`) fails when the description
has no "AI assistance" line or nothing under it.

## Working with coding agents

The guide a coding agent loads is `AGENTS.md` at the repository root, and its
skills are under `.agents/skills/`. Both point at this file and at the docs
site. They do not replace either: a rule belongs here, and a skill names the
heading it is under. `.agents/README.md` says how each tool finds them and
how to add a skill.

## Code conventions

### Docstrings and type hints

`ruff`'s `D` and `ANN` rules enforce both, so these are CI failures rather than
review notes. The developer reference is generated from the docstrings, which
makes a malformed one a docs regression too.

- **Google-style docstrings** on every module, class, function and test: one
  summary line, then `Args:` / `Returns:` / `Yields:` / `Raises:` when the
  signature needs them.
- **Full type hints**, staying `Optional`/`Union` from `typing` rather than
  `X | Y`. The whole codebase reads this way; don't start a second dialect in
  one file.
- **Module-level constants get an attribute docstring** naming the env var they
  read and the default that applies:

  ```python
  BROKER_SECRET = os.environ.get("BROKER_SECRET", "")
  """Shared secret for the session lifecycle endpoints, from `BROKER_SECRET`.

  Leaving it unset refuses to start unless `BROKER_DEV_MODE` is set, which
  starts the broker unauthenticated instead.
  """
  ```

- **A pydantic field whose meaning is non-obvious gets one too**, carrying the
  why. `RomIn.language` is the model: it explains that ScummVM boots one target
  per language, so without the field a multilingual game starts in whichever
  sorts first.

### Comments

- **Why, not what.** Skip anything the code already says.
- **No inline changelog.** Never record what a line used to do. That belongs in
  the commit message and the PR body.
- **Delete a comment the moment it stops matching the code.** Stale is worse
  than absent.
- **Do leave a why-comment on a fix that closes a race or a non-obvious trap.**
  The diff alone won't convey it and nobody re-derives it.
- **No em-dashes** in code, comments, docstrings, log strings, or
  documentation. Use a comma, parentheses, a colon, or split into two
  sentences.

### Logging

- **Module-level logger**: `log = logging.getLogger(__name__)`. No second
  `basicConfig`; `app.py` owns the one format.
- **Lazy `%s` interpolation, never f-strings**, so arguments aren't formatted
  when the level is off and messages stay groupable:
  `log.warning("save upload to %s failed: %s", url, exc)`.
- **Prefix by verb, not by module.** The format already carries `%(name)s`, so
  repeating the module is noise, but `"disc swap: ..."` or `"load state: ..."`
  inside a large emulator module tells you which operation failed.
- **Log every error path**, with enough context to act on it (platform, rom,
  session id, URL, status code). Successful operations log at `info` or `debug`
  and say what changed.
- **An `except` that logs nothing is a review finding.** Log it, or say in a
  comment why silence is right.

### Configuration and secrets

- **Never commit secrets.** No API keys, passwords, tokens, or broker secrets,
  hardcoded, in a fixture, or in a doc example.
- **All configuration is env vars read through `webstation_broker/settings.py`**,
  once, at import time. Don't scatter `os.environ.get(...)` through an endpoint
  or emulator module; add the setting with its attribute docstring and import it.
- **Compare secrets with `hmac.compare_digest`**, never `==`, which is a timing
  oracle. Encode both sides first (`.encode("utf-8", "replace")`) so a non-ASCII
  header rejects instead of raising.
- **A new setting is documented where operators look for it**, in the same PR:
  the page under `docs/content/docs/configuration/` that holds its neighbours.

### Tests

- **Tests travel with code.** New logic gets a test in `tests/`. New endpoints
  get endpoint tests. One module per emulator or subsystem. A room helper
  split out of `room.js` is the exception: its test is a `*.test.js` beside
  it in `frontend/src/`.
- **Tests are linted too.** CI runs `ruff check webstation_broker tests`, so the
  docstring and annotation rules apply to fixtures as well.
- **Reset module-global state with an autouse fixture** on both sides of the
  test. Session state is module-global, so a leak between tests is a false pass.
- **Redirect on-disk locations into `tmp_path`.** Emulator modules read their
  paths at import time into module globals, so the redirect is a monkeypatch of
  those globals, not of the environment. No test may touch a real container's
  config tree.
- **Factor repeated fixture construction into typed helpers** once it appears
  three or more times in a file.
- **A new test follows the naming and docstring style** of the tests beside it.

## RomM compatibility

The broker ships in an image that RomM installs pin and upgrade on their own
schedule, so one broker has to work with every RomM release still in the field.

- **The HTTP API is additive.** Add a field or a route; never remove one,
  rename one, or change what an existing one means. A RomM that has not heard
  of a new field ignores it, and one that still reads an old field keeps
  finding it.
- **Gate a behaviour an older RomM can't handle on a feature, not a version.**
  Name it in `compat.FEATURES` with the first RomM release that handles it, and
  ask `compat.supports("<feature>", version)` at the one place the behaviour
  diverges. Never compare version numbers inline: the table is the single list
  of what differs between releases.
- **An unknown version is the newest.** When detection fails nothing is gated,
  so a gate may only ever switch a workaround on for a RomM positively known to
  be old. It must never be what makes a launch fail.
- **Don't edit a recording to make it pass.** `tests/compat/fixtures/romm-<version>/`
  holds the calls that release makes, recorded from its source, and
  `tests/compat/test_replay.py` replays them. A failure there is a RomM in the
  field breaking: fix the broker or add a `FEATURES` entry. A new RomM release
  gets a new directory; an old one is only removed when its support is dropped.

How detection works, a worked example of a gate, and the list of supported
releases are in
[RomM compatibility](https://romm-streaming.github.io/romm-broker/docs/developer/compatibility).

## Security invariants

Each of these is a bug this project shipped once. A regression on any of them
blocks a PR.

- **Validate every caller-supplied rom or disc path against `ROM_ROOT`** with
  `os.path.realpath` (symlinks resolved) before it reaches a subprocess. Outside
  the root is a clean 400, not a launch.
- **Put a RomM-facing route on `api.secret_router`**, never on `api.router`.
  The secret is checked there before anything else, so the route can't forget
  to. `api.router` is for routes with a credential of their own (a seat
  token); adding one means adding it to `_OPEN_ROUTES` in `tests/test_api.py`.
- **Put `--` before a path in an argv list**, so a leading-dash filename can't
  become a flag.
- **Never `shell=True`.** Always list-form argv.
- **Never hold a lock across a network write.** Snapshot state under the lock,
  release, then write the response.
- **Reset state in the `except` when a launch fails.** Setting `running = True`
  before a `Popen` that raises leaves the broker permanently busy.
- **Write config files atomically**: `NamedTemporaryFile` in the target
  directory, then `os.replace`. Keep the trailing newline, and insert a missing
  key inside its `[Section]`, not at end of file.

## Adding an emulator

There's a dedicated walkthrough for this:
[Adding an emulator](https://romm-streaming.github.io/romm-broker/docs/developer/adding-an-emulator).

## Changing the image

The container image is built from `docker/` in this repository: the
Dockerfile, the overlay under `docker/root/`, and a smoke suite under
`docker/tests/` that boots the built image. A change there gets a smoke test
when it adds something a boot can check. Build and test locally with:

```bash
docker build -f docker/Dockerfile --build-arg VERSION=local -t romm-webstation:local .
docker/scripts/run-local.sh romm-webstation:local
```

The build context is the repository root. Without the `*_IMAGE` build
arguments it compiles Dolphin, Eden, Cemu and DuckStation, which takes hours; see
[Image pipeline](https://romm-streaming.github.io/romm-broker/docs/developer/image-pipeline#building-locally)
for how to reuse the cached builds, and for the workflows and tags. Files
under `docker/` are GPL-3.0 (`docker/LICENSE`); the rest of the repository is
AGPL-3.0.

## Documentation

Docs live under `docs/content/docs/` (Fumadocs) and deploy to GitHub Pages on
merge to `master`. If your change affects behavior a user or contributor would
read about, update the relevant page in the same PR.
