---
name: broker-updating-the-docs
description: Updating the documentation site alongside a change. Use when behaviour a user or contributor reads about changes, when adding an emulator, a setting or an API route, or when editing anything under docs/. Covers which page documents which kind of change, frontmatter quoting, meta.json, the generated Python reference that is never committed, and building the site before pushing. Trigger on any change under docs/.
---

The site lives under `docs/content/docs/`. The two sources below say when a
page is owed and how pages are written and built.

## Read first

- `CONTRIBUTING.md` # Documentation
- `docs/content/docs/developer/documentation.mdx` # Local preview
- `docs/content/docs/developer/documentation.mdx` # Writing pages
- `docs/content/docs/developer/documentation.mdx` # The Python reference

## Steps

1. Decide whether a page is owed, from "Documentation".
2. Find the page. Search `docs/content/docs/` for the name of the thing you
   changed (the setting, the route, the emulator) before browsing folders: a
   page that already mentions it is the page to edit. If nothing mentions
   it, pick the folder whose pages describe its neighbours.
3. Edit as "Writing pages" says. A new page also needs its folder's
   `meta.json`.
4. Changed a docstring? "The Python reference" says what is generated from
   it and where that output goes.
5. Build the site as "Local preview" says and read the build output.

## Done when

- The site builds.
- `git status` shows no generated reference file.

## Stop and ask

- No existing page fits the change.
- A page already disagrees with the code in a way your change did not cause.
