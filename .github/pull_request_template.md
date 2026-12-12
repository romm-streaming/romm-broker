<!--
Title: a conventional commit subject, e.g. "fix(dolphin): keep the save on a failed upload".
See CONTRIBUTING.md for the house rules. Delete any section that does not apply.
-->

## What and why

<!-- What changed and why, in your own words. Headings and lists are welcome. -->

## Linked issue

<!-- "Fixes #123" for a bug fix, "Closes #123" for a feature, or "none". Don't open an issue just to link one. -->

## How it was checked

<!-- What you actually ran or tried: tests, a local image build, a session against a real RomM. Say what was not checked too. -->

## Checklist

- [ ] The four CI gates pass locally: `ruff check webstation_broker tests`, the `create_app()` import check, `pytest -q`, and `npm test` in `frontend/`
- [ ] If `frontend/src` changed, `npm run build` in `frontend/` succeeds
- [ ] If behaviour, configuration or the API changed, the docs under `docs/` are updated
- [ ] New logic has tests, and new endpoints have endpoint tests
- [ ] Every commit is signed (`git log --format='%h %G?'` shows no `N`)

## AI assistance

<!-- Say whether an AI tool helped write this change and how much, in a plain sentence, or "none". -->
