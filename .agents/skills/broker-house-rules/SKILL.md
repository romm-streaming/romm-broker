---
name: broker-house-rules
description: Code, test, comment, docstring and log-line conventions for the broker's Python. Use when writing or editing anything under webstation_broker/ or tests/, adding a test, a setting or a log line, or fixing a ruff D or ANN failure. Covers which CONTRIBUTING.md section governs which kind of edit, running ruff early because the docstring and type-hint rules fail CI, and where the test conventions are. Trigger on any change under webstation_broker/ or tests/.
---

The rules are in `CONTRIBUTING.md`. This skill says which section applies to
the edit in front of you and when to check your work against it.

## Read first

- `CONTRIBUTING.md` # Docstrings and type hints
- `CONTRIBUTING.md` # Comments
- `CONTRIBUTING.md` # Logging
- `CONTRIBUTING.md` # Configuration and secrets
- `CONTRIBUTING.md` # Tests
- `CONTRIBUTING.md` # Security invariants
- `pyproject.toml` table tool.ruff.lint -- the rule sets CI enforces and the one exemption
- `docs/content/docs/developer/index.mdx` # Conventions

## Steps

1. Match the edit to its section and read that section before typing:

   | The edit | Section |
   | --- | --- |
   | A module, class, function or signature | Docstrings and type hints |
   | A comment | Comments |
   | A log line, or an `except` block | Logging |
   | A setting, an environment variable, a credential | Configuration and secrets |
   | A test | Tests |
   | Anything that touches a path, a subprocess or a route | Security invariants |

2. Before writing a test, open the test module beside it and read two or
   three of its tests.
3. Run the lint gate from the command block in `AGENTS.md` after the first
   function you write, not at the end. The `D` and `ANN` rule sets fail CI,
   and a mistake repeated across a file is cheaper to find once.
4. Run the test module you touched.

## Done when

- The lint gate passes.
- The test module you touched passes.

## Stop and ask

- Two sources disagree on a rule. `CONTRIBUTING.md` wins; report the other
  one so it gets fixed.
- The change seems to need a `noqa` or a new lint exemption.
