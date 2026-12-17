"""Checks on scripts/check_pr_description.py: what counts as a filled "AI assistance" section."""

import importlib.util
import re
import types
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent

TEMPLATE = (
    "**Description**\n\n"
    "<!-- What changed and why. -->\n\n"
    "**AI assistance**\n\n"
    "<!-- Required. Which tool, and how much of the work it did, as a plain\n"
    'sentence. Write "None" if no AI was used. -->\n\n'
    "**Checklist**\n\n"
    "- [ ] The gates pass locally\n"
)


@pytest.fixture(scope="module")
def check() -> types.ModuleType:
    """Load scripts/check_pr_description.py as a module.

    Returns:
        The loaded module.
    """
    path = _ROOT / "scripts" / "check_pr_description.py"
    spec = importlib.util.spec_from_file_location("check_pr_description", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _answered(answer: str) -> str:
    """Return the template with an answer typed under the label, the comment left in.

    Args:
        answer: The text a contributor wrote.

    Returns:
        A pull request body.
    """
    return TEMPLATE.replace("**Checklist**", f"{answer}\n\n**Checklist**")


def test_untouched_template_is_not_filled(check: types.ModuleType) -> None:
    """The template as GitHub pre-fills it has a label and no answer."""
    assert check.find_answer(TEMPLATE) == ""
    assert check.is_filled(TEMPLATE) is False


def test_answer_below_a_kept_comment_counts(check: types.ModuleType) -> None:
    """An answer typed under the template's comment is found, and the checklist is not part of it."""
    body = _answered("Claude Code wrote the tests. I reviewed the diff.")
    assert check.find_answer(body) == "Claude Code wrote the tests. I reviewed the diff."
    assert check.is_filled(body) is True


def test_none_counts(check: types.ModuleType) -> None:
    """Writing "None" answers the question."""
    assert check.is_filled(_answered("None")) is True


def test_crlf_body_is_read(check: types.ModuleType) -> None:
    """A body from the web form, with carriage returns, reads the same as one without."""
    assert check.is_filled(_answered("None").replace("\n", "\r\n")) is True
    assert check.is_filled(TEMPLATE.replace("\n", "\r\n")) is False


def test_label_inside_a_code_block_is_ignored(check: types.ModuleType) -> None:
    """A description that quotes the template in a fence has not answered it."""
    quoted = "**Description**\n\nAdds the template:\n\n```markdown\n**AI assistance**\n\nNone\n```\n"
    assert check.find_answer(quoted) is None
    assert check.is_filled(quoted) is False
    assert check.is_filled(quoted + "\n**AI assistance**\n\nNone\n") is True


@pytest.mark.parametrize(
    "body",
    [
        "AI assistance: None",
        "ai assistance: none",
        "**AI assistance:** Claude Code wrote the code.",
        "**AI assistance**: Claude Code wrote the code.",
        "## AI assistance\n\nNone",
        "### **AI assistance**\nCopilot completed two functions.",
        "Fixes #12.\n\nAI assistance: I asked ChatGPT how the save flow works and wrote the change myself.",
    ],
)
def test_label_forms_that_count(check: types.ModuleType, body: str) -> None:
    """The bold label, a heading and the one-line form are all accepted, in any case."""
    assert check.is_filled(body) is True


@pytest.mark.parametrize(
    "body",
    [
        "",
        "Fixes #12.",
        "AI assistance was not used in this change.",
        "**AI assistance**",
        "**AI assistance**\n\n<!-- None -->",
        "**AI assistance**\n\n<!-- never closed\nNone",
        "**AI assistance**\n\n---\n\n**Checklist**\n\n- [x] done",
        "## AI assistance\n\n## Checklist\n\nNone",
        "AI assistance:",
    ],
)
def test_bodies_that_do_not_count(check: types.ModuleType, body: str) -> None:
    """No label, a label with nothing under it, or an answer only inside a comment is not filled."""
    assert check.is_filled(body) is False


def test_missing_body_is_not_filled(check: types.ModuleType) -> None:
    """A pull request with no description at all has no answer."""
    assert check.find_answer(None) is None
    assert check.is_filled(None) is False


def test_main_fails_without_a_body(
    check: types.ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unset PR_BODY exits 1 with the annotation and the hint that an edit reruns the check."""
    monkeypatch.delenv("PR_BODY", raising=False)
    assert check.main() == 1
    out = capsys.readouterr().out
    assert out.startswith("::error title=Missing AI assistance disclosure::")
    assert "CONTRIBUTING.md" in out and "Editing the description" in out


def test_main_passes_a_filled_body(check: types.ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    """A filled PR_BODY exits 0."""
    monkeypatch.setenv("PR_BODY", _answered("None"))
    assert check.main() == 0


def test_the_committed_template_is_not_filled(check: types.ModuleType) -> None:
    """The real template fails as pre-filled and passes once "None" is typed under its label."""
    template = (_ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md").read_text(encoding="utf-8")
    assert check.find_answer(template) == ""
    assert check.is_filled(template.replace("**Checklist**", "None\n\n**Checklist**")) is True


def test_the_examples_in_contributing_pass(check: types.ModuleType) -> None:
    """Each example disclosure quoted in CONTRIBUTING.md is accepted when it is the whole description."""
    text = (_ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    examples = [" ".join(found.split()) for found in re.findall(r'"(AI assistance: [^"]+)"', text)]
    assert len(examples) == 2
    for example in examples:
        assert check.is_filled(example) is True


@pytest.mark.parametrize("answer", ["**None**", "__None__", "**Claude Code wrote the tests.**"])
def test_a_wholly_bold_answer_counts(check: types.ModuleType, answer: str) -> None:
    """An answer typed in bold is an answer, not the start of the next section."""
    body = f"**Description**\n\nx\n\n**AI assistance**\n\n{answer}\n\n**Checklist**\n\n- [x] a\n"
    assert check.is_filled(body)


def test_every_other_template_label_ends_the_section(check: types.ModuleType) -> None:
    """Each bold label in the committed template, bar the AI one, is known to the script."""
    template = (_ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md").read_text(encoding="utf-8")
    labels = {label.lower() for label in re.findall(r"^\*\*(.+?)\*\*\s*$", template, re.MULTILINE)}
    assert labels - {check.LABEL.lower()} == set(check.OTHER_LABELS)


@pytest.mark.parametrize(
    "rest",
    [
        "**Testing**\n\nran pytest\n",
        "**Checklist:**\n\n- [x] The gates pass locally\n",
        "**Check list**\n\n- [ ] The gates pass locally\n",
        "- [ ] The gates pass locally\n- [x] Tests travel with the change\n",
    ],
)
def test_an_empty_section_is_not_filled_by_what_follows(check: types.ModuleType, rest: str) -> None:
    """Another section's label, or a bare checklist, under the label is not an answer."""
    assert not check.is_filled(f"**Description**\n\nx\n\n**AI assistance**\n\n{rest}")
