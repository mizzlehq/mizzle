"""Reading SQL text the way PostgreSQL's scanner does: quotes, dollar quotes, nested
comments. Studio splits the console's batch with it; ``reset`` finds transaction control in
hand-written migrations."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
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


def _statement_ends(text: str, start: int = 0, bodies: bool = True) -> Iterator[int]:
    """Offsets of the semicolons that end a statement, as psql finds them: not one inside the
    ``BEGIN ATOMIC ... END`` body of a function, or the ``DO (a; b)`` of a rule. Words are
    read only outside quotes and comments (K3). Each statement in a body ends in a semicolon,
    so the END that closes it follows one: any other is a name or ends a CASE."""
    words: list[str] = []  # the statement's first four, which name what it creates
    prev, body = "", ""  # the last word or character, and what _WITH_BODY found
    parens = 0
    opened: int | None = None  # where the BEGIN ATOMIC body starts; None outside one
    i, n = start, len(text)
    while i < n:
        if (end := _skip(text, i)) is not None:
            if _comment_end(text, i) is None:
                prev = text[i]
            i = end
            continue
        ch = text[i]
        if not _is_ident_char(text, i):
            if ch == ";" and opened is None and not (parens and body == "RULE"):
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
        if opened is not None:
            if word == "END" and prev in (";", "ATOMIC"):
                opened = None
        elif bodies and word == "ATOMIC" and prev == "BEGIN" and body and not parens:
            opened = j
        prev, i = word, j
    if opened is not None:
        # No end found: better to split too much than to miss a COMMIT after the body.
        yield from _statement_ends(text, opened, bodies=False)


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


def rename_table(text: str, schema: str, table: str, name: str) -> str:
    """``lower(public.t.a || t.b)`` -> ``lower("name".a || "name".b)``: the columns of
    ``table`` as those of ``name``."""

    def one(name: str) -> str:
        quoted = '"' + name.replace('"', '""') + '"'
        if not re.fullmatch(r"[a-z_][a-z0-9_$]*", name):
            return re.escape(quoted)
        return rf"(?:{re.escape(quoted)}|(?i:{re.escape(name)})(?![\w$]))"

    named = re.compile(rf"(?:{one(schema)}\s*\.\s*)?{one(table)}(?=\s*\.)")
    out: list[str] = []
    i = 0
    while i < len(text):
        starts = not _is_ident_char(text, i - 1) and not text[:i].rstrip().endswith(".")
        if starts and (m := named.match(text, i)) is not None:
            out.append('"' + name.replace('"', '""') + '"')
            i = m.end()
            continue
        end = _skip(text, i) or i + 1
        out.append(text[i:end])
        i = end
    return "".join(out)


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


@dataclass
class _Scope:
    """What one bracket of a query holds: its WITH names, and where it is being read."""

    mode: str = ""  # "with", "select", "from", "on" (a join's condition) or ""
    cte: str | None = None  # the WITH name this bracket is the query of
    names: set[str] = field(default_factory=set[str])  # WITH names whose query is read
    recursive: bool = False  # WITH RECURSIVE: every name counts in every query of the list


def relations(text: str) -> set[tuple[str | None, str]]:
    """``(schema, name)`` of the tables and views a query reads: names in a ``FROM`` list,
    not columns, aliases, functions or the ``WITH`` names that hide a relation there. Without
    ``RECURSIVE``, ``WITH a AS (SELECT * FROM a)`` reads the relation ``a``."""

    def name(token: str) -> str:
        return token[1:-1].replace('""', '"') if token.startswith('"') else token

    tokens = ["", *expression_tokens(text), "", "", ""]
    found: set[tuple[str | None, str]] = set()
    unqualified: list[tuple[str, list[set[str]]]] = []  # and the WITH names in force there
    queries: dict[int, str] = {}  # where the bracket of a WITH query opens, and its name
    scopes = [_Scope()]
    for i in range(1, len(tokens) - 3):
        prev, token, after = tokens[i - 1], tokens[i], tokens[i + 1]
        scope = scopes[-1]
        if prev in ("with", "recursive") or (prev == "," and scope.mode == "with"):
            end = i + 1  # name AS (, name (a, b) AS NOT MATERIALIZED (
            if after == "(" and ")" in tokens[end:]:
                end = tokens.index(")", end) + 1
            if tokens[end : end + 1] == ["as"]:
                end += 1
                while tokens[end] in ("not", "materialized"):
                    end += 1
                if tokens[end] == "(":
                    queries[end] = name(token)
                    scope.mode = "with"
                    scope.recursive = scope.recursive or prev == "recursive"
        mode = scope.mode
        if token == "(":
            inner = "from" if mode == "from" and prev in _BEFORE_RELATION else ""
            scopes.append(_Scope(inner, queries.get(i)))
        elif token == ")":
            if len(scopes) > 1:
                scopes.pop()
            if scope.cte is not None:
                scopes[-1].names.add(scope.cte)
        elif token == "select" or (token == "with" and prev in ("", "(")):
            scope.mode = token
        elif (token == "from" and mode == "select" and prev != "distinct") or token == "table":
            scope.mode = "from"
        elif mode in ("from", "on"):
            if token in _AFTER_FROM:
                scope.mode = ""
            elif token in ("on", "using"):
                scope.mode = "on"
            elif token in ("join", ","):
                scope.mode = "from"
            elif mode == "from" and prev in _BEFORE_RELATION:
                if after == ".":
                    found.add((name(token), name(tokens[i + 2])))
                elif after != "(":
                    # A recursive list is not copied: its later names count here too.
                    names = [s.names if s.recursive else set(s.names) for s in scopes]
                    unqualified.append((name(token), names))
    return found | {(None, n) for n, names in unqualified if not any(n in s for s in names)}


# An array type as format_type() prints it, up to its [].
_NAME = r'(?:"(?:[^"]|"")+"|[\w$]+)'
_TYPE = (
    rf"(?:{_NAME}\.)?{_NAME}(?: varying| precision)?(?:\(\d+(?:,-?\d+)?\))?"
    r"(?: with(?:out)? time zone)?"
)
_ARRAY_TYPE = re.compile(rf"::({_TYPE})\[\]")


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


# An element of ARRAY[] that is surely no array itself: a number, or a string or NULL with a
# cast to a type without []. (An int2vector is an array to PostgreSQL before 18.)
_SCALAR = re.compile(
    rf"\d[\d.]*|(?:'(?:[^'\\]|'')*'|E'(?:[^'\\]|\\.|'')*'|NULL)"
    rf"::(?!(?:int2|oid)vector$){_TYPE}",
    re.DOTALL,
)


def _array_casts(text: str) -> Iterator[tuple[int, int, list[str], str]]:
    """Each ``(ARRAY[...])::type[]``: where it starts and ends, its elements and its type.
    The caller may be given one inside another."""
    i = 0
    while i < len(text):
        if (end := _skip(text, i)) is not None:
            i = end
            continue
        # Not f(ARRAY[...])::text[]: there the cast is on what the function returns.
        if text.startswith("(ARRAY[", i) and (i == 0 or not re.match(r'[\w$"]', text[i - 1])):
            array = _array_elements(text, i + 7)
            if array is not None and text.startswith(")", array[1]):
                cast = _ARRAY_TYPE.match(text, array[1] + 1)
                if cast is not None:
                    yield i, cast.end(), array[0], cast[1]
        i += 1


def spread_array_casts(text: str) -> str:
    """``(ARRAY['a'::x, b])::text[]`` as ``ARRAY[('a'::x)::text, (b)::text]``.

    PostgreSQL prints ``c IN ('a', 'b')`` on a varchar the first way, but reads that text as
    the second, and prints it so from then on: a pulled check, or one restored from a dump,
    never matched the text it came from. This is what its parser does with a cast on an
    ``ARRAY[]``, so both forms compare equal.

    Only when an element shows that they are no arrays (all have one type): of arrays, the
    parser casts each to ``text[]``. ``has_array_cast`` tells whether one is left."""
    out: list[str] = []
    start = 0
    for at, end, elements, sql_type in _array_casts(text):
        if at >= start and (spread := _cast_elements(elements, sql_type)) is not None:
            out += [text[start:at], spread]
            start = end
    return "".join([*out, text[start:]])


def has_array_cast(text: str) -> bool:
    """Whether ``spread_array_casts`` left a cast it cannot spread from the text alone."""
    return next(_array_casts(text), None) is not None


def _cast_elements(elements: list[str], sql_type: str) -> str | None:
    inner = [_array_elements(e, 6) if e.startswith("ARRAY[") else None for e in elements]
    if all(a is not None and a[1] == len(e) for a, e in zip(inner, elements, strict=True)):
        # Dimensions: cast the elements of each.
        cast = [_cast_elements(a[0], sql_type) for a in inner if a is not None]
        done = [c for c in cast if c is not None]
        return f"ARRAY[{', '.join(done)}]" if len(done) == len(elements) else None
    if not any(_SCALAR.fullmatch(e) for e in elements):
        return None
    return f"ARRAY[{', '.join(f'({spread_array_casts(e)})::{sql_type}' for e in elements)}]"
