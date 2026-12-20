"""The Pygments lexer the docs color .mizzle code blocks with."""

from pathlib import Path

from pygments.lexers import get_lexer_by_name, get_lexer_for_filename
from pygments.token import Comment, Error, Keyword, Name, Punctuation, String, _TokenType

from mizzle.kit.lexer import MizzleLexer

ROOT = Path(__file__).parents[2]


def kinds(text: str) -> list[tuple[_TokenType, str]]:
    return [(k, v) for k, v in MizzleLexer().get_tokens(text) if v.strip()]


def test_pygments_finds_it_by_name_and_file_name() -> None:
    assert isinstance(get_lexer_by_name("mizzle"), MizzleLexer)
    assert isinstance(get_lexer_for_filename("app.mizzle"), MizzleLexer)


def test_the_parts_of_a_schema_get_their_colors() -> None:
    got = kinds(
        "table users { id int @id }\n"
        "table posts {\n  `Odd` shop.`Kind`? -> users.id @on_delete(cascade)\n"
        "  @@index(lower(x)) @unique\n}\n"
        'enum shop.k { a, "b c" }\n'
    )
    assert ((Keyword.Declaration, "table")) in got and (Name.Class, "users") in got
    assert (Name.Variable, "id") in got and (Keyword.Type, "int") in got
    assert (Name.Variable, "`Odd`") in got and (Keyword.Type, "shop.`Kind`") in got
    assert (Name.Decorator, "@@index") in got and (Name.Attribute, "@unique") in got
    assert (Name.Function, "lower") in got and (Name.Constant, "a") in got


def test_no_errors_in_the_examples_and_docs() -> None:
    texts = [p.read_text() for p in ROOT.glob("examples/**/*.mizzle")]
    for doc in ROOT.glob("docs/**/*.md"):
        texts += [b.split("```")[0] for b in doc.read_text().split("```mizzle\n")[1:]]
    assert len(texts) > 5
    for text in texts:
        assert [v for k, v in MizzleLexer().get_tokens(text) if k is Error] == []


def test_dollar_quotes_and_block_comments_inside_parens() -> None:
    # G12: $ was an error; G05: -- inside a $$ string or /* */ comment is not a comment.
    text = "table t {\n  a text @default($$x -- ) $$)\n  @@check(/* ( /* -- */ ) */ é > 0)\n}\n"
    got = kinds(text)
    assert [v for k, v in got if k is Error] == []
    assert (String, "$$x -- ) $$") in got
    assert (Comment.Multiline, "*/") in got and (Name.Decorator, "@@check") in got
    assert got[-1] == (Punctuation, "}")
