---
name: broker-romm-compatibility
description: Keeping the broker working against every supported RomM release. Use when adding or changing a route, a request or response field, or any behaviour RomM sees, when a test under tests/compat fails, or when a new RomM release needs support. Covers the decision path (additive or not, gated or not, new fixture directory or not), where a gate goes, and why a recording is never edited. Trigger on any change under webstation_broker/api.py, webstation_broker/compat.py or tests/compat/.
---

One broker serves every RomM release still in the field. The rules for that
are in the sources below; this skill is the order to ask the questions in.

## Read first

- `CONTRIBUTING.md` # RomM compatibility
- `docs/content/docs/developer/compatibility.mdx` # Supported RomM releases
- `docs/content/docs/developer/compatibility.mdx` # The API is additive
- `docs/content/docs/developer/compatibility.mdx` # Gating a behaviour on a feature
- `docs/content/docs/developer/compatibility.mdx` # The recorded calls
- `CONTRIBUTING.md` # Security invariants -- the router rule

## Steps

Answer three questions in order.

1. **Does RomM see it?** A route, a request field or a response field. If
   not, this skill does not apply.
2. **Is it additive?** Hold the change against "The API is additive". If it
   is not, stop and ask.
3. **Would an older RomM mishandle it?** If so, read "Gating a behaviour on
   a feature" and follow its numbered steps, tests included. If not, no
   gate is needed.
4. A new route: check which router it belongs on against the router rule in
   "Security invariants".
5. Run the replay: `.venv/bin/pytest tests/compat tests/test_compat.py -q`.
6. A replay failure is information about a released RomM. Read "The
   recorded calls" before touching anything under `tests/compat/fixtures/`.

For a new RomM release, "The recorded calls" has the procedure; "Supported
RomM releases" is the table to update with it.

## Done when

- `.venv/bin/pytest tests/compat -q` passes.
- `git status tests/compat/fixtures` is clean, unless the change adds a
  directory for a new release.

## Stop and ask

- The change cannot be made additive.
- A recording looks wrong for the release it is named after.
- Support for a release would have to be dropped.
