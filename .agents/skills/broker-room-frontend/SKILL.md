---
name: broker-room-frontend
description: Working on the room interface. Use when touching anything under frontend/, adding or changing a translation, or changing how the room looks or behaves. Covers what npm test does and does not exercise, building by hand because CI does not, where things live in room.js, and the steps for a translation across languages. Trigger on any change under frontend/.
---

The room is vanilla JavaScript built with Vite. CI runs its helper tests and
nothing else, so the build is yours to run.

## Read first

- `docs/content/docs/developer/frontend.mdx` # Running it
- `docs/content/docs/developer/frontend.mdx` # Where things live in room.js
- `docs/content/docs/developer/frontend.mdx` # Adding or changing a translation
- `CONTRIBUTING.md` # Before you open a PR

## Steps

1. Find the code with the map in "Where things live in room.js" before
   searching the file.
2. Make the change.
3. Run the helper tests: the last gate in the command block in `AGENTS.md`.
   They cover the helper modules, not the page in a browser.
4. Build by hand with the build line in the same file. No `ci` gate runs
   it.
5. For a user-visible string, follow "Adding or changing a translation"
   through to its last step.

## Done when

- `(cd frontend && npm test)` passes.
- The build finishes.

## Stop and ask

- The behaviour can only be judged in a browser against a running
  container. Say what you could not see.
