"""The Pygments lexer the docs color .mizzle code blocks with."""

from pathlib import Path

from pygments.lexers import get_lexer_by_name, get_lexer_for_filename
from pygments.token import Error, Keyword, Name, _TokenType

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
