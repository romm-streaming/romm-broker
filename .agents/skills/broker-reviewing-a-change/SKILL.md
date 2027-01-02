---
name: broker-reviewing-a-change
description: Reviewing a diff or pull request on romm-broker. Use when reviewing your own change before asking for sign-off, or someone else's PR. Covers a fixed pass order (security invariants, save-data paths, RomM compatibility, logging and error paths, tests present) and how to report findings, as file and line plus one sentence, most severe first, nothing invented, with a note when a check could catch the same thing next time.
---

Five passes over the diff, in a fixed order, each against one written
source. The order puts what has hurt users first.

## Read first

- `CONTRIBUTING.md` # Security invariants
- `CONTRIBUTING.md` # RomM compatibility
- `CONTRIBUTING.md` # Logging
- `CONTRIBUTING.md` # Tests
- `docs/content/docs/developer/architecture.mdx` # Save data flow
- `docs/content/docs/developer/adding-an-emulator.mdx` # Decide what the emulator can do -- the save-subtree rule

## Steps

Read the whole diff once before the first pass, every changed line. Then
make each pass on its own; do not merge them.

1. **Security invariants.** Take the list one invariant at a time and look
   for it in every hunk that builds an argv, resolves a path from a
   request, adds a route, takes a lock, starts a process or writes a
   config file.
2. **Save-data paths.** Any hunk that touches `save_root`, `save_subtrees`,
   a state path, a memory card or the archive code: follow the path from
   "Save data flow" and ask what ends up in the archive and what a restore
   would overwrite.
3. **RomM compatibility.** Any hunk under `webstation_broker/api.py`, a
   response model or `tests/compat/`: hold it against "RomM compatibility".
4. **Logging and error paths.** Every new `except`, every new log line,
   every early return on failure, against "Logging".
5. **Tests present.** For each behaviour the diff adds or changes, find the
   test that would fail without it. A test that passes with the change
   reverted does not count.

Then report:

- One line per finding: `path:line`, then one sentence saying what is
  wrong and what it causes.
- Most severe first, across passes.
- A pass that found nothing says "nothing found". That is a result.
- Report only what you can point at. If you could not confirm it from the
  code, say it is unconfirmed or leave it out.
- If a lint rule, a test or a drift check could catch that kind of finding
  next time, add "a check could catch this" and name the check.

Reviewing someone else's pull request, the report is the whole job. Do not
push fixes to their branch.

## Done when

- Each of the five passes has a result.
- Every finding has a file and a line.

## Stop and ask

- A finding needs a running container to confirm.
- The diff is too large to hold in one review. Ask which part first.
- Before posting the review anywhere.
