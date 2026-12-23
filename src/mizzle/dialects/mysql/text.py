"""Reading SQL text as MySQL does: quotes, comments, statements."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterator, Mapping

from mizzle.dialects.mysql.types import quoted

_ESCAPES = {"0": "\0", "b": "\b", "n": "\n", "r": "\r", "t": "\t", "Z": "\x1a"}
_WORD = re.compile(r"[\w$]+")
_ROUTINE = re.compile(
    r"CREATE\s+(OR\s+REPLACE\s+)?(DEFINER\s*=\s*\S+\s+)?(AGGREGATE\s+)?"
    r"(TRIGGER|PROCEDURE|FUNCTION|EVENT)\b",
    re.IGNORECASE,
)
_CONTROL = re.compile(
    r"(START\s+TRANSACTION|BEGIN|COMMIT|ROLLBACK|SAVEPOINT|RELEASE\s+SAVEPOINT|XA|"
    r"(UN)?LOCK\s+TABLES?|SET\s+(SESSION\s+|@@(SESSION\.)?)?AUTOCOMMIT)\b",
    re.IGNORECASE,
)


def _comment_end(text: str, i: int) -> int | None:
    # MySQL takes -- as a comment only before a space or the end of the line.
    if text[i] == "#" or (text.startswith("--", i) and not text[i + 2 : i + 3].strip()):
        end = text.find("\n", i)
        return len(text) if end < 0 else end + 1
    if text.startswith("/*", i):
        end = text.find("*/", i + 2)
        return len(text) if end < 0 else end + 2
    return None


def skip(text: str, i: int) -> int | None:
    """The index after the string, quoted name or comment that starts at ``i``, else None."""
    quote = text[i]
    if quote not in "'\"`":
        return _comment_end(text, i)
    i += 1
    while i < len(text):
        if text[i] == "\\" and quote != "`":
            i += 2
        elif text[i] != quote:
            i += 1
        elif text.startswith(quote, i + 1):
            i += 2
        else:
            return i + 1
    return len(text)


def tokens(text: str) -> Iterator[str]:
    """Strings, quoted names, words, and ``(...)`` as a whole; without spaces and comments."""
    i = 0
    while i < len(text):
        start = i
        if (end := _comment_end(text, i)) is not None:
            i = end
            continue
        if (end := skip(text, i)) is not None:
            i = end
        elif text[i] == "(":
            i = group_end(text, i)
        elif match := _WORD.match(text, i):
            i = match.end()
        else:
            i += 1
            if text[start].isspace():
                continue
        yield text[start:i]


def group_end(text: str, i: int) -> int:
    """The index after the ``)`` that closes the ``(`` at ``i``."""
    depth = 0
    while i < len(text):
        if (end := skip(text, i)) is not None:
            i = end
            continue
        depth += (text[i] == "(") - (text[i] == ")")
        i += 1
        if not depth:
            break
    return i


def split(text: str, separator: str) -> list[str]:
    """``text`` cut at each ``separator`` outside of quotes, comments and parentheses."""
    parts: list[str] = []
    start = i = 0
    while i < len(text):
        if (end := skip(text, i)) is not None:
            i = end
        elif text[i] == "(":
            i = group_end(text, i)
        else:
            if text[i] == separator:
                parts.append(text[start:i])
                start = i + 1
            i += 1
    return [*parts, text[start:]]


def unquote(text: str) -> str:
    """The value of a string literal, or the name in backticks."""
    quote, body = text[0], text[1:-1]
    body = body.replace(quote * 2, quote)
    if quote == "`":
        return body
    # \% and \_ keep their backslash.
    return re.sub(
        r"\\(.)",
        lambda m: m[0] if m[1] in "%_" else _ESCAPES.get(m[1], m[1]),
        text[1:-1].replace("''", "\\'") if quote == "'" else text[1:-1].replace('""', '\\"'),
        flags=re.DOTALL,
    )


def names(group: str) -> list[str]:
    """The names in ``(`a`, `b`)``."""
    return [unquote(part.strip()) for part in split(group[1:-1], ",")]


def rewrite(text: str, renames: Mapping[str, str] | None = None, *, literals: bool = False) -> str:
    """``text`` with columns renamed; and with ``literals``, its strings in one spelling:
    MySQL prints ``_utf8mb4'it\\'s'`` for ``'it''s'``."""
    out: list[str] = []
    i = 0
    while i < len(text):
        start = i
        if (end := skip(text, i)) is not None:
            piece, i = text[i:end], end
            if piece[0] == "`" and renames and (new := renames.get(unquote(piece))):
                piece = "`" + new.replace("`", "``") + "`"
            elif literals and piece[0] == "'":
                value = unquote(piece)
                word = re.search(r"_(\w+)$", out[-1]) if out else None
                if word and (word[1] == "utf8mb4" or (value.isascii() and word[1] != "binary")):
                    out[-1] = out[-1][: word.start()]
                if "\0" not in value:
                    piece = quoted(value)
            out.append(piece)
        elif match := _WORD.match(text, i):
            i = match.end()
            out.append((renames or {}).get(match[0], match[0]))
        else:
            i += 1
            out.append(text[start:i])
    return "".join(out)


def one_form(text: str) -> str:
    """An expression as it compares: without parentheses around it."""
    text = rewrite(text.strip(), literals=True)
    while text.startswith("(") and group_end(text, 0) == len(text):
        text = text[1:-1].strip()
    return text


def mentions(text: str | None, columns: Collection[str]) -> bool:
    """Whether an expression may use one of ``columns``."""
    wanted = {c.lower() for c in columns}

    def used(part: str) -> bool:
        for token in tokens(part):
            if token[0] == "(":
                if used(token[1:-1]):
                    return True
            elif token[0] not in "'\"":
                name = unquote(token) if token[0] == "`" else token
                if name.lower() in wanted:
                    return True
        return False

    return bool(text and wanted) and used(text or "")


_VARIABLE = re.compile(r"@(?:([\w.$]+)|(`(?:[^`]|``)+`))")


def user_variables(text: str) -> Iterator[str]:
    """The names of the user variables (``@name``) in ``text``."""
    i = 0
    while i < len(text):
        if (end := skip(text, i)) is not None:
            i = end
        elif text[i] != "@":
            i += 1
        elif text.startswith("@@", i):
            i += 2
        else:  # not the @ of an account: user@host
            own = i == 0 or not re.match(r"[\w$'\"`]", text[i - 1])
            match = _VARIABLE.match(text, i)
            if own and match:
                yield (match[1] or unquote(match[2])).lower()
            i = match.end() if match else i + 1


# -- migration files ---------------------------------------------------------------------


def first_token(text: str) -> int:
    i = 0
    while i < len(text):
        if text[i].isspace():
            i += 1
        # MySQL runs what is in /*! ... */.
        elif text.startswith("/*!", i) or (end := _comment_end(text, i)) is None:
            break
        else:
            i = end
    return i


def split_sql(text: str) -> list[str]:
    """The statements in ``text``. A trigger or routine goes on to the end of the text: its
    body has semicolons too."""
    statements: list[str] = []
    start = i = 0
    while i < len(text):
        if start == i and _ROUTINE.match(text, first := i + first_token(text[i:])):
            body = text[first:].rstrip()
            return [*statements, text[start:first] + body.removesuffix(";")]
        if (end := skip(text, i)) is not None:
            i = end
            continue
        i += 1
        if text[i - 1] == ";":
            statements.append(text[start : i - 1])
            start = i
    statements.append(text[start:])
    return [s.strip() for s in statements if first_token(s) < len(s)]


def standalone_comments(text: str) -> Iterator[tuple[int, int]]:
    """Offsets of the ``--`` comments that have a line of their own."""
    i = 0
    while i < len(text):
        end = skip(text, i)
        if end is None:
            i += 1
            continue
        if text.startswith("--", i) and not text[text.rfind("\n", 0, i) + 1 : i].strip():
            yield i, end
        i = end


def transaction_control(statement: str) -> str | None:
    match = _CONTROL.match(statement, first_token(statement))
    return " ".join(match[0].upper().split()) if match else None
