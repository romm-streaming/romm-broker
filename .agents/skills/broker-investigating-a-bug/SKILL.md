---
name: broker-investigating-a-bug
description: Finding the cause of a broker failure before changing anything. Use when a launch, save, save state, audio or display problem is reported, when a user report needs reproducing, or when a fix did not work. Covers gathering evidence first, isolating the layer from the container up to RomM, one hypothesis and one change at a time, stopping after three failed fixes, and writing the failing test before the fix.
---

A broker failure can sit in any of five layers, and a fix aimed at the
wrong one hides the bug instead of removing it. Find the layer first.

## Read first

- `docs/content/docs/troubleshooting.mdx`
- `docs/content/docs/deployment/troubleshooting.mdx`
- `docs/content/docs/container/dev-mode.mdx` # Running outside the container
- `docs/content/docs/container/image-internals.mdx` # Boot sequence

## Steps

1. **Collect evidence before reading code.** The image and broker version,
   the RomM version, the emulator, the exact request that failed, and the
   broker log around it. If the report lacks one of these, that is the
   first thing to ask for.
2. **Match the symptom** against the two troubleshooting pages. A known
   cause that fits the evidence ends the search.
3. **Search the history.** `git log --grep` for the emulator and the
   symptom, and read every fix commit that turns up before forming a
   theory. This bug may have been fixed once already.
4. **Isolate the layer, from the bottom up.** Rule each one out with
   evidence, not by reasoning about it:

   | Layer | The fault is here if |
   | --- | --- |
   | Container | a service is down or the session has no display, before any launch |
   | Emulator process | the same game fails the same way from the desktop, without the broker |
   | Control interface | the process runs but the socket, stdin command or hotkey gets no answer |
   | Broker API | the emulator is fine by hand and the route returns the wrong thing |
   | RomM | the broker's response is right and RomM does the wrong thing with it |

5. **One hypothesis, one change.** Write down what you expect the change
   to do, make it, and look. Undo a change that did not help before trying
   the next.
6. **After three failed fixes, stop.** Report what was ruled out and what
   evidence is missing. A fourth guess is not a method.
7. **Write the failing test, then the fix.** Run the test first and watch
   it fail for the reason the report gives.

## Done when

One of:

- a test fails without the fix and passes with it; or
- the report names the layer at fault and the evidence still missing.

## Stop and ask

- The next step needs a running container or a real RomM.
- Before posting to an issue or replying to a reporter. Nothing is posted
  without the user's sign-off.
