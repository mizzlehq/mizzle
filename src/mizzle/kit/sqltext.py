"""Reading SQL text the way PostgreSQL's scanner does: quotes, dollar quotes, nested
comments. Studio splits the console's batch with it; ``reset`` finds transaction control in
hand-written migrations."""

from __future__ import annotations

import re
from collections.abc import Iterator
from string import ascii_lowercase, ascii_uppercase

# PostgreSQL's dolq_start / dolq_cont: any non-ASCII character counts as a letter.
_DOLLAR = re.compile(r"\$[A-Za-z_\x80-\U0010ffff][A-Za-z0-9_\x80-\U0010ffff]*\$|\$\$")
# A -- comment ends at either newline character, as in PostgreSQL's scanner.
_LINE_END = re.compile(r"[\r\n]")


def _skip_quoted(text: str, i: int, quote: str, *, escapes: bool = False) -> int:
    """The index just past the closing ``quote``.

    ``escapes`` is for an ``E'...'`` string, where a backslash quotes the next character
    (``E'it\'s'``); a plain ``'...'`` has no backslash escapes, so it must not be treated
    as one.
    """
    i += 1
    while i < len(text):
        ch = text[i]
        if escapes and ch == "\\":
            i += 2
            continue
        if ch == quote:
            if i + 1 < len(text) and text[i + 1] == quote:  # doubled: an escaped quote
                i += 2
                continue
            return i + 1
        i += 1
    return len(text)


def _skip_block_comment(text: str, i: int) -> int:
    """The index just past a ``/* ... */`` comment, nesting as PostgreSQL does."""
    depth, i = 1, i + 2
    while i < len(text) and depth:
        if text.startswith("/*", i):
            depth, i = depth + 1, i + 2
        elif text.startswith("*/", i):
            depth, i = depth - 1, i + 2
        else:
            i += 1
    return i


def _comment_end(text: str, i: int) -> int | None:
    """The index just past the comment starting at ``i``, or None if none starts there."""
    if text.startswith("--", i):
        end = _LINE_END.search(text, i)
        return len(text) if end is None else end.end()
    if text.startswith("/*", i):
        return _skip_block_comment(text, i)
    return None


def first_token(text: str) -> int:
    """The index of the first character that is neither whitespace nor inside a comment.

    PostgreSQL's comment rules (nested ``/* */``, ``--`` ending at ``\r`` or ``\n``) are the
    only ones that matter here: reading a comment differently from the server is how a
    ``COMMIT`` hid from the read-only check (B17).
    """
    i, n = 0, len(text)
    while i < n:
        if text[i].isspace():
            i += 1
        elif (end := _comment_end(text, i)) is not None:
            i = end
        else:
            return i
    return n


def _skip(text: str, i: int) -> int | None:
    """The index just past the quoted string, quoted identifier, dollar-quoted body or
    comment starting at ``i``, or None if none starts there."""
    ch = text[i]
    if ch in "'\"":
        # E'...' (also e'...') has backslash escapes; a bare '...' does not.
        escapes = ch == "'" and i > 0 and text[i - 1] in "Ee" and not _is_ident_char(text, i - 2)
        return _skip_quoted(text, i, ch, escapes=escapes)
    if ch == "$":
        # ``a$b$`` is one identifier: a dollar quote only starts where a name cannot continue.
        tag = None if _is_ident_char(text, i - 1) else _DOLLAR.match(text, i)
        if tag is None:
            return None
        close = text.find(tag.group(0), i + len(tag.group(0)))
        return len(text) if close == -1 else close + len(tag.group(0))
    return _comment_end(text, i)


def standalone_comments(text: str) -> Iterator[tuple[int, int]]:
    """Offsets of whole-line -- comments outside strings, identifiers and block comments."""
    i = 0
    while i < len(text):
        end = _skip(text, i)
        if end is None:
            i += 1
            continue
        if text.startswith("--", i):
            start = max(text.rfind("\n", 0, i), text.rfind("\r", 0, i)) + 1
            if not text[start:i].strip():
                yield start, end
        i = end


# Statements whose body holds semicolons outside any quotes (by the words before the name).
_WITH_BODY = re.compile(r"CREATE (?:OR REPLACE )?(FUNCTION|PROCEDURE|RULE)")


def _statement_ends(text: str) -> Iterator[int]:
    """Offsets of the semicolons that end a statement, as psql finds them: not one inside the
    ``BEGIN ATOMIC ... END`` body of a function, or the ``DO (a; b)`` of a rule. Words are
    read only outside quotes and comments (K3), and a ``CASE ... END`` inside the body does
    not close it (K2)."""
    words: list[str] = []  # the statement's first four, which name what it creates
    prev, body = "", ""  # the last word or character, and what _WITH_BODY found
    parens = 0
    depth: int | None = None  # CASE nesting inside a BEGIN ATOMIC body; None outside one
    i, n = 0, len(text)
    while i < n:
        if (end := _skip(text, i)) is not None:
            i = end
            continue
        ch = text[i]
        if not _is_ident_char(text, i):
            if ch == ";" and depth is None and not (parens and body == "RULE"):
                yield i
                words, body, parens = [], "", 0
            parens = max(0, parens + (ch == "(") - (ch == ")"))
            if not ch.isspace():
                prev = ch
            i += 1
            continue
        j = i
        while j < n and _is_ident_char(text, j):
            j += 1
        word = text[i:j].upper()
        if len(words) < 4:
            words.append(word)
            if (match := _WITH_BODY.fullmatch(" ".join(words))) is not None:
                body = match.group(1)
        if prev in ("AS", "."):  # a column label or name: "AS end", "t.case"
            pass
        elif depth is not None:
            if word == "CASE":
                depth += 1
            elif word == "END":
                depth = None if depth == 0 else depth - 1
        elif word == "ATOMIC" and prev == "BEGIN" and body and not parens:
            depth = 0
        prev, i = word, j


def split_statements(text: str) -> list[str]:
    """Split SQL on top-level semicolons, honouring single/double quotes, dollar-quoted
    bodies, ``BEGIN ATOMIC`` bodies and comments, so the console can run several statements
    in one go."""
    parts: list[str] = []
    start = 0
    for end in _statement_ends(text):
        parts.append(text[start:end])
        start = end + 1
    parts.append(text[start:])
    return [p.strip() for p in parts if first_token(p) < len(p)]


def _is_ident_char(text: str, index: int) -> bool:
    """Whether ``text[index]`` can continue an identifier (``ident_cont`` in PostgreSQL's
    scanner, where every non-ASCII character counts as a letter)."""
    if index < 0:
        return False
    char = text[index]
    return char.isalnum() or char in "_$" or ord(char) >= 0x80


# Statements that end or start a transaction. A migration runs inside one, so these in its
# SQL commit part of it, or (under ``reset``) everything reset did before them.
_TRANSACTION_CONTROL = re.compile(
    r"(?:BEGIN|START|COMMIT|END|ROLLBACK|ABORT|SAVEPOINT|RELEASE|PREPARE\s+TRANSACTION)\b",
    re.IGNORECASE,
)


def transaction_control(text: str) -> str | None:
    """The first transaction-control statement in ``text`` (``COMMIT``...), or None."""
    for statement in split_statements(text):
        if match := _TRANSACTION_CONTROL.match(statement, first_token(statement)):
            return match.group(0).upper()
    return None


# In UTF-8 databases PostgreSQL folds only ASCII A-Z in unquoted names.
_FOLD_NAME = str.maketrans(ascii_uppercase, ascii_lowercase)


def expression_tokens(text: str) -> Iterator[str]:
    """Names and punctuation for dependency checks. Keep identifiers quoted to
    distinguish keywords, and represent each literal by a single quote."""
    i = 0
    while i < len(text):
        ch = text[i]
        if (end := _skip(text, i)) is not None:
            if ch == '"':
                yield text[i:end]
            elif ch in "'$":
                yield "'"
            i = end
        elif ch in "Ee" and text.startswith("'", i + 1):
            # The E prefix belongs to an escape string, e.g. mood E'happy'.
            i += 1
        elif _is_ident_char(text, i):
            end = i + 1
            while end < len(text) and _is_ident_char(text, end):
                end += 1
            yield text[i:end].translate(_FOLD_NAME)
            i = end
        elif text.startswith("::", i):
            yield "::"
            i += 2
        else:
            if not ch.isspace():
                yield ch
            i += 1


def selects_star(text: str) -> bool:
    """Whether a query has a ``SELECT *`` or ``t.*``, which PostgreSQL expands to the columns
    of the moment when it creates a view. Not ``count(*)`` or a product."""
    tokens = ["", *expression_tokens(text), ""]
    for prev, token, after in zip(tokens, tokens[1:], tokens[2:], strict=False):
        if token == "table":  # TABLE t is SELECT * FROM t
            return True
        if token == "*" and (
            prev in ("select", "all", "distinct", ",", ".")
            or (prev == ")" and after in ("from", ","))  # DISTINCT ON (a) *
        ):
            return True
    return False


# Where a name is a relation: right after one of these, in a FROM list.
_BEFORE_RELATION = frozenset(("from", "join", ",", "(", "only", "lateral", "table"))
_AFTER_FROM = frozenset(
    "where group having window order limit offset fetch for union intersect except".split()  # noqa: SIM905
)


def relations(text: str) -> set[tuple[str | None, str]]:
    """``(schema, name)`` of the tables and views a query reads: names in a ``FROM`` list,
    not columns, aliases, functions or the query's own ``WITH`` names."""

    def name(token: str) -> str:
        return token[1:-1].replace('""', '"') if token.startswith('"') else token

    tokens = ["", *expression_tokens(text), "", "", ""]
    found: set[tuple[str | None, str]] = set()
    ctes: set[str] = set()
    modes = [""]  # per open bracket: "select", "from", "on" (a join's condition) or ""
    for i in range(1, len(tokens) - 3):
        prev, token, after = tokens[i - 1], tokens[i], tokens[i + 1]
        if prev in ("with", "recursive", ","):  # name AS (, name (a, b) AS (
            end = i + 1
            if after == "(" and ")" in tokens[end:]:
                end = tokens.index(")", end) + 1
            if tokens[end : end + 1] == ["as"] and tokens[end + 1] in ("(", "not", "materialized"):
                ctes.add(name(token))
        mode = modes[-1]
        if token == "(":
            modes.append("from" if mode == "from" and prev in _BEFORE_RELATION else "")
        elif token == ")":
            modes = modes[:-1] or [""]
        elif token == "select":
            modes[-1] = "select"
        elif (token == "from" and mode == "select" and prev != "distinct") or token == "table":
            modes[-1] = "from"
        elif mode in ("from", "on"):
            if token in _AFTER_FROM:
                modes[-1] = ""
            elif token in ("on", "using"):
                modes[-1] = "on"
            elif token in ("join", ","):
                modes[-1] = "from"
            elif mode == "from" and prev in _BEFORE_RELATION:
                if after == ".":
                    found.add((name(token), name(tokens[i + 2])))
                elif after != "(":
                    found.add((None, name(token)))
    return {(schema, n) for schema, n in found if schema is not None or n not in ctes}


# An array type as format_type() prints it, up to its [].
_NAME = r'(?:"(?:[^"]|"")+"|[\w$]+)'
_ARRAY_TYPE = re.compile(
    rf"::((?:{_NAME}\.)?{_NAME}(?: varying| precision)?(?:\(\d+(?:,-?\d+)?\))?"
    r"(?: with(?:out)? time zone)?)\[\]"
)


def _array_elements(text: str, i: int) -> tuple[list[str], int] | None:
    """The elements of the ``ARRAY[`` that opened just before ``i``, and the index past
    its ``]``."""
    elements, start, depth = list[str](), i, 0
    while i < len(text):
        if (end := _skip(text, i)) is not None:
            i = end
            continue
        ch = text[i]
        if ch in ",]" and depth == 0:
            elements.append(text[start:i].strip())
            start = i + 1
            if ch == "]":
                return elements, i + 1
        depth += (ch in "([") - (ch in ")]")
        i += 1
    return None


def spread_array_casts(text: str) -> str:
    """``(ARRAY[a, b])::text[]`` as ``ARRAY[(a)::text, (b)::text]``.

    PostgreSQL prints ``c IN ('a', 'b')`` on a varchar the first way, but reads that text as
    the second, and prints it so from then on: a pulled check, or one restored from a dump,
    never matched the text it came from. This is what its parser does with a cast on an
    ``ARRAY[]``, so both forms compare equal."""
    out: list[str] = []
    start = i = 0
    while i < len(text):
        if (end := _skip(text, i)) is not None:
            i = end
            continue
        # Not f(ARRAY[...])::text[]: there the cast is on what the function returns.
        array = (
            _array_elements(text, i + 7)
            if text.startswith("(ARRAY[", i) and (i == 0 or not re.match(r'[\w$"]', text[i - 1]))
            else None
        )
        if array is not None and text.startswith(")", array[1]):
            cast = _ARRAY_TYPE.match(text, array[1] + 1)
            if cast is not None:
                out += [text[start:i], _cast_elements(array[0], cast[1])]
                start = i = cast.end()
                continue
        i += 1
    return "".join([*out, text[start:]])


def _cast_elements(elements: list[str], sql_type: str) -> str:
    def one(element: str) -> str:
        inner = _array_elements(element, 6) if element.startswith("ARRAY[") else None
        if inner is not None and inner[1] == len(element):  # a dimension: cast its elements
            return _cast_elements(inner[0], sql_type)
        return f"({spread_array_casts(element)})::{sql_type}"

    return f"ARRAY[{', '.join(map(one, elements))}]"
