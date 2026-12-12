# romm-webstation

All in one emulation desktop for [RomM](https://romm.app/), streamed to the
browser with [selkies](https://docs.linuxserver.io/selkies/) and driven by
[romm-broker](https://github.com/romm-streaming/romm-broker). RomM activates a
game over REST, the broker launches the right emulator inside this container,
restores save data, and hands back a link to a collaborative room with the
stream embedded in it.

The image is built on
[linuxserver.io's selkies base image](https://github.com/linuxserver/docker-baseimage-selkies)
and is the continuation of the `romm` branch of
[linuxserver/docker-webstation](https://github.com/linuxserver/docker-webstation).

**Full documentation, including RomM wiring, reverse proxy, GPU setup and
per emulator BIOS notes: https://romm-streaming.github.io/romm-broker/**

```
ghcr.io/romm-streaming/romm-webstation
```

## Tags

| Tag | What it is |
| --- | --- |
| `latest` | The newest stable romm-broker release, rebuilt weekly for package updates. |
| `vX.Y.Z` | That broker release. Moves on weekly package rebuilds until the next release is cut. |
| `vX.Y.Z-<pkg>` | Immutable. One exact build of that release with that package set. |
| `dev` | The head of romm-broker's `master` branch, rebuilt on every change that can reach the image. |
| `dev-<sha>` | That commit's build. |
| `dev-<sha>-<pkg>` | Immutable. One exact build of that broker commit with that package set. |

`<pkg>` is the first eight characters of the md5 of the image's package
listing: every apt, pip and npm package plus the version each emulator
resolved to at build time. The listing is the `package_versions.txt` file in
each build's `smoke-artifacts` download. A weekly rebuild that changes
nothing produces no new tag.

## What is inside

The desktop ships every emulator the broker can drive, with controller
profiles and sane defaults pre-seeded on first run:

Azahar, Cemu, Dolphin, DOSBox Staging, DuckStation, Eden, ES-DE, Flycast,
GZDoom and Freedoom, Lichii (experimental), MAME, melonDS, Modrinth App, PCSX2,
PPSSPP, RetroArch, RPCS3, ScummVM, shadPS4, xemu, Xenia Edge, plus DarkPlaces,
EDuke32, Flips, a Chromium browser and a file manager.

Dolphin, Eden and Cemu are compiled from source at build time; the rest
install from Ubuntu PPAs, upstream AppImages or release tarballs. Inside a
running container `webstation-versions` prints what each one resolved to.

## Running it

The image only runs in Wayland mode and is meant to be used with a GPU.
Without one the desktop still works on software rendering but most emulators
will not. The [container page](https://romm-streaming.github.io/romm-broker/docs/container)
on the docs site has the full parameter list, the NVIDIA notes and the RomM
`config.yml` to pair with it.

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
      - 3001:3001
    shm_size: "1gb"
    restart: unless-stopped
```

| Parameter | Function |
| --- | --- |
| `-p 3000` | HTTP. Must sit behind a reverse proxy. |
| `-p 3001` | HTTPS with a self signed certificate, for direct access while testing. |
| `-v /config` | The user's home. Emulator settings, BIOS and firmware, save data, the broker's pid record and export directory. |
| `-v /romm/library` | Your ROM library, at the same path RomM mounts it. |
| `-e PUID` / `-e PGID` | The uid and gid the desktop, emulators and broker run as. |
| `-e SUBFOLDER` | URL prefix everything is served under. Default `/streaming/`, must match your reverse proxy. |
| `-e BROKER_SECRET` | Shared secret RomM sends as `X-Broker-Secret`. Without it the broker refuses to start. |
| `-e BROKER_FRAME_ANCESTORS` | Optional. Which pages may embed the room, as a space-separated Content-Security-Policy `frame-ancestors` list, such as RomM's origin `https://romm.example.com`. Unset or blank, any page can. The stream inside the room follows it as `'self' <value>`. |
| `-e SELKIES_FRAME_ANCESTORS` | Optional. Which pages may contain the stream page in a frame. Unset or empty, this image sets it to `'self' <BROKER_FRAME_ANCESTORS>`, or to `*` when that is unset too, instead of selkies' own default `'self'`, because the stream is framed by the room, which RomM frames in turn. Set it only to override that. |
| `-e EDEN_LEGACY=true` | Optional. Swaps Eden for upstream's legacy build of the same version, for CPUs without AVX2 (pre-Haswell, pre-Ryzen). Downloaded to `/config/.local/share/eden-legacy` on first start: a 70 MB download, about 300 MB once extracted. |
| `-e XEMU_LEGACY=true` | Optional. Swaps xemu for the build from the xemu maintainer's Ubuntu PPA, for CPUs without AVX2 (pre-Haswell, pre-Ryzen). Downloaded to `/config/.local/share/xemu-legacy` on first start, about 16 MB. |
| `-e SELKIES_FRAMERATE` | Optional. Capture frame rate as `initial,min-max`. Default `60,30-60`. See [TV and weak clients](#tv-and-weak-clients). |
| `-e SELKIES_ENCODER` | Optional. Encoder list: the first is the default, the whole list is what clients may choose. Default `h264enc,h265enc,vp8enc,vp9enc,av1enc,jpeg`. See [TV and weak clients](#tv-and-weak-clients). |
| `-e SELKIES_VIDEO_BITRATE` | Optional. Starting video bitrate in kbps. Default `8000`. See [TV and weak clients](#tv-and-weak-clients). |
| `--shm-size=1gb` | Recommended for every desktop image. |

Open `https://yourhost:3001/streaming/` once to run each emulator's first time
setup, then wire the container into RomM as described in the docs.

### TV and weak clients

Selkies captures between 30 and 60 fps by default
(`SELKIES_FRAMERATE=60,30-60`), starting at 60 unless the client asks for
another rate in that range. Selkies lowers the capture rate when the browser
reports that its decoder cannot keep up. In one manual test on a Fire TV 4K Max
that report read about 10 fps after start-up, and with VSync on RetroArch was
seen running the game itself at that rate, not just the stream. The 30 fps
floor limits how far that can go: such a client still gets 30 fps capture by
default, and with VSync on the game may then run at half speed rather than a
sixth. The 60 fps ceiling replaces Selkies' own 240, so clients can no longer
pick a higher rate; set your own range, for example
`SELKIES_FRAMERATE=60,30-144`, if you need one.

If a TV's decoder does keep up at 60 fps, pin the frame rate there instead.
This turns off the decode pace backoff, so a client that really cannot decode
60 fps gets no relief; keep the default for those. These three settings are
the set that played well on a Fire TV 4K Max in manual testing:

| Variable | Value | Why |
| --- | --- | --- |
| `SELKIES_FRAMERATE` | `60,60-60` | Locks capture at 60 fps, so the client's decode pace report cannot lower it. |
| `SELKIES_ENCODER` | `h264enc,jpeg` | Offers only H.264, which TV hardware decodes well, and jpeg as the fallback. H.264 is already the default; the change is that h265, vp8, vp9 and av1 are removed. |
| `SELKIES_VIDEO_BITRATE` | `15000` | Starts at 15 Mbps. At 25 Mbps congestion control kept cutting the bitrate on that client and latency climbed from a few ms to over 100 ms. |

In compose:

```yaml
    environment:
      - SELKIES_FRAMERATE=60,60-60
      - SELKIES_ENCODER=h264enc,jpeg
      - SELKIES_VIDEO_BITRATE=15000
```

With `docker run`:

```sh
docker run -d --name webstation \
  -e SELKIES_FRAMERATE=60,60-60 \
  -e SELKIES_ENCODER=h264enc,jpeg \
  -e SELKIES_VIDEO_BITRATE=15000 \
  ... ghcr.io/romm-streaming/romm-webstation:latest
```

These are per container settings. The image `ENV` only sets the default, and
any `-e` or `environment:` value replaces it, so a container for desktop
browsers and one for the TV can run side by side with different values.

## How this image is built

The image lives in the broker's repository, under `docker/`, and installs the
broker and the room frontend from the same checkout. One commit names both,
so there is no broker release to wait for and no second repository to keep in
step. Everything runs on GitHub hosted runners with the repository's own
`GITHUB_TOKEN`.

Pull requests build and test the image and publish nothing. A commit on
`master` moves `dev`, a release moves `latest` and `vX.Y.Z`, and no tag moves
before the smoke suite has passed on that exact digest.

### The pipeline

`.github/workflows/image.yml` is the only workflow that touches the image.

1. **Build** on one runner. The runner first reclaims disk with
   `docker/scripts/free-disk.sh`, then builds `docker/Dockerfile` with the
   repository root as context and pushes the result to GHCR **by digest
   only**, with no tag. Nothing a user can pull changes yet. Dolphin, Eden,
   Cemu and Lichii are the exception: each is built once per upstream version
   into `ghcr.io/romm-streaming/romm-webstation-emulators` and copied in from
   there, so only a new emulator release pays for a compile.
2. **Test** on a second runner. It pulls that digest, generates
   `package_versions.txt` for it with syft plus the in image versions
   manifest, runs the smoke suite under `docker/tests/` against a live
   container, and runs a report only vulnerability scan on the SBOM.
   Screenshots, logs and the package listing are uploaded as the
   `smoke-artifacts` download.
3. **Publish** on a third runner, only if the tests passed and the caller
   asked for it. It points the real tags at the tested digest with
   `docker buildx imagetools create`, which is a manifest operation and
   uploads nothing.
4. **Cleanup** deletes the untagged digest when a candidate passed its tests
   but was deliberately not published: a dry run, a pull request, or a
   rebuild that changed nothing. A candidate that **failed** its tests is left
   in place, untagged, so it can be pulled by digest and debugged; the test
   summary prints the command. Delete those by hand from the package's
   versions page once you are done with them.

A stable build whose `vX.Y.Z-<pkg>` tag is already in the registry is not
published again. That is how a rebuild avoids churning tags when nothing
moved, and that tag is the only record of the hash: nothing is committed back
to the repository.

### Triggers

| Workflow | When | What |
| --- | --- | --- |
| `ci.yml` | pull requests | `image-lint` lints the shell, workflow and smoke suite pieces. `image` runs the full build and smoke suite with publishing off, when the pull request touches `docker/`, `webstation_broker/`, `frontend/`, `pyproject.toml` or the workflows. Fork PRs get the lint job only, because a fork's token cannot push the candidate for the test runner to pull; see [Fork pull requests](#fork-pull-requests). |
| `image-dev.yml` | push to `master` | Builds the commit and moves `dev`, `dev-<sha>` and `dev-<sha>-<pkg>` once it passes. Skipped for changes that only touch docs, Markdown or the broker's unit tests. Builds run one at a time; of the commits waiting, only the newest is built. |
| `release.yml` | a release is cut | After release-please creates `vX.Y.Z`, builds that tag and moves `latest`, `vX.Y.Z` and `vX.Y.Z-<pkg>`. |
| `package-check.yml` | Sundays 05:30 UTC | Rebuilds the latest release. Publishes only when the package hash changed. |
| `image.yml` | by hand | `Actions > image > Run workflow`. Pick the channel and, for stable, give a release tag as the ref. Publish is off unless you turn it on. This is also how to retry a release whose build failed or was dropped from the queue: channel stable, the release tag as ref, publish and force on. |

### Fork pull requests

A fork PR only gets the lint jobs; its `image / Test` check is skipped.
Running `image.yml` by hand does not test it either: that builds a branch of
this repository, not the PR.

To run the full suite on the fork's exact commit, a maintainer copies that
commit into a branch here and opens a draft PR from it. This is not a
formality. An in-repo PR runs the workflow files, `docker/scripts/`,
`docker/Dockerfile` and overlay from the PR's own commit with
`packages: write`, so it can push to GHCR. Read the whole fork diff,
workflows and scripts included, before pushing it, and push the SHA you
reviewed rather than whatever the fork head is now:

```sh
gh pr view <n> -R romm-streaming/romm-broker --json headRefOid
git fetch origin refs/pull/<n>/head
git push origin <reviewed-sha>:refs/heads/fork-pr-<n>
gh pr create -R romm-streaming/romm-broker --draft --base master \
  --head fork-pr-<n> --title "ci: run image tests for #<n> (do not merge)" --body "Runs image / Test for #<n>."
```

Check runs attach to the commit, so once `image / Test` passes on the draft
it also shows on the fork PR. Before merging, confirm the fork PR head is
still `<reviewed-sha>` (`gh pr view <n> --json headRefOid`). If the fork has
pushed again, review and push the new head the same way. Merge the fork PR,
then close the draft and delete the `fork-pr-<n>` branch.

### Runner disk

The image is about ten gigabytes uncompressed and the compiled emulators
need several more during the build. A GitHub hosted runner guarantees about
fourteen gigabytes free on its root disk, which is why the build and the
tests run on separate runners and why every job starts with
`docker/scripts/free-disk.sh`: it removes preinstalled toolchains nothing here
uses and, when the runner's second disk at `/mnt` has more room, moves
docker's data root there. The script prints `df` before and after so each
run log shows what it actually had to work with.

### Smoke tests

`docker/tests/` is a pytest suite that treats the image as a black box. It starts a
container with a known `BROKER_SECRET` and no GPU, exactly what a runner can
offer, and checks:

- **Boot.** Health answers, every s6 service the overlay and base image
  define is active, the broker started exactly once, every launcher shipped
  in `/defaults/desktop` points at a binary that exists, and the versions
  manifest covers every emulator resolved from an upstream "latest".
- **Auth.** Every lifecycle route answers 403 without the secret or with a
  wrong one. The room context answers 401 for a bogus token. The selkies
  token endpoint, which mints stream tokens, is closed. The stream and room
  websockets refuse connections with no token or a bogus one.
- **Desktop session.** Activate a `desktop` session through the API, confirm
  status reports it, confirm the stream websocket accepts the session token
  and closes a bogus one, open the room URL in headless Chromium, wait for
  selkies to report the stream started, screenshot it, and check the image
  is a picture rather than a blank canvas. Then exit and confirm the session
  is gone. The screenshot is kept as an artifact.
- **Security posture.** The broker, selkies, the compositor and PulseAudio
  run as `abc`, the broker and selkies ports are bound to loopback only with
  nginx the only public listener, dev mode is off, the selkies master token
  and the broker secret appear in no response or log, and a container
  started without `BROKER_SECRET` refuses to bring the broker up.
- **Legacy builds.** Without `EDEN_LEGACY` and `XEMU_LEGACY` the bundled
  Eden and xemu are left alone. A second container with both set swaps in
  the downloaded builds, keeps xemu's argv[0] as `/opt/xemu/AppRun` so the
  broker can find it, leaves no unresolved libraries, and lists both in
  `webstation-versions`. This check downloads from git.eden-emu.dev and
  Launchpad, so it runs on pull requests and with
  `WEBSTATION_LEGACY_TESTS=1` locally, not on release builds.

Run it against any image on a machine with docker:

```bash
docker/scripts/run-local.sh ghcr.io/romm-streaming/romm-webstation:latest
docker/scripts/run-local.sh romm-webstation:local -k desktop -v
WEBSTATION_KEEP=1 docker/scripts/run-local.sh romm-webstation:local   # leave the container up afterwards
```

Screenshots and container logs land in `docker/tests/artifacts/`. Adding a check means
adding a test file next to the others; anything importable from
`conftest.py` gives you a running container, an HTTPS client with the
secret, and `docker exec` inside it.

### Building locally

From the repository root, which is the build context:

```bash
docker build -f docker/Dockerfile \
  --build-arg VERSION=local \
  --build-arg BUILD_DATE="$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  -t romm-webstation:local .
docker/scripts/run-local.sh romm-webstation:local
```

The image carries the broker from your working tree, uncommitted changes
included. `VERSION` is what it reports as its own and the broker's version.
Without the `*_IMAGE` build arguments the build compiles Dolphin, Eden and
Cemu, which takes hours; pass the cached images named in any recent `image`
run summary to skip that, for example
`--build-arg DOLPHIN_IMAGE=ghcr.io/romm-streaming/romm-webstation-emulators:dolphin-<version>-<recipe>`.

## Layout

```
docker/Dockerfile        the image, single file, builder stages for Dolphin, Eden, Cemu and Lichii
docker/root/             files layered over the base image: s6 services, nginx template,
                         emulator defaults, desktop launchers, the MOTD branding
docker/tests/            smoke tests that boot the built image
docker/scripts/          scripts the Dockerfile and the workflows call
.github/workflows/       image.yml builds and tests; ci.yml calls it on pull requests
```

## License

Everything under `docker/` is [GPL-3.0](LICENSE), carried over from
docker-webstation. The broker itself is [AGPL-3.0](../LICENSE).
