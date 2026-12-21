"""What the PostgreSQL driver makes of a database URL before asyncpg reads it."""

import pytest

from mizzle import ConnectionError
from mizzle.dialects.postgres.driver import _prepare_url


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://u:p@h1:1,h2:2/db",
        "postgresql://u:p@h1,h2:2/db?target_session_attrs=primary",
        "postgresql://u:p@[::1]:5432/db",
        "postgresql://u:p@[fe80::1%25eth0]/db",
        "postgresql://h/db",
        "postgresql:///db?host=/run/postgresql&port=5432",
        "postgresql://u:p%40ss@h/db?application_name=my%20app&options=-csearch_path%3Dfoo",
        "postgresql://u:p@h:/db?",
    ],
)
def test_a_standard_url_is_left_as_it_is(url: str) -> None:
    # D6: a list of hosts was refused, and the error blamed the password.
    assert _prepare_url(url, 10.0) == (url.removesuffix("?"), 10.0)


def test_a_host_list_with_ipv6_moves_to_the_query() -> None:
    # Python's URL parser refuses "h1:1,[::1]:2" in the usual place.
    url, _ = _prepare_url("postgresql://u:p@h1:1,[::1]:2/db?sslmode=disable", 10.0)
    assert url == "postgresql://u:p@/db?sslmode=disable&host=h1:1,[::1]:2"


@pytest.mark.parametrize(
    ("hosts", "message"),
    [
        ("h1:99999", "invalid port '99999'"),
        ("h1:1,h2:0", "invalid port '0'"),
        ("h1:1,h2:x2", "invalid port 'x2'"),
        ("h1,,h2", "empty host"),
        ("::1:5432", "invalid port ':1:5432'"),
        ("[::1", r"\[address\]:port"),
        ("[::1]5432", r"\[address\]:port"),
    ],
)
def test_the_bad_port_or_host_is_named(hosts: str, message: str) -> None:
    with pytest.raises(ConnectionError, match=message) as bad:
        _prepare_url(f"postgresql://u:Zq9secretPW@{hosts}/db", 10.0)
    assert not bad.value.retryable
    assert "Zq9" not in str(bad.value) and "percent" not in str(bad.value)


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://u:Zq9secretPW",  # the host forgotten
        "postgresql://u:Zq9secretPW/x@h:5432/db",
        "postgresql://u:a@h:Zq9secretPW/x@h:5432/db",
        "postgresql://u:a@h:Zq9secretPW?x@h:5432/db",
        "postgresql://u:a@h:Zq9secretPW#x@h:5432/db",
        "postgresql://u:a,b:Zq9secretPW/x@h1:1,h2:2/db",
        "postgresql://u:p@h/db?port=Zq9secretPW",
        "postgresql://u:p@h/db?password=a&channel_binding=Zq9secretPW",
        "postgresql://u:p@h/db?password=a&connect_timeout=Zq9secretPW",
    ],
)
def test_a_password_is_never_named_as_a_port_or_option(url: str) -> None:
    with pytest.raises(ConnectionError) as bad:
        _prepare_url(url, 10.0)
    assert "Zq9" not in str(bad.value)


def test_client_only_options_are_not_sent_to_the_server() -> None:
    # D7: asyncpg sent these as settings: 'unrecognized configuration parameter "keepalives"'.
    url, timeout = _prepare_url(
        "postgresql://u:p@h/db?connect_timeout=3&keepalives=1&sslmode=require&keepalives_idle=5"
        "&channel_binding=prefer&gssencmode=disable&application_name=x#f",
        10.0,
    )
    assert url == "postgresql://u:p@h/db?sslmode=require&application_name=x#f"
    assert timeout == 3
    assert _prepare_url("postgresql://h/db?connect_timeout=0", 10.0) == ("postgresql://h/db", None)


@pytest.mark.parametrize(
    "option",
    [
        "channel_binding=require",
        "gssencmode=require",
        "require_auth=scram-sha-256",
        "requirepeer=x",
    ],
)
def test_protection_asyncpg_cannot_give_is_an_error(option: str) -> None:
    # Dropped silently, the connection would be less safe than its URL asks for.
    with pytest.raises(ConnectionError, match=option.partition("=")[0]) as bad:
        _prepare_url(f"postgresql://u:p@h/db?sslmode=require&{option}", 10.0)
    assert not bad.value.retryable and "verify-full" in str(bad.value)
