"""A Pygments lexer for ``.mizzle`` schema files, so docs built with Pygments (MkDocs,
Zensical, Sphinx) color them. Registered as the ``mizzle`` language through the
``pygments.lexers`` entry point; mizzle itself does not need Pygments."""

from typing import final

from pygments.lexer import RegexLexer, default, include
from pygments.token import (
    Comment,
    Keyword,
    Name,
    Number,
    Operator,
    Punctuation,
    String,
    Whitespace,
)

__all__ = ["MizzleLexer"]

_NAME = r"(?:`(?:``|[^`])*`|[A-Za-z_]\w*)"
_QNAME = rf"{_NAME}(?:\.{_NAME})*"
_COLUMN = rf"(?={_NAME}[ \t]+{_QNAME})"  # a column line: a name, then a type
_SQL_WORDS = (
    "select from where and or not as join left right full inner outer cross on using group "
    "by order having limit offset is null true false in case when then else end distinct "
    "union all exists between like ilike with asc desc nulls first last current_user "
    "current_date current_timestamp interval array"
)
_SQL_KEYWORDS = rf"(?i)\b(?:{'|'.join(_SQL_WORDS.split())})\b"


@final
class MizzleLexer(RegexLexer):
    """Tables, views, enums and roles; SQL inside ( ) is colored as SQL."""

    name = "mizzle"
    aliases = ("mizzle",)
    filenames = ("*.mizzle",)
    mimetypes = ("text/x-mizzle",)
    url = "https://github.com/mizzlehq/mizzle"

    tokens = {  # noqa: RUF012 (Pygments reads this class attribute)
        "root": [
            include("space"),
            (r"\benum\b", Keyword.Declaration, ("enum", "declared")),
            (r"\b(?:table|view|role)\b", Keyword.Declaration, "declared"),
            (r"\bas\b", Keyword),
            (r"\{", Punctuation, ("body", "first")),
            include("common"),
        ],
        "declared": [  # the name after table, view, enum or role
            (r"[ \t]+", Whitespace),
            (_QNAME, Name.Class, "#pop"),
        ],
        "first": [  # table users { id int @id }: a column on the header line
            (rf"[ \t]*{_COLUMN}", Whitespace, ("#pop", "column")),
            default("#pop"),
        ],
        "body": [
            (rf"^[ \t]*{_COLUMN}", Whitespace, "column"),
            include("space"),
            (r"\}", Punctuation, "#pop"),
            (r"@@\w+", Name.Decorator),
            include("common"),
        ],
        "column": [
            (_NAME, Name.Variable, ("#pop", "type")),
        ],
        "type": [
            (r"[ \t]+", Whitespace),
            (_QNAME, Keyword.Type, "#pop"),
        ],
        "enum": [
            include("space"),
            (r"\{", Punctuation),
            (r"\}", Punctuation, "#pop"),
            (r'"(?:\\.|[^"\\])*"', String.Double),
            (_NAME, Name.Constant),
            (r",", Punctuation),
        ],
        "common": [
            (r"->", Operator),
            (r"@\w+", Name.Attribute),
            (r'"(?:\\.|[^"\\])*"', String.Double),
            (r"`(?:``|[^`])*`", Name),
            (r"-?\d+(?:\.\d+)?", Number),
            (r"\(", Punctuation, "sql"),
            (r"[?\[\],.:]", Punctuation),
            (r"\w+", Name),
        ],
        "sql": [  # as the reader in dsl.py reads it (G05, G12)
            (r"\s+", Whitespace),
            (r"(?s)(\$(?:[^\W\d]\w*)?\$).*?(?:\1|\Z)", String),
            (r"/\*", Comment.Multiline, "comment"),
            (r"--.*?$", Comment.Single),
            (r"\(", Punctuation, "#push"),
            (r"\)", Punctuation, "#pop"),
            (r"[Ee]'(?:''|\\.|[^'\\])*'", String.Single),
            (r"'(?:''|[^'])*'", String.Single),
            (r'"(?:\\.|[^"\\])*"', String.Double),
            (r"`(?:``|[^`])*`", Name),
            (r"-?\d+(?:\.\d+)?(?:e[-+]?\d+)?", Number),
            (_SQL_KEYWORDS, Keyword),
            (r"\w[\w$]*(?=\s*\()", Name.Function),
            (r"\w[\w$]*", Name),
            (r"::|[-+*/<>=!|%&^~#@?$]+", Operator),
            (r"[,.:;\[\]]", Punctuation),
        ],
        "comment": [  # /* */ nests
            (r"/\*", Comment.Multiline, "#push"),
            (r"\*/", Comment.Multiline, "#pop"),
            (r"[^*/]+|[*/]", Comment.Multiline),
        ],
        "space": [
            (r"\n", Whitespace),
            (r"[ \t]+", Whitespace),
            (r"//.*?$", Comment.Single),
        ],
    }
