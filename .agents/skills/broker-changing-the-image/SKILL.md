---
name: broker-changing-the-image
description: Changing the container image. Use when touching anything under docker/, or when a broker change needs a new binary, a default config or an overlay file in the image. Covers building locally without the multi-hour emulator compile, running the smoke suite with run-local.sh, when a smoke test is owed, the image-lint tools to run first, what a fork pull request cannot do, and the licence boundary of docker/. Trigger on any change under docker/.
---

The image is built from `docker/` with the repository root as its context.
A careless build costs hours, so the order below puts the cheap checks
first.

## Read first

- `CONTRIBUTING.md` # Changing the image
- `docs/content/docs/developer/image-pipeline.mdx` # Layout
- `docs/content/docs/developer/image-pipeline.mdx` # Building locally
- `docs/content/docs/developer/image-pipeline.mdx` # Smoke tests
- `docs/content/docs/developer/image-pipeline.mdx` # Fork pull requests
- `.github/workflows/ci.yml` job image-lint

## Steps

1. Find where the file belongs with "Layout". It also says which licence
   covers what you are adding.
2. Run the tools of the `image-lint` job on the files you touched, with the
   arguments the job uses. They take seconds and fail the pull request.
3. Ask whether an image is needed at all. "Building locally" ends with the
   case where it is not.
4. If it is, build as "Building locally" says, with the cached emulator
   images. Never run the bare build to see whether a change works.
5. Run the smoke suite against the image you built, as "Smoke tests" says.
6. Decide whether the change owes a smoke test, from "Changing the image",
   and write it next to the others.
7. Working from a fork? "Fork pull requests" says which checks will not run
   and who can run them.

## Done when

- The `image-lint` tools are clean on the touched files.
- The smoke suite passes against a locally built image, or you have told
  the user it was not run and why.

## Stop and ask

- The machine has no docker, or no cached emulator images to build from.
- The next command would start the emulator compile.
- A file's licence is unclear, or it would move across the `docker/`
  boundary.
