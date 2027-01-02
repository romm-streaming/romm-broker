"""Drift checks for the agent guide and the skills under .agents/.

The guide and the skills hold pointers, not rules. These tests resolve every pointer against
the files it names, so renaming a heading or moving a file fails here until the pointer follows.
"""

import json
import os
import re
import tomllib
from pathlib import Path
from typing import Optional

import pytest

REPO = Path(__file__).resolve().parent.parent
SKILLS = REPO / ".agents" / "skills"
BRIDGE = REPO / ".claude" / "skills"
GUIDE = REPO / "AGENTS.md"
CONTRIBUTING = REPO / "CONTRIBUTING.md"
TEMPLATE = REPO / ".github" / "PULL_REQUEST_TEMPLATE.md"
WORKFLOW = REPO / ".github" / "workflows" / "pr-description.yml"
SCRIPT = REPO / "scripts" / "check_pr_description.py"
GEMINI = REPO / ".gemini" / "settings.json"

LABEL = "AI assistance"
SKILL_HEADINGS = ["Read first", "Steps", "Done when", "Stop and ask"]
MAX_SKILL_LINES = 120
MAX_GUIDE_LINES = 100
MAX_DESCRIPTION = 1024
BAD_FIRST_CHARACTERS = "\"'[]{}>|*&!%@`"
EM_DASH = "\u2014"
RUFF_PIN_FILES = [
    "AGENTS.md",
    "CONTRIBUTING.md",
    "README.md",
    "docs/content/docs/developer/index.mdx",
    "docs/content/docs/container/dev-mode.mdx",
    ".github/workflows/ci.yml",
]
POINTER = re.compile(r"- `([^`]+)`(?: (#|table|job) (.+?))?(?: -- .*)?")
HEADING = re.compile(r"(#{1,4})\s+(.*)")
FENCE = re.compile(r"\s*(`{3,}|~{3,})")


def read(path: Path) -> str:
    """Return the text of a repo file, failing with its repo path if it is absent.

    Args:
        path: Absolute path inside the repo.

    Returns:
        The file's text.
    """
    assert path.is_file(), f"{path.relative_to(REPO)} is missing"
    return path.read_text(encoding="utf-8")


def visible_entries(directory: Path) -> list[Path]:
    """List a directory's entries in name order, skipping dot-named ones.

    Args:
        directory: The directory to list.

    Returns:
        Every entry whose name does not start with a dot.
    """
    assert directory.is_dir(), f"{directory} is missing"
    return sorted(entry for entry in directory.iterdir() if not entry.name.startswith("."))


def skill_names() -> list[str]:
    """Return the name of every skill directory, failing if there is none.

    Returns:
        The directory names under `.agents/skills/`, sorted.
    """
    entries = visible_entries(SKILLS)
    assert entries, ".agents/skills/ holds no skill"
    for entry in entries:
        assert entry.is_dir(), f".agents/skills/{entry.name} is not a skill directory"
    return [entry.name for entry in entries]


def classify(text: str) -> list[tuple[str, str]]:
    """Tag each line as "text", "fence" (an opening or closing marker) or "code".

    Args:
        text: Markdown or MDX source.

    Returns:
        One `(line, kind)` pair per line.
    """
    tagged: list[tuple[str, str]] = []
    fence = ""
    for line in text.splitlines():
        marker = FENCE.match(line)
        if not fence:
            if marker:
                fence = marker.group(1)
                tagged.append((line, "fence"))
            else:
                tagged.append((line, "text"))
        elif marker and marker.group(1).startswith(fence) and not line.strip().strip(fence[0]):
            fence = ""
            tagged.append((line, "fence"))
        else:
            tagged.append((line, "code"))
    return tagged


def headings(tagged: list[tuple[str, str]]) -> list[tuple[int, str]]:
    """Return the ATX headings outside fenced code, with backticks removed.

    Args:
        tagged: Lines as `classify` returns them.

    Returns:
        One `(level, text)` pair per heading, in order.
    """
    found: list[tuple[int, str]] = []
    for line, kind in tagged:
        match = HEADING.match(line) if kind == "text" else None
        if match:
            found.append((len(match.group(1)), match.group(2).replace("`", "").strip()))
    return found


def section(text: str, title: str) -> list[tuple[str, str]]:
    """Return the tagged lines under one heading, up to the next heading of its level or above.

    Args:
        text: Markdown or MDX source.
        title: The heading text, without `#` marks or backticks.

    Returns:
        The tagged lines of that section, without the heading line.
    """
    tagged = classify(text)
    start = -1
    level = 0
    for index, (line, kind) in enumerate(tagged):
        match = HEADING.match(line) if kind == "text" else None
        if not match:
            continue
        if start < 0:
            if match.group(2).replace("`", "").strip() == title:
                start = index + 1
                level = len(match.group(1))
        elif len(match.group(1)) <= level:
            return tagged[start:index]
    assert start >= 0, f"no heading {title!r}"
    return tagged[start:]


def code_blocks(tagged: list[tuple[str, str]]) -> list[list[str]]:
    """Group fenced code into blocks of stripped, non-blank lines.

    Args:
        tagged: Lines as `classify` returns them.

    Returns:
        One list of lines per fenced block, in order.
    """
    blocks: list[list[str]] = []
    current: Optional[list[str]] = None
    for line, kind in tagged:
        if kind == "fence":
            if current is None:
                current = []
            else:
                blocks.append(current)
                current = None
        elif kind == "code" and current is not None and line.strip():
            current.append(line.strip())
    return blocks


def table_cells(tagged: list[tuple[str, str]], column: int) -> list[str]:
    """Return one column of the first Markdown table in a section, without header rows.

    Args:
        tagged: Lines as `classify` returns them.
        column: Zero-based column index.

    Returns:
        The stripped cell text of each body row.
    """
    rows = [line.strip().strip("|").split("|") for line, kind in tagged if kind == "text" and "|" in line]
    body = [row for row in rows[1:] if not set("".join(row)) <= set("-: ")]
    return [row[column].strip() for row in body]


def frontmatter(name: str) -> tuple[dict[str, str], list[str]]:
    """Parse a skill's four-line frontmatter by hand.

    Args:
        name: The skill directory name.

    Returns:
        The two fields, and every line of the file.
    """
    where = f".agents/skills/{name}/SKILL.md"
    lines = read(SKILLS / name / "SKILL.md").splitlines()
    fenced = len(lines) >= 4 and lines[0] == "---" and lines[3] == "---"
    assert fenced, f"{where}: frontmatter is not four lines"
    fields: dict[str, str] = {}
    for line, key in zip(lines[1:3], ("name", "description")):
        assert line.startswith(f"{key}: "), f"{where}: expected a line starting '{key}: '"
        fields[key] = line[len(key) + 2 :]
    return fields, lines


def check_pointer(item: str) -> str:
    """Resolve one "Read first" item against the repo.

    Args:
        item: The list item as written, for example "- `README.md`".

    Returns:
        An empty string if the pointer resolves, else the reason it does not.
    """
    match = POINTER.fullmatch(item.strip())
    if not match:
        return "not one of the four pointer kinds"
    path, kind, rest = match.groups()
    target = REPO / path
    if not target.is_file():
        return f"{path} is not a file"
    if kind is None:
        return ""
    text = target.read_text(encoding="utf-8")
    rest = rest.strip()
    if kind == "#":
        if target.suffix not in (".md", ".mdx"):
            return f"{path} is not a Markdown file"
        want = rest.replace("`", "").strip()
        count = [title for _, title in headings(classify(text))].count(want)
        return "" if count == 1 else f"{path} has {count} headings {want!r}, need exactly 1"
    if kind == "table":
        node: object = tomllib.loads(text)
        for key in rest.split("."):
            if not isinstance(node, dict) or key not in node:
                return f"{path} has no table {rest}"
            node = node[key]
        return "" if isinstance(node, dict) else f"{path}: {rest} is not a table"
    lines = text.splitlines()
    if "jobs:" not in lines:
        return f"{path} has no jobs"
    return "" if f"  {rest}:" in lines[lines.index("jobs:") + 1 :] else f"{path} has no job {rest}"


def link_target(entry: Path) -> Optional[str]:
    """Read where a `.claude/skills/` entry points.

    A checkout without symlink support holds the link as a plain file whose content is the target.

    Args:
        entry: One entry of `.claude/skills/`.

    Returns:
        The link target, or None when the entry is neither a symlink nor a plain file.
    """
    if entry.is_symlink():
        return os.readlink(entry)
    if entry.is_file():
        return entry.read_text(encoding="utf-8").strip()
    return None


def agent_files() -> list[Path]:
    """Return the guide and every file under `.agents/`.

    Returns:
        The paths, guide first.
    """
    assert (REPO / ".agents").is_dir(), ".agents/ is missing"
    return [GUIDE] + sorted(path for path in (REPO / ".agents").rglob("*") if path.is_file())


def test_classify_skips_fenced_code() -> None:
    """A shell comment inside a fence is not a heading, and a longer fence is not closed by a shorter one."""
    text = "# real\n```bash\n# not a heading\n```\n~~~~\n## nor this\n~~~\n~~~~\n### `ticked` name\n"
    assert headings(classify(text)) == [(1, "real"), (3, "ticked name")]


def test_section_stops_at_the_next_heading_of_its_level() -> None:
    """A section keeps its subsections and its code, and ends at a sibling heading."""
    text = "## A\none\n### A1\n```\n## fake\nrun\n```\n## B\ntwo\n"
    assert code_blocks(section(text, "A")) == [["## fake", "run"]]
    assert [line for line, _ in section(text, "B")] == ["two"]


@pytest.mark.parametrize(
    ("item", "resolves"),
    [
        ("- `README.md`", True),
        ("- `CONTRIBUTING.md` # Security invariants -- the router rule", True),
        ("- `pyproject.toml` table tool.ruff.lint", True),
        ("- `.github/workflows/ci.yml` job image-lint", True),
        ("- `CONTRIBUTING.md` # No such heading", False),
        ("- `pyproject.toml` table tool.nothing", False),
        ("- `.github/workflows/ci.yml` job nothing", False),
        ("- `missing.md`", False),
        ("- `pyproject.toml` # Security invariants", False),
        ("- see CONTRIBUTING.md", False),
        ("- [CONTRIBUTING](CONTRIBUTING.md)", False),
    ],
)
def test_pointer_kinds(item: str, resolves: bool) -> None:
    """Each of the four pointer kinds resolves against today's repo, and anything else is refused."""
    assert (check_pointer(item) == "") is resolves, check_pointer(item)


def test_visible_entries_skips_dot_names(tmp_path: Path) -> None:
    """A Finder or editor file beside the skills does not count as an entry."""
    (tmp_path / ".DS_Store").write_text("", encoding="utf-8")
    (tmp_path / "broker-x").mkdir()
    assert [entry.name for entry in visible_entries(tmp_path)] == ["broker-x"]


def test_link_target_rejects_a_real_directory(tmp_path: Path) -> None:
    """A link and its plain-file form both read as the target; a copied skill directory does not."""
    (tmp_path / "copied").mkdir()
    (tmp_path / "plain").write_text("../../.agents/skills/plain\n", encoding="utf-8")
    (tmp_path / "linked").symlink_to("../../.agents/skills/linked")
    assert link_target(tmp_path / "copied") is None
    assert link_target(tmp_path / "plain") == "../../.agents/skills/plain"
    assert link_target(tmp_path / "linked") == "../../.agents/skills/linked"


def test_skill_shape() -> None:
    """Every skill has the fixed frontmatter, the four headings in order and at most 120 lines."""
    for name in skill_names():
        where = f".agents/skills/{name}/SKILL.md"
        fields, lines = frontmatter(name)
        description = fields["description"]
        assert fields["name"] == name, f"{where}: name is {fields['name']!r}"
        assert re.fullmatch(r"broker-[a-z0-9]+(-[a-z0-9]+)*", name), f"{where}: bad skill name"
        assert 0 < len(description) <= MAX_DESCRIPTION, f"{where}: description is too long"
        assert ": " not in description and " #" not in description, f"{where}: description is not plain YAML"
        assert description[0] not in BAD_FIRST_CHARACTERS, f"{where}: description has a bad first character"
        assert len(lines) <= MAX_SKILL_LINES, f"{where}: {len(lines)} lines, cap is {MAX_SKILL_LINES}"
        found = headings(classify("\n".join(lines[4:])))
        assert [title for level, title in found if level == 2] == SKILL_HEADINGS, f"{where}: wrong headings"
        assert not [title for level, title in found if level == 1], f"{where}: has a # heading"


def test_read_first_pointers_resolve() -> None:
    """Every "Read first" item in every skill is a pointer that resolves."""
    problems: list[str] = []
    for name in skill_names():
        where = f".agents/skills/{name}/SKILL.md"
        text = read(SKILLS / name / "SKILL.md")
        items = [(line, kind) for line, kind in section(text, "Read first") if line.strip()]
        assert items, f"{where}: empty Read first"
        for line, kind in items:
            reason = check_pointer(line) if kind == "text" else "code is not a pointer"
            if reason:
                problems.append(f"{where}: Read first item ({line.strip()}): {reason}")
    assert not problems, "\n".join(problems)


def test_guide_tables_resolve() -> None:
    """The paths in the guide's stack table and skill table exist."""
    guide = read(GUIDE)
    cells = table_cells(section(guide, "The stack at a glance"), 0) + table_cells(section(guide, "Skills"), 2)
    assert cells, "AGENTS.md tables are empty"
    for cell in cells:
        assert re.fullmatch(r"`[^`]+`", cell), f"AGENTS.md table cell {cell!r} is not one backticked path"
        assert (REPO / cell.strip("`")).exists(), f"AGENTS.md names {cell}, which does not exist"


def test_guide_lists_every_skill() -> None:
    """The skill table in the guide lists exactly the skill directories."""
    listed = [cell.strip("`") for cell in table_cells(section(read(GUIDE), "Skills"), 0)]
    assert sorted(listed) == skill_names()
    paths = [cell.strip("`") for cell in table_cells(section(read(GUIDE), "Skills"), 2)]
    assert paths == [f".agents/skills/{name}/SKILL.md" for name in listed]


def test_gate_block_matches_contributing() -> None:
    """The guide carries the gate block of CONTRIBUTING.md line for line."""
    gates = code_blocks(section(read(CONTRIBUTING), "Before you open a PR"))[0]
    assert gates in code_blocks(classify(read(GUIDE))), f"AGENTS.md has no fenced block equal to: {gates}"


def test_one_ruff_pin() -> None:
    """Every file that pins ruff pins the same version, and each listed file has a pin."""
    pins: dict[str, set[str]] = {}
    for name in RUFF_PIN_FILES:
        pins[name] = set(re.findall(r"ruff==([0-9][0-9A-Za-z.]*)", read(REPO / name)))
        assert pins[name], f"{name} has no ruff== pin"
    assert len(set().union(*pins.values())) == 1, f"ruff pins differ: {pins}"


def test_root_shape() -> None:
    """CLAUDE.md is the one-line import and the guide stays short."""
    assert read(REPO / "CLAUDE.md") == "@AGENTS.md\n"
    assert len(read(GUIDE).splitlines()) <= MAX_GUIDE_LINES


def test_claude_bridge() -> None:
    """`.claude/skills/` holds one relative link per skill and nothing else."""
    entries = visible_entries(BRIDGE)
    assert [entry.name for entry in entries] == skill_names()
    for entry in entries:
        want = f"../../.agents/skills/{entry.name}"
        assert link_target(entry) == want, f".claude/skills/{entry.name} does not link to {want}"


def test_no_em_dashes() -> None:
    """The guide, .agents/, CLAUDE.md, the template, the workflow and the script hold no em-dash."""
    for path in agent_files() + [REPO / "CLAUDE.md", TEMPLATE, WORKFLOW, SCRIPT]:
        assert EM_DASH not in read(path), f"{path.relative_to(REPO)} contains an em-dash"


def test_skill_names_resolve() -> None:
    """Every backticked broker- name in the guide and under .agents/ is a skill directory."""
    names = skill_names()
    for path in agent_files():
        for found in re.findall(r"`(broker-[a-z0-9-]+)`", read(path)):
            assert found in names, f"{path.relative_to(REPO)} names `{found}`, which is not a skill"


def test_disclosure_label_agrees() -> None:
    """The label is the same in CONTRIBUTING.md, the template, the script, the workflow and the guide."""
    assert (2, LABEL) in headings(classify(read(CONTRIBUTING))), f"CONTRIBUTING.md has no '## {LABEL}'"
    assert f"**{LABEL}**" in read(TEMPLATE).splitlines(), f"the template has no '**{LABEL}**' line"
    assert f'LABEL = "{LABEL}"' in read(SCRIPT).splitlines(), "the script's LABEL differs"
    workflow = read(WORKFLOW)
    assert LABEL in workflow and "scripts/check_pr_description.py" in workflow
    assert f"`CONTRIBUTING.md` # {LABEL}" in read(GUIDE), "AGENTS.md does not point at the rule"


def test_single_pr_template() -> None:
    """Only the uppercase pull request template lives under `.github/`."""
    matches = [
        path.name for path in (REPO / ".github").iterdir() if path.name.lower() == "pull_request_template.md"
    ]
    assert matches == ["PULL_REQUEST_TEMPLATE.md"]


def test_gemini_setting() -> None:
    """If the Gemini settings file is tracked, it points the CLI at AGENTS.md."""
    if not GEMINI.exists():
        pytest.skip(".gemini/settings.json is absent; .agents/README.md covers setting it by hand")
    assert json.loads(read(GEMINI))["context"]["fileName"] == "AGENTS.md"
