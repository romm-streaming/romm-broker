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
| `dev` | The head of romm-broker's `master` branch, rebuilt on every change. |
| `dev-<sha>-<pkg>` | Immutable. One exact build of that broker commit with that package set. |

`<pkg>` is the first eight characters of the md5 of
[`package_versions.txt`](package_versions.txt), a listing of every apt, pip
and npm package in the image plus the version each emulator resolved to at
build time. A weekly rebuild that changes nothing produces no new tag.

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

Everything runs on GitHub hosted runners under `.github/workflows/`. There
are no self hosted builders and no personal access tokens to rotate: every
workflow uses the repository's own `GITHUB_TOKEN`.

### The pipeline

`build.yml` is the only workflow that touches the image, and it runs the
same way whether a push to this repository, a broker release or commit, the
weekly check or a pull request asked for it.

1. **Build** on one runner. The runner first reclaims disk with
   `ci/scripts/free-disk.sh`, then builds the Dockerfile and pushes the
   result to GHCR **by digest only**, with no tag. Nothing a user can pull
   changes yet. Dolphin, Eden, Cemu and Lichii are the exception: each is
   built once per upstream version into
   `ghcr.io/romm-streaming/romm-webstation-emulators` and copied in from
   there, so only a new emulator release pays for a compile.
2. **Test** on a second runner. It pulls that digest, generates
   `package_versions.txt` for it with syft plus the in image versions
   manifest, runs the smoke suite under `ci/` against a live container, and
   runs a report only vulnerability scan on the SBOM. Screenshots, logs and
   the package listing are uploaded as the `smoke-artifacts` download.
3. **Publish** on a third runner, only if the tests passed. It points the real
   tags at the tested digest with `docker buildx imagetools create`, which
   is a manifest operation and uploads nothing. On stable builds it then
   commits the new `package_versions.txt` to the default branch as the
   `romm-streaming-ci` GitHub App, the only actor allowed past `main`'s
   ruleset. `push.yml` ignores that file, so the commit does not rebuild
   the image it describes. These commits also keep the repository active,
   which stops GitHub disabling its scheduled workflows after 60 idle days.
4. **Cleanup** deletes the untagged digest when a candidate passed its tests
   but was deliberately not published: a dry run, a pull request, or a weekly
   rebuild that changed nothing. A candidate that **failed** its tests is left
   in place, untagged, so it can be pulled by digest and debugged; the test
   summary prints the command. Delete those by hand from the package's
   versions page once you are done with them.

A stable build whose package hash matches what is already recorded is not
published at all. That is how the weekly rebuild avoids churning tags when
nothing moved.

The publish job pushes directly to the default branch. If branch protection
is turned on later it needs to allow the `github-actions[bot]` pushes, or the
record step will fail while the tags have already moved.

### Triggers

| Workflow | When | What |
| --- | --- | --- |
| `push.yml` | every push to `main` | Rebuilds and publishes both `latest` and `dev`, whether or not the package hash moved, because the Dockerfile or overlay changed. Documentation only changes and the bot's own `package_versions.txt` commits do not trigger it. |
| `check-upstream.yml` | every fifteen minutes | Reads romm-broker's latest release and `master` head, compares each with the `broker-ref` label on `:latest` and `:dev`, and dispatches a build for whichever differs. Skips a channel that already has a build queued or running. |
| `package-check.yml` | weekly, Sunday morning UTC | Dispatches a stable build of the current release so base image, apt and emulator updates get picked up. |
| `pr.yml` | pull requests | Lints the shell, workflow and Python pieces, then runs the full build and smoke suite with publishing off. Fork PRs get the lint job only, because a fork's token cannot push the candidate for the test runner to pull; see [Fork pull requests](#fork-pull-requests). |
| `build.yml` | by hand | `Actions > Build image > Run workflow`. Pick the channel, give a release tag or commit sha, and turn publish off for a dry run. |

### Fork pull requests

The `main` ruleset requires `lint` and `build / Test`. A fork PR only gets
`lint`, so it cannot merge on its own. Running `build.yml` by hand does not
fix that: it builds a branch of this repository (the default branch unless you
pick another), not the PR, and reports a check named `Test`.

To run the full suite on the fork's exact commit, a maintainer copies that
commit into a branch here and opens a draft PR from it. This is not a
formality. An in-repo PR runs the workflow files, `ci/` scripts, `Dockerfile`
and overlay from the PR's own commit, with `contents: write` and
`packages: write`, so it can push to this repository and publish to GHCR.
Read the whole fork diff, workflows and CI scripts included, before pushing
it, and push the SHA you reviewed rather than whatever the fork head is now:

```sh
gh pr view <n> -R romm-streaming/romm-webstation --json headRefOid
git fetch origin refs/pull/<n>/head
git push origin <reviewed-sha>:refs/heads/fork-pr-<n>
gh pr create -R romm-streaming/romm-webstation --draft --base main \
  --head fork-pr-<n> --title "CI for #<n> (do not merge)" --body "Runs build / Test for #<n>."
```

Check runs attach to the commit, so once `build / Test` passes on the draft
it also shows on the fork PR. Before merging, confirm the fork PR head is
still `<reviewed-sha>` (`gh pr view <n> --json headRefOid`). If the fork has
pushed again, or main moved and the PR had to be updated, review and push the
new head the same way. Merge the fork PR, then close the draft and delete the
`fork-pr-<n>` branch.

Polling is what lets this repository live anywhere without a token from the
broker repository. `check-upstream.yml` also accepts a `repository_dispatch`
of type `broker-release` or `broker-push`, so romm-broker's own workflows
can trigger it immediately later if that is ever wanted; the poll stays as
the fallback.

Every stable release gets built. For `master` the poll builds whatever HEAD
is at the time it looks, so a burst of commits inside one window produces
one dev image, and `dev` always ends up at the newest commit.

### Runner disk

The image is about ten gigabytes uncompressed and the compiled emulators
need several more during the build. A GitHub hosted runner guarantees about
fourteen gigabytes free on its root disk, which is why the build and the
tests run on separate runners and why every job starts with
`ci/scripts/free-disk.sh`: it removes preinstalled toolchains nothing here
uses and, when the runner's second disk at `/mnt` has more room, moves
docker's data root there. The script prints `df` before and after so each
run log shows what it actually had to work with.

### Smoke tests

`ci/` is a pytest suite that treats the image as a black box. It starts a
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
ci/run-local.sh ghcr.io/romm-streaming/romm-webstation:latest
ci/run-local.sh romm-webstation:local -k desktop -v
WEBSTATION_KEEP=1 ci/run-local.sh romm-webstation:local   # leave the container up afterwards
```

Screenshots and container logs land in `ci/artifacts/`. Adding a check means
adding a test file next to the others; anything importable from
`conftest.py` gives you a running container, an HTTPS client with the
secret, and `docker exec` inside it.

### Building locally

```bash
docker build \
  --build-arg BROKER_RELEASE=v0.10.0 \
  --build-arg VERSION=v0.10.0 \
  --build-arg BUILD_DATE="$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  -t romm-webstation:local .
ci/scripts/package-versions.sh romm-webstation:local package_versions.txt
ci/run-local.sh romm-webstation:local
```

`BROKER_RELEASE` takes a release tag or any commit sha from romm-broker. Left
unset, the Dockerfile picks the latest release itself.

## Repository layout

```
Dockerfile               the image, single file, builder stages for Dolphin, Eden, Cemu and Lichii
root/                    files layered over the base image: s6 services, nginx template,
                         emulator defaults, desktop launchers, the MOTD branding
package_versions.txt     what the current :latest contains, committed by the pipeline
ci/                      smoke tests and the scripts the workflows call
.github/workflows/       build.yml, push.yml, check-upstream.yml, package-check.yml, pr.yml
```

## License

[GPL-3.0](LICENSE), carried over from docker-webstation. The broker itself is
[AGPL-3.0](https://github.com/romm-streaming/romm-broker/blob/master/LICENSE).
