# romm-broker

Session broker and collaboration interface for the RomM webstation container.
The container runs one game session at a time. RomM activates a game over
REST (a standard way for programs to talk to each other over the web); the
broker then launches the emulator, restores your save data if there is any,
and hands back a link with an access token built into it. That link opens a
collab room with the selkies stream embedded right in the page (in an
iframe, a window that shows one web page inside another). Exiting saves your
game's state, stops the emulator, and archives the session's save delta (the
save-data changes made during that session).

**Documentation: https://romm-streaming.github.io/romm-broker/**

## Quickstart

Starting point: you already have RomM running and want to add emulators to it.

Run the container. The image is built from this repository's `docker/`
folder and published to `ghcr.io/romm-streaming/romm-webstation`:

```yaml
services:
  webstation:
    image: ghcr.io/romm-streaming/romm-webstation:latest
    container_name: webstation
    environment:
      - PUID=1000
      - PGID=1000
      - TZ=Etc/UTC
      - SUBFOLDER=/streaming/
      - BROKER_SECRET=change-me
    devices:
      - /dev/dri:/dev/dri
    volumes:
      - /path/to/config:/config
      - /path/to/library:/romm/library
    ports:
      - 3000:3000
    shm_size: "1gb"
    restart: unless-stopped
```

```bash
docker compose up -d
```

`/dev/dri` gives the container access to an Intel or AMD graphics card (this
is called GPU passthrough). NVIDIA cards need more: the container runtime
*and* the `/dev/nvidia-modeset` device node. Without that device node, the
emulator can draw each frame but can't display it, so the stream just stays
black. You can also pre-load BIOS and firmware files with an optional volume
mount, instead of copying them in by hand through the desktop; see
[Running the container](https://romm-streaming.github.io/romm-broker/docs/container).

Then point RomM at it: add a `webstation` container under
`streaming.containers` in RomM's `config.yml`, using the same `SUBFOLDER` and
`BROKER_SECRET` values you set above. Then open each emulator once from the
desktop to install its BIOS/firmware and make sure your controllers work.
BIOS files uploaded to a platform in RomM are copied into place at launch for
RetroArch, DuckStation and Flycast.

For the full walkthrough, including the `config.yml` example, NVIDIA GPU
setup, reverse proxying the container behind RomM's own origin, and
per-emulator setup:

| | |
| --- | --- |
| [Running the container](https://romm-streaming.github.io/romm-broker/docs/container) | the compose/CLI examples above in full, GPU details, first run |
| [Reverse proxy](https://romm-streaming.github.io/romm-broker/docs/deployment/reverse-proxy) | serving the container from RomM's origin |
| [Emulator setup](https://romm-streaming.github.io/romm-broker/docs/emulators/setup) | the one-time BIOS/firmware/controller setup each emulator needs |

Or follow the [Quickstart guide](https://romm-streaming.github.io/romm-broker/docs/quickstart)
on the docs site: the same walkthrough in order, with the pitfalls people
actually hit called out as they come up, and a
[Troubleshooting](https://romm-streaming.github.io/romm-broker/docs/troubleshooting)
page if something still doesn't work.

## Configuration

Everything is set through environment variables on the container. Two of
them have to match RomM's `config.yml`:

- `SUBFOLDER` (default `/streaming/`) is the URL path the broker and the room
  live under.
- `BROKER_SECRET` is the shared password RomM sends as `X-Broker-Secret`.
  The broker refuses to start without it, unless it's running in dev mode.

`ROM_ROOT` (default `/romm`) only needs changing if your library is mounted
somewhere outside `/romm`. Every other variable, broker-wide and
per-emulator, is listed on the
[Configuration](https://romm-streaming.github.io/romm-broker/docs/configuration)
page.

## Documentation

| | |
| --- | --- |
| [Overview](https://romm-streaming.github.io/romm-broker/docs) | what the broker is and how a session flows |
| [Configuration](https://romm-streaming.github.io/romm-broker/docs/configuration) | every environment variable, for the broker and for each emulator |
| [Emulators](https://romm-streaming.github.io/romm-broker/docs/emulators) | what each launcher supports and its one-time desktop setup |
| [REST API](https://romm-streaming.github.io/romm-broker/docs/api) | activate, join, save states, exit, save archives, status |
| [Using the room](https://romm-streaming.github.io/romm-broker/docs/using-the-room) | the collab room from a player's side: chat, webcam, controller handoff |
| [Developer guide](https://romm-streaming.github.io/romm-broker/docs/developer) | layout, conventions, adding an emulator, RomM compatibility, the image pipeline, the generated Python reference |

## Troubleshooting and help

Start with [Troubleshooting](https://romm-streaming.github.io/romm-broker/docs/troubleshooting),
which is organized by symptom. If nothing there matches, search or open an
issue on [GitHub](https://github.com/romm-streaming/romm-broker/issues). For a
security problem, follow [SECURITY.md](SECURITY.md) instead of opening a
public issue.

## Layout

```
webstation_broker/       FastAPI app (pip installable, console script webstation-broker)
  api.py                 activate / join / exit / status / state and archive REST endpoints
  room.py                collab websocket (chat, webcam fanout, resolution, input passing)
  session.py             single-session state, room broadcast, gamepad/MK assignment
  selkies.py             token pushes to the selkies control plane
  outbox.py              per-connection outbound queue, so a slow room socket delays only itself
  saves.py               save archive restore on activate, delta dump on exit
  memcard.py             whole memory card capture and hydrate
  imports.py             declared save/state/card imports, placed or refused per emulator in preflight
  screenshot.py          save-state thumbnail capture over the selkies screenshot API
  callback.py            exit-time save archive upload to the parent
  settings.py            environment-driven configuration
  compat.py              RomM version detection and the features gated on it
  main.py                console-script entrypoint; refuses to start without BROKER_SECRET or dev mode
  app.py                 application factory, SUBFOLDER mount, orphan reaping on start
  emulators/             one launcher per emulator, all subclassing emulators.base.Emulator
frontend/                vite vanilla-JS room interface
scripts/                 check_broker.py (monitoring check), sync_core_info.py (core catalog upkeep, dev only)
tests/                   pytest suite; tests/compat replays the calls each supported RomM release makes
docker/                  the container image: Dockerfile, overlay under root/, smoke tests, build scripts
docs/                    the documentation site (Fumadocs, deployed to GitHub Pages)
```

## Development

```bash
uv venv && uv pip install -e . pytest pytest-asyncio "ruff==0.16.1"
.venv/bin/pytest -q
.venv/bin/ruff check webstation_broker tests
```

Every module, class and function carries a Google-style docstring and full
type hints; ruff enforces both and the developer reference on the docs site is
generated from them. To run the broker from source inside the container, set
`BROKER_DEV_MODE=true` and mount the checkout at `/broker`; see
[Dev mode](https://romm-streaming.github.io/romm-broker/docs/container/dev-mode).

The image is built from `docker/Dockerfile` with the repository root as
context, and `docker/scripts/run-local.sh <image>` runs the smoke tests
against any image. Everything under `docker/` is GPL-3.0
([docker/LICENSE](docker/LICENSE)), carried over from docker-webstation. See
[Image pipeline](https://romm-streaming.github.io/romm-broker/docs/developer/image-pipeline)
for the build, the workflows and the tags.

Building the docs locally:

```bash
cd docs && npm ci && cd ..
uv pip install ./docs/node_modules/fumadocs-python
PYTHONPATH=. .venv/bin/fumapy-generate webstation_broker --dir docs
cd docs && npm run generate && npm run dev
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for the PR workflow.

A session can stream a full desktop with a real terminal on it. Before
exposing this beyond your own LAN (your home network), read
[SECURITY.md](SECURITY.md).

## Releases

Versions follow semver (semantic versioning: three numbers, major.minor.patch,
where a bigger change bumps a more significant number). release-please cuts
each release automatically from `master`, based on the commit messages:
a `feat:` commit bumps the minor number, a `fix:` commit bumps the patch
number. Each release also builds the container image and, once its smoke
tests pass, moves the `latest` and `vX.Y.Z` tags to it; every change on
`master` that can reach the image does the same for `dev`.
See [Releases](https://romm-streaming.github.io/romm-broker/docs/releases) and
[CHANGELOG.md](CHANGELOG.md).

## License

[GNU AGPLv3](LICENSE)
