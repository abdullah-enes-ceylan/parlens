"""A question of an agent to the user, in a room.

Agents run without a window, one turn at a time, so nobody can answer them while they work. One that can't
decide ends its reply with a block of the form below. The page shows it with a button for each option, and a
click sends the words of the option to that agent, as a message of the user.

An agent can be misled by what it reads, so a question may be one that somebody else wants to have answered.
Therefore a button sends exactly the words that stand on it, only to the agent that asks, and never changes a
setting or a permission. Signs that nobody sees are refused.
"""

from __future__ import annotations

import re

MAX_QUESTION, MAX_OPTION, MAX_OPTIONS = 300, 100, 5
# Once, on an agent's first turn: its session remembers it.
QUESTION_RULE = """\
Ask the user only if you are really stuck on a choice that is theirs to make, and that the files can't answer: never for \
small details, and never to have something confirmed. Otherwise decide yourself and say so. To ask, end your reply with \
a code block that is marked `question`, as below, and nothing after it. The user gets a button for each option, but only \
if the lines with ``` are there too. One short question, 2 to 5 short options that make sense on their own:
```question
Which database should it be?
- Use SQLite
- Use PostgreSQL
```"""

_BLOCK = r"(?:^|\n)```%s[ \t]*\n((?:(?!```)[^\n]*\n)+)```\s*\Z"
# Printable for Python, but nobody sees them.
_UNSEEN = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0f\uffa0\U000e0100-\U000e01ef]")
_OPTION = re.compile(r"(?:[-*]|\d[.)])[ \t]+(.+)")


def visible(text: str) -> bool:
    """Whether the user sees every sign of it."""
    return text.isprintable() and not _UNSEEN.search(text)


def last_block(text: str, kind: str) -> tuple[str, str] | None:
    """(what is before it, what is in it) if the text ends with a code block that is marked `kind`."""
    text = text.replace("\r\n", "\n")
    found = re.search(_BLOCK % kind, text)
    # An odd number of fences before it: the text only shows something that has such a block.
    if not found or "```" in found[1] or len(re.findall(r"^[ ]{0,3}```", text[:found.start()], re.M)) % 2:
        return None
    return text[:found.start()], found[1]


def find_question(text: str) -> dict[str, object] | None:
    """{"text", "options"} if the reply ends with a question in exactly this form."""
    found = last_block(text, "question")
    lines = [line.strip() for line in found[1].split("\n") if line.strip()] if found else []
    if len(lines) < 3:
        return None
    question, *rest = lines
    options = [m[1].strip() for m in map(_OPTION.fullmatch, rest) if m]
    if (
        len(options) != len(rest) or not 2 <= len(options) <= MAX_OPTIONS or len(set(options)) != len(options)
        or _OPTION.fullmatch(question) or len(question) > MAX_QUESTION or any(len(o) > MAX_OPTION for o in options)
        or not all(visible(part) for part in (question, *options))
    ):
        return None
    return {"text": question, "options": options}
