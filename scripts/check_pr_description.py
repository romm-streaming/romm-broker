#!/usr/bin/env python3
"""Check that a pull request description has a filled "AI assistance" section.

CONTRIBUTING.md, "AI assistance", asks every pull request to say which AI tool helped and how
much, or "None". This script reads the description from the PR_BODY environment variable and
exits 1 when that section is missing or empty. It checks that the question was answered, not
whether the answer is true. Standard library only, so the workflow needs no install step.
"""

import os
import re
import sys
from typing import Optional

LABEL = "AI assistance"

OTHER_LABELS = ("description", "checklist")
"""The template's other bold labels, lower case: one of these under the label is not an answer."""

_FENCE = re.compile(r"[ \t]*(`{3,}|~{3,})")
_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
_LABEL_LINE = re.compile(
    r"\s*#{0,6}\s*[*_]{0,3}\s*" + re.escape(LABEL) + r"\s*[*_]{0,3}\s*(?::\s*[*_]{0,3}(.*))?",
    re.IGNORECASE,
)
_TASK_LINE = re.compile(r"\s*[-*+]\s+\[[ xX]\].*")
_HEADING_LINE = re.compile(r"\s*#{1,6}\s+\S.*")
_BOLD_LINE = re.compile(r"\s*(?:\*\*|__)(\S.*?)(?:\*\*|__)\s*:?\s*")


def _visible_text(body: str) -> str:
    """Drop fenced code blocks and HTML comments from a description.

    Args:
        body: The description, with line endings already normalised.

    Returns:
        What is left: the text a reader of the rendered description sees outside code.
    """
    kept: list[str] = []
    fence = ""
    for line in body.split("\n"):
        marker = _FENCE.match(line)
        if not fence:
            if marker:
                fence = marker.group(1)
            else:
                kept.append(line)
        elif marker and marker.group(1).startswith(fence) and not line.strip().strip(fence[0]):
            fence = ""
    return _COMMENT.sub("", "\n".join(kept))


def _is_bold_answer(text: str, answer: list[str], after: list[str]) -> bool:
    """Say whether a wholly bold line is the answer itself and not the next section's label.

    Args:
        text: The line's text inside its bold marks.
        answer: The answer lines collected so far.
        after: The lines that follow the bold line.

    Returns:
        True when nothing has been answered yet, the text is not one of the template's other
        labels, and the next line with text is a section line or there is none. A label is
        followed by its section's text; an answer typed in bold is not.
    """
    if "".join(answer).strip() or text.strip().rstrip(":").strip().lower() in OTHER_LABELS:
        return False
    following = next((line for line in after if line.strip()), None)
    return following is None or bool(_HEADING_LINE.fullmatch(following) or _BOLD_LINE.fullmatch(following))


def find_answer(body: Optional[str]) -> Optional[str]:
    """Find what the description says under its "AI assistance" label.

    The label is a line that reads "AI assistance" once heading marks and emphasis are removed,
    optionally followed by a colon and text. The answer runs to the next heading or wholly bold
    line. A wholly bold line that comes first under the label is the answer itself, unless it is
    one of the template's other labels or its own section's text follows it. Task-list items are
    not part of an answer.

    Args:
        body: The pull request description, or None when there is none.

    Returns:
        The answer text, stripped (empty when nothing follows the label), or None when the
        description has no label line.
    """
    if not body:
        return None
    lines = _visible_text(body.replace("\r\n", "\n").replace("\r", "\n")).split("\n")
    for index, line in enumerate(lines):
        match = _LABEL_LINE.fullmatch(line)
        if not match:
            continue
        answer = [match.group(1) or ""]
        rest = lines[index + 1 :]
        for position, following in enumerate(rest):
            if _HEADING_LINE.fullmatch(following):
                break
            bold = _BOLD_LINE.fullmatch(following)
            if bold and not _is_bold_answer(bold.group(1), answer, rest[position + 1 :]):
                break
            if not _TASK_LINE.fullmatch(following):
                answer.append(following)
        return "\n".join(answer).strip()
    return None


def is_filled(body: Optional[str]) -> bool:
    """Say whether the description answers the "AI assistance" question.

    Args:
        body: The pull request description, or None when there is none.

    Returns:
        True when a label line exists and at least one letter or digit follows it.
    """
    answer = find_answer(body)
    return answer is not None and any(character.isalnum() for character in answer)


def main() -> int:
    """Check the description in PR_BODY and report in the form GitHub Actions annotates.

    Returns:
        0 when the section is filled, 1 when it is not.
    """
    if is_filled(os.environ.get("PR_BODY")):
        print(f'The description has a filled "{LABEL}" section.')
        return 0
    print(f'::error title=Missing {LABEL} disclosure::The description has no filled "{LABEL}" section.')
    print(f'Add a line "**{LABEL}**" and under it say which AI tool helped and how much, or write "None".')
    print(f'The rule is in CONTRIBUTING.md, "{LABEL}".')
    print("Editing the description reruns this check by itself.")
    print('"Re-run jobs" replays the old description and fails again.')
    return 1


if __name__ == "__main__":
    sys.exit(main())
