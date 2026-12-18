# FastAPI

mizzle runs on asyncio, like FastAPI, so it needs no adapter. This page shows the usual
setup: open the database once, give it to routes as a dependency, use Pydantic models
built from your tables, and turn database errors into HTTP status codes.

```bash
pip install fastapi "mizzle[pydantic]"
```

The examples use these two tables:

```python
# app/schema.py
from typing import final

from mizzle import Table, sql
from mizzle.pg import integer, serial, text, timestamp, varchar


@final
class Users(Table, name="users"):
    id = serial().primary_key()
    username = varchar(30).not_null().unique()
    email = text().not_null()
    bio = text()
    created_at = timestamp(tz=True).not_null().default(sql("now()"))


@final
class Posts(Table, name="posts"):
    id = serial().primary_key()
    author_id = integer().not_null().references(lambda: Users.id, on_delete="cascade")
    body = text().not_null()
```

## Open the database once

Connect in the app's `lifespan`. The pool opens when the app starts and closes when it
stops. A dependency gives the database to each route:

```python
# app/main.py
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI

from mizzle import Database
from mizzle.kit import migrate

from app.schema import Posts, Users

_state: dict[str, Database] = {}  # set by lifespan


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
    async with await Database.connect(os.environ["DATABASE_URL"], schema=[Users, Posts]) as db:
        await migrate(db, "migrations")  # optional: apply pending migrations at startup
        _state["db"] = db
        try:
            yield
        finally:
            del _state["db"]


def get_db() -> Database:
    return _state["db"]


DB = Annotated[Database, Depends(get_db)]

app = FastAPI(lifespan=lifespan)
```

- `migrate()` is safe when many workers start at once: an advisory lock makes each
  migration run once. You can also run `mizzle migrate` before you start the app.
- `_state` keeps the database typed. `app.state` also works, but its values are `Any`.
- Each worker process opens its own pool. Keep `pool_size` times the number of workers
  below the server's `max_connections`. See [Production](../production.md).

## Request and response models

`mizzle.pydantic` builds the models from your tables (more in
[Integrations](integrations.md#pydantic-models)). Subclass them, so FastAPI and type
checkers see normal classes:

```python
# app/models.py
from mizzle.pydantic import insert_model, select_model, update_model

from app.schema import Users


class UserIn(insert_model(Users, include=["username", "email", "bio"])):
    pass


class UserOut(select_model(Users, exclude=["email"])):  # emails stay private
    pass


class UserPatch(update_model(Users, include=["bio"])):
    pass
```

Use them as request bodies and return types. FastAPI checks each request and sends a 422
error for a bad one. `include=` is an allowlist: a client cannot send `id` or
`created_at`, and an unknown field is an error.

```python
from fastapi import HTTPException

from mizzle import eq

from app.models import UserIn, UserOut, UserPatch


@app.post("/users", status_code=201)
async def create_user(db: DB, body: UserIn) -> UserOut:
    [user] = await db.insert(Users).values(body).returning()
    return UserOut.model_validate(user)


@app.get("/users/{username}")
async def get_user(db: DB, username: str) -> UserOut:
    user = await db.query(Users).find_first(where=eq(Users.username, username))
    if user is None:
        raise HTTPException(404, "no such user")
    return UserOut.model_validate(user)


@app.patch("/users/{user_id}")
async def update_user(db: DB, user_id: int, body: UserPatch) -> UserOut:
    if not body.model_fields_set:  # an update needs at least one column
        raise HTTPException(422, "nothing to update")
    rows = await db.update(Users).set(body).where(eq(Users.id, user_id)).returning()
    if not rows:
        raise HTTPException(404, "no such user")
    return UserOut.model_validate(rows[0])
```

`values(body)` and `set(body)` use only the fields the client sent. The others keep their
database defaults or current values.

!!! warning "Always return rows through a response model"
    A route can also return a row with `response_model=UserOut`, and FastAPI converts it.
    With no model at all, FastAPI sends every attribute of the row, secrets included, and
    it cannot encode a `bit` or `varbit` value (a 500 error).

## Transactions

A route that writes more than once should do it in one transaction. Use
`db.transaction()` in the route:

```python
from pydantic import BaseModel


class SignUp(BaseModel):
    user: UserIn
    first_post: str


@app.post("/signup", status_code=201)
async def signup(db: DB, body: SignUp) -> UserOut:
    async with db.transaction() as tx:  # both rows, or neither
        [user] = await tx.insert(Users).values(body.user).returning()
        await tx.insert(Posts).values(author_id=user.id, body=body.first_post)
    return UserOut.model_validate(user)
```

To give every route of a router one transaction, use a dependency with `yield`. Pass
`scope="function"`:

```python
from mizzle import Session


async def get_tx(db: DB) -> AsyncGenerator[Session]:
    async with db.transaction() as tx:
        yield tx


TX = Annotated[Session, Depends(get_tx, scope="function")]


@app.delete("/users/{user_id}", status_code=204)
async def delete_user(tx: TX, user_id: int) -> None:
    deleted = await tx.delete(Users).where(eq(Users.id, user_id))
    if not deleted:
        raise HTTPException(404, "no such user")  # rolls the transaction back
```

Without `scope="function"`, FastAPI ends the dependency after it sends the response. The
client then gets a success response before the commit. If the commit fails, the client
never knows. Older FastAPI versions do not have `scope=`; use `db.transaction()` in the
route there.

## Database errors as HTTP errors

mizzle raises a [named error](transactions.md) for each kind of failure. Map them to
status codes once, with exception handlers:

```python
from fastapi import Request
from fastapi.responses import JSONResponse

import mizzle

STATUS: dict[type[Exception], int] = {
    mizzle.UniqueViolation: 409,  # e.g. the username is taken
    mizzle.ForeignKeyViolation: 409,  # a referenced row is missing, or rows still point here
    mizzle.CheckViolation: 422,
    mizzle.QueryTimeout: 504,
    mizzle.ConnectionError: 503,
}


async def database_error(_request: Request, exc: Exception) -> JSONResponse:
    status = next(code for kind, code in STATUS.items() if isinstance(exc, kind))
    return JSONResponse({"detail": type(exc).__name__}, status_code=status)


for kind in STATUS:
    app.add_exception_handler(kind, database_error)
```

Any other database error stays a 500 error. Do not send the database's own message to
clients: it can show table names, constraints and values.

## Tests

`TestClient` runs the `lifespan` when you use it in a `with` block:

```python
from fastapi.testclient import TestClient


def test_signup() -> None:
    with TestClient(app) as client:
        body = {"user": {"username": "ann", "email": "a@x.org"}, "first_post": "hello"}
        r = client.post("/signup", json=body)
        assert r.status_code == 201
```

## Full examples

- [examples/social](https://github.com/mizzlehq/mizzle/tree/main/examples/social): a
  small social network with follows, posts, comments and a feed, and its tests.
- [examples/shop](https://github.com/mizzlehq/mizzle/tree/main/examples/shop): a
  marketplace with read replicas, retries, streaming, CSV export and vector search.
