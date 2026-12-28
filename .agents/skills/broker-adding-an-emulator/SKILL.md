---
name: broker-adding-an-emulator
description: Adding an emulator launcher to the broker, or extending one. Use when creating a module under webstation_broker/emulators/, adding save states, save imports or a platform to an existing launcher, or registering a launcher. Covers the five steps in order, which existing launcher to copy for which shape, the files a complete change touches across the tree, and what cannot be learned without a running container. Trigger on any change under webstation_broker/emulators/.
---

A launcher is one module, but a finished change reaches into the tests, the
image and three docs pages. The walkthrough has the rules; this skill keeps
the order and the full list of files in view.

## Read first

- `docs/content/docs/developer/adding-an-emulator.mdx`
- `docs/content/docs/developer/architecture.mdx` # The emulator contract
- `docs/content/docs/developer/architecture.mdx` # Save data flow
- `CONTRIBUTING.md` # Adding an emulator
- `CONTRIBUTING.md` # Security invariants

## Steps

Follow the walkthrough's five steps by heading. Do not start one before the
one above it is settled.

1. **Decide what the emulator can do.** Answer every bullet under that
   heading in writing before any code. An answer you cannot get from the
   emulator's documentation or source is a question for the user, not a
   guess: see "Stop and ask".
2. **Write the launcher.** Pick the nearest existing launcher from the
   table below and read it whole first. Extending a launcher: read its
   module docstring, which records why it is driven the way it is.
3. **Register it.**
4. **Test it.** Open the test module of the launcher you copied from and
   keep its shape. Run the lint gate after the first test, as
   `broker-house-rules` says.
5. **Update the image and the docs.** The image half goes through
   `broker-changing-the-image`, the docs half through
   `broker-updating-the-docs`.

Which launcher to copy:

| Shape | Start from |
| --- | --- |
| Driven over a socket | `webstation_broker/emulators/pcsx2.py` |
| Driven by hotkeys against its window | `webstation_broker/emulators/ppsspp.py` |
| A frontend that loads cores | `webstation_broker/emulators/retroarch.py` |
| A package that is installed before it boots | `webstation_broker/emulators/rpcs3.py` |
| Flags and config only, no save states | `webstation_broker/emulators/xenia.py` |
| No rom and no save data | `webstation_broker/emulators/desktop.py` |

## Done when

Every file a complete launcher touches is in the diff, or the user knows
which one is not and why:

- the module under `webstation_broker/emulators/`
- its registration
- `tests/test_<name>.py`
- the image change, and a smoke check where "Update the image and the
  docs" calls for one
- each docs page that step names

And the four gates in `AGENTS.md` pass.

## Stop and ask

- Anything that needs the emulator running: window titles and classes,
  hotkey timing, where saves really land, what it does on SIGTERM.
- A save subtree you cannot keep tight.
- The emulator's argument parser does not behave the way "Write the
  launcher" expects.
