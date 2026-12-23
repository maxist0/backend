# Adding a module

How to add a feature to the backend as a module, step by step, with a complete example. For developers who build an app on this boilerplate. Form: how-to, followed by a reference section on what the tests enforce.

A module is a package under `src/app/modules/` plus one registration line. You never edit the core ([ADR 0001](adr/0001-core-and-module-contract.md), [ADR 0008](adr/0008-module-layout-and-users-auth-split.md)). The rules this guide follows are in [AGENTS.md](../AGENTS.md): Core vs modules, Module layout, Architecture rules, Errors and responses, Database and migrations, Caching and background jobs and Testing. Read them once; this page shows them applied.

## The example

The guide builds a `notes` module: each signed-in user has private notes, and a background task stores the word count of every note. It is a generic example, not a feature of the boilerplate, and it does **not** live in the repository.

| Method | Path | Status | Purpose |
|---|---|---|---|
| POST | `/api/v1/notes` | 201 | Create a note; queues the word count |
| GET | `/api/v1/notes` | 200 | List your notes, newest first, a page at a time (`limit` 1 to 100, `cursor`) |
| GET | `/api/v1/notes/{note_id}` | 200 | Read one note |
| PATCH | `/api/v1/notes/{note_id}` | 200 | Change the title or the text |
| DELETE | `/api/v1/notes/{note_id}` | 204 | Delete a note |

**Verified.** On 2026-11-22 the code below was added to a throwaway git worktree of commit `6d01f6d`. `uv run ruff check`, `uv run ruff format --check`, `uv run mypy`, `uv run pyright` and the full `uv run pytest` suite passed. The same day, after the schema conventions of [ADR 0012](adr/0012-schema-conventions-uuidv7-value-enums-usernames.md) (mixins, naming convention, migration baseline `b799370af501`), the model and the migration were updated and checked again: the code blocks were written into the working tree with the module registered, `alembic revision --autogenerate` ran against a throwaway Postgres 18, the migration ran through `upgrade`, `downgrade -1`, `upgrade` and `alembic check`, and ruff, mypy, pyright and the notes tests passed. The code blocks are copies of those files. The rate limits and `Idempotent` markers in Step 8 were added on 2026-11-23 and were not run through that check again.

## Step 1: create the package

Create only the files you need, with these names and no others (a unit test enforces it):

```
src/app/modules/notes/
  __init__.py     the Module(...) object
  models.py       the Note table
  schemas.py      request and response models
  errors.py       NoteNotFoundError
  crud.py         queries
  service.py      business rules and the transaction
  tasks.py        the word-count task
  router/         the HTTP routes: __init__.py and one file per route (notes.py)
  admin.py        a read-only admin view
```

A module without tasks or an admin view has no `tasks.py` or `admin.py`.

## Step 2: the model

`models.py` subclasses `Base` from `app.core` and takes the primary key and the timestamps from the core mixins ([database.md → Model conventions](database.md#model-conventions), [ADR 0012](adr/0012-schema-conventions-uuidv7-value-enums-usernames.md)):

| Mixin or helper | Gives the table |
|---|---|
| `UUIDPrimaryKey` | `id`, a UUIDv7 generated in Python |
| `Timestamps` | `created_at` and `updated_at`, `timestamptz` with the server default `now()`; the ORM updates `updated_at` |
| `CreatedAt` | only `created_at`, for rows that never change (logs, tokens) |
| `value_enum(MyEnum)` | a column type that stores the enum's values in a VARCHAR with a CHECK constraint, never a PostgreSQL enum type |

Add an explicit index for every foreign key and filter column. The foreign key to `users.id` names the table as a string, so the module does not need to import the `users` models. Constraint names come from the core's naming convention.

A UUIDv7 reveals when its row was created. If that must stay private for your table, leave out `UUIDPrimaryKey` and declare `id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)` yourself.

`src/app/modules/notes/models.py`:

```python
"""ORM model of the notes module."""

import uuid

from sqlalchemy import ForeignKey, Index, Integer, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core import Base, Timestamps, UUIDPrimaryKey


class Note(UUIDPrimaryKey, Timestamps, Base):
    """A note that belongs to one user."""

    __tablename__ = "notes"
    # Serves the owner's list (newest first along the UUIDv7 id) and the
    # foreign key's lookups.
    __table_args__ = (Index("ix_notes_owner_id_id", "owner_id", "id"),)

    owner_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # Set by the `notes.count_words` task; None until it has run.
    word_count: Mapped[int | None] = mapped_column(Integer, nullable=True)

    def __str__(self) -> str:
        """Label of the note in the admin panel."""
        return self.title
```

## Step 3: the schemas

`schemas.py` holds the Pydantic models. Request models set `extra="forbid"` and bound every input. Create, update and response models are separate, and the API never returns an ORM object.

`src/app/modules/notes/schemas.py`:

```python
"""Request and response schemas of the notes module."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class CreateNoteRequest(BaseModel):
    """A new note."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    body: str = Field(default="", max_length=10_000)


class UpdateNoteRequest(BaseModel):
    """Fields of a note to change; omitted fields stay unchanged."""

    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=200)
    body: str | None = Field(default=None, max_length=10_000)


class NoteResponse(BaseModel):
    """A note as the API returns it."""

    id: str
    title: str
    body: str
    word_count: int | None
    created_at: datetime
    updated_at: datetime
```

## Step 4: the errors

`errors.py` subclasses the `AppError` family from `app.core` (`BadRequest`, `Unauthorized`, `Forbidden`, `NotFound`, `Conflict`) and sets a stable `code`. Clients branch on the `code`; the handlers render the problem response ([api.md](api.md#error-format)). Services raise the error; routes never catch `Exception`.

`src/app/modules/notes/errors.py`:

```python
"""Error codes of the notes module."""

from app.core import NotFound


class NoteNotFoundError(NotFound):
    """The note does not exist or belongs to another user.

    One answer for both, so the response does not reveal that a note exists.
    """

    code = "note_not_found"
    detail = "The note was not found."
```

## Step 5: the queries

`crud.py` contains queries and no business rules. It never commits or rolls back: the service owns the transaction. It may `flush()` when it needs generated values or wants a constraint violation to surface at a known point. `tests/unit/core/test_crud_transactions.py` checks this for every module in `MODULES`.

`src/app/modules/notes/crud.py`:

```python
"""Data-access layer of the notes module: queries on `notes`."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import Pagination, paginate
from app.modules.notes.models import Note


async def add_note(db: AsyncSession, note: Note) -> Note:
    """Add `note` and flush, so its defaults are set. Does not commit."""
    db.add(note)
    await db.flush()
    return note


async def get_note(db: AsyncSession, note_id: uuid.UUID) -> Note | None:
    """Return the note with this id, or None."""
    result = await db.execute(select(Note).where(Note.id == note_id))
    return result.scalars().first()


async def list_notes(
    db: AsyncSession, owner_id: uuid.UUID, page: Pagination
) -> tuple[list[Note], str | None]:
    """Return a page of the owner's notes, newest first, and the next cursor."""
    return await paginate(
        db, select(Note).where(Note.owner_id == owner_id), key=Note.id, page=page
    )


async def delete_note(db: AsyncSession, note: Note) -> None:
    """Delete `note`. Does not commit."""
    await db.delete(note)
```

## Step 6: the service

`service.py` holds the rules and the transaction. It checks ownership (an unknown id and another user's id give the same 404) and, for background work, publishes an outbox message **before** its commit: the message is part of the transaction, so it exists exactly when the note does, and the relay sends it to the subscribed task after the commit ([outbox.md](outbox.md)). `CurrentUser` is resolved in the route; the service takes the `User`.

`src/app/modules/notes/service.py`:

```python
"""Business logic of the notes module: a user's notes and their word count."""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import Pagination, publish
from app.modules.notes import crud
from app.modules.notes.errors import NoteNotFoundError
from app.modules.notes.models import Note
from app.modules.notes.schemas import NoteResponse
from app.modules.users import User

# The module's outbox topic; `count_words_task` subscribes to it (step 10).
NOTE_CHANGED = "notes.changed"


def note_to_response(note: Note) -> NoteResponse:
    """Convert a Note ORM object to its response model."""
    return NoteResponse(
        id=str(note.id),
        title=note.title,
        body=note.body,
        word_count=note.word_count,
        created_at=note.created_at,
        updated_at=note.updated_at,
    )


async def _get_owned_note(db: AsyncSession, owner: User, note_id: uuid.UUID) -> Note:
    """Return the note, or raise `NoteNotFoundError` if it is missing or not owned."""
    note = await crud.get_note(db, note_id)
    if note is None or note.owner_id != owner.id:
        raise NoteNotFoundError
    return note


async def create_note(db: AsyncSession, owner: User, *, title: str, body: str) -> Note:
    """Create a note for `owner` and queue its word count.

    Args:
        db: The request's session.
        owner: The signed-in user.
        title: The note's title.
        body: The note's text.

    Returns:
        The created note; `word_count` is set by the task later.
    """
    note = await crud.add_note(db, Note(owner_id=owner.id, title=title, body=body))
    # Before the commit: the message is part of the transaction.
    await publish(db, NOTE_CHANGED, note_id=str(note.id))
    await db.commit()
    return note


async def list_notes(
    db: AsyncSession, owner: User, page: Pagination
) -> tuple[list[Note], str | None]:
    """Return a page of the owner's notes, newest first, and the next cursor."""
    return await crud.list_notes(db, owner.id, page)


async def get_note(db: AsyncSession, owner: User, note_id: uuid.UUID) -> Note:
    """Return one of the owner's notes.

    Raises:
        NoteNotFoundError: The note does not exist or belongs to another user.
    """
    return await _get_owned_note(db, owner, note_id)


async def update_note(
    db: AsyncSession,
    owner: User,
    note_id: uuid.UUID,
    *,
    title: str | None,
    body: str | None,
) -> Note:
    """Change the given fields of one of the owner's notes.

    A new body queues a new word count.

    Raises:
        NoteNotFoundError: The note does not exist or belongs to another user.
    """
    note = await _get_owned_note(db, owner, note_id)
    if title is not None:
        note.title = title
    if body is not None:
        note.body = body
        note.word_count = None
        await publish(db, NOTE_CHANGED, note_id=str(note.id))
    await db.commit()
    return note


async def delete_note(db: AsyncSession, owner: User, note_id: uuid.UUID) -> None:
    """Delete one of the owner's notes.

    Raises:
        NoteNotFoundError: The note does not exist or belongs to another user.
    """
    note = await _get_owned_note(db, owner, note_id)
    await crud.delete_note(db, note)
    await db.commit()


async def store_word_count(db: AsyncSession, note_id: uuid.UUID) -> bool:
    """Store the number of words of a note; the task's unit of work.

    Idempotent: a second run stores the same value.

    Returns:
        False if the note no longer exists.
    """
    note = await crud.get_note(db, note_id)
    if note is None:
        return False
    note.word_count = len(note.body.split())
    await db.commit()
    return True
```

## Step 7: the task

`tasks.py` declares tasks with `@task(task_name=...)` from `app.core`. Rules the example follows:

- The task gets the row id as a string, never the note's content or any personal data: task arguments are stored in Redis and logged by taskiq at DEBUG.
- `db: TaskDbSession = TaskiqDepends()` gives the task a database session ([ADR 0010](adr/0010-token-emails-rekeyed-in-the-worker.md)). The default only lets `kiq()` type-check; `TaskiqDepends` comes from `taskiq`.
- Delivery is at least once ([ADR 0009](adr/0009-taskiq-redis-stream-broker-and-delayed-retries.md)), so the task is idempotent: running it twice stores the same value.
- `retry_on_error=True` retries the task when it raises `TransientTaskError` or hits a transient database error. A scheduler must run for retries ([redis.md](redis.md)).
- The task runs for each message of the topic `notes.changed`: the module subscribes it in step 10, and the relay passes the message's ids as keyword arguments. The service never imports the task, so the task imports the service at the top.
- Storing a count is idempotent by nature. A task with a side effect that must not repeat (a mail) checks `already_processed(db, context)` first and calls `record_delivery(db, context)` after it succeeded ([outbox.md → The inbox](outbox.md#the-inbox)).

`src/app/modules/notes/tasks.py`:

```python
"""Background tasks of the notes module."""

import uuid

from taskiq import TaskiqDepends

from app.core import TaskDbSession, get_logger, task
from app.modules.notes import service

logger = get_logger(__name__)


@task(task_name="notes.count_words", retry_on_error=True)
async def count_words_task(note_id: str, db: TaskDbSession = TaskiqDepends()) -> None:
    """Store the word count of one note; subscribed to `notes.changed`.

    The task gets the note's id only and reads the text itself, so no note
    content is stored in Redis. Idempotent: a redelivery stores the same
    value.

    Args:
        note_id: The note's id as a string.
        db: The task's database session.
    """
    found = await service.store_word_count(db, uuid.UUID(note_id))
    logger.info("notes.word_count_stored", note_id=note_id, found=found)
```

A task that must run on a schedule adds `schedule=[{"cron": "0 3 * * *"}]` (UTC). The scheduled tasks of the built-in modules are `users.cleanup` in `src/app/modules/users/tasks.py` and `auth.cleanup` in `src/app/modules/auth/tasks.py`.

## Step 8: the routes

The router is a package, always ([ADR 0032](adr/0032-code-follows-the-url-split.md)): `router/__init__.py` builds the module's router with its `prefix` and `tags` and includes one sub-router per route file; each file is named after the route it serves. A route file is thin: it validates through the models, calls one service function and returns a typed model. Every route declares `status_code`, a `summary` (imperative, at most 60 characters), a return annotation and the errors it can produce through `problem_responses(...)`. A route with `CurrentUser` lists `Unauthorized` (401) and `PasswordChangeRequiredError` (403 `password_change_required`): while an administrator's forced password change is pending, `CurrentUser` refuses the account on every route until the password is changed, with no code in the module ([authentication.md](authentication.md#forced-password-change)). `OptionalUser` treats such an account as anonymous (None). The permissive alias `CurrentUserAllowPasswordChange` is for the built-in profile and password routes only; a module never needs it. The docstring renders in Swagger, so write it for API consumers. The package's router carries the `tags`, and its `prefix` unless a route file has an empty path: FastAPI 0.163 refuses an included router whose route path and `include_router` prefix are both empty ("Prefix and path cannot be both empty"), so a route such as `@router.get("")` needs the prefix on the `include_router` call, as in the example below. `create_app()` adds `API_PREFIX`. The routes that create, change or delete a note carry a per-user rate limit and, last, the `Idempotent` marker, so a client can retry them safely ([Making a route idempotent](module-features.md#making-a-route-idempotent)). The service still checks that the note belongs to the caller.

`src/app/modules/notes/router/__init__.py`:

```python
"""HTTP routes of the notes module; one file per route, combined here."""

from fastapi import APIRouter

from app.modules.notes.router import notes

# The routes of `notes.py` have the path "", so the prefix goes on include_router.
router = APIRouter(tags=["notes"])
router.include_router(notes.router, prefix="/notes")

__all__ = ["router"]
```

`src/app/modules/notes/router/notes.py`:

```python
"""Routes under `/notes`: the signed-in user's notes."""

import uuid

from fastapi import APIRouter, Response, status

from app.core import (
    DbSession,
    Page,
    Pagination,
    RateLimitedError,
    Unauthorized,
    problem_responses,
    rate_limit,
)
from app.modules.notes import service
from app.modules.notes.errors import NoteNotFoundError
from app.modules.notes.schemas import (
    CreateNoteRequest,
    NoteResponse,
    UpdateNoteRequest,
)
from app.modules.users import (
    CurrentUser,
    Idempotent,
    PasswordChangeRequiredError,
    by_user,
)

router = APIRouter()


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    summary="Create a note",
    dependencies=[
        rate_limit("notes.create.user", "30/minute", key=by_user),
        Idempotent,
    ],
    responses=problem_responses(
        Unauthorized, PasswordChangeRequiredError, 422, RateLimitedError
    ),
)
async def create_note(
    body: CreateNoteRequest, db: DbSession, current_user: CurrentUser
) -> NoteResponse:
    """Create a note for the signed-in user.

    The word count is computed in the background: it is `null` in this
    answer and set shortly after.
    """
    note = await service.create_note(db, current_user, title=body.title, body=body.body)
    return service.note_to_response(note)


@router.get(
    "",
    status_code=status.HTTP_200_OK,
    summary="List the current user's notes",
    responses=problem_responses(Unauthorized, PasswordChangeRequiredError, 422),
)
async def list_notes(
    db: DbSession, current_user: CurrentUser, page: Pagination
) -> Page[NoteResponse]:
    """Return a page of the signed-in user's notes, newest first.

    Pass `next_cursor` as `cursor` to get the next page; it is `null` on the
    last page.
    """
    notes, next_cursor = await service.list_notes(db, current_user, page)
    return Page[NoteResponse](
        items=[service.note_to_response(note) for note in notes],
        next_cursor=next_cursor,
    )


@router.get(
    "/{note_id}",
    status_code=status.HTTP_200_OK,
    summary="Get a note",
    responses=problem_responses(
        Unauthorized, PasswordChangeRequiredError, NoteNotFoundError, 422
    ),
)
async def get_note(
    note_id: uuid.UUID, db: DbSession, current_user: CurrentUser
) -> NoteResponse:
    """Return one of the signed-in user's notes."""
    note = await service.get_note(db, current_user, note_id)
    return service.note_to_response(note)


@router.patch(
    "/{note_id}",
    status_code=status.HTTP_200_OK,
    summary="Update a note",
    dependencies=[
        rate_limit("notes.update.user", "60/minute", key=by_user),
        Idempotent,
    ],
    responses=problem_responses(
        Unauthorized,
        PasswordChangeRequiredError,
        NoteNotFoundError,
        422,
        RateLimitedError,
    ),
)
async def update_note(
    note_id: uuid.UUID,
    body: UpdateNoteRequest,
    db: DbSession,
    current_user: CurrentUser,
) -> NoteResponse:
    """Change the title or the text of one of the signed-in user's notes.

    Omitted or null fields stay unchanged. A new text resets the word count,
    which is computed again in the background.
    """
    note = await service.update_note(
        db, current_user, note_id, title=body.title, body=body.body
    )
    return service.note_to_response(note)


@router.delete(
    "/{note_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Delete a note",
    dependencies=[
        rate_limit("notes.delete.user", "60/minute", key=by_user),
        Idempotent,
    ],
    responses=problem_responses(
        Unauthorized,
        PasswordChangeRequiredError,
        NoteNotFoundError,
        422,
        RateLimitedError,
    ),
)
async def delete_note(
    note_id: uuid.UUID, db: DbSession, current_user: CurrentUser
) -> None:
    """Delete one of the signed-in user's notes."""
    await service.delete_note(db, current_user, note_id)
```

## Step 9: the admin view

`admin.py` registers a read-only sqladmin view. Views never write directly: a change is an action that calls a service function and writes an audit event ([audit.md](audit.md#writing-an-event)) (see `src/app/modules/users/admin.py` and [ADR 0006](adr/0006-slim-admin-via-services.md)). The panel is mounted only when `ADMIN_ENABLED` allows it.

`src/app/modules/notes/admin.py`:

```python
"""Admin panel view of the notes module, registered via `Module.admin`."""

from typing import ClassVar

from sqladmin import ModelView

from app.modules.notes.models import Note


class NoteAdmin(ModelView, model=Note):
    """Notes, read-only."""

    name_plural = "Notes"
    icon = "fa-solid fa-note-sticky"

    can_create = False
    can_edit = False
    can_delete = False

    column_list: ClassVar = [
        Note.id,
        Note.owner_id,
        Note.title,
        Note.word_count,
        Note.created_at,
    ]
    column_sortable_list: ClassVar = [Note.title, Note.word_count, Note.created_at]
    column_default_sort = (Note.created_at, True)


VIEWS: tuple[type[ModelView], ...] = (NoteAdmin,)
```

## Step 10: register the module

`__init__.py` builds the `Module`. `Module` is a frozen dataclass; everything but `name` and `router` is optional ([What a module declares](#what-a-module-declares)). The example declares its outbox topic and the task subscribed to it, a permission, a flag and its admin contribution: the sqladmin view of step 9 and a sidebar entry for the admin SPA.

`src/app/modules/notes/__init__.py`:

```python
"""Notes module: the private notes of a user."""

from app.core import (
    AdminContribution,
    AdminNavItem,
    Flag,
    Module,
    Permission,
    Subscription,
)
from app.modules.notes import models, service, tasks
from app.modules.notes.admin import VIEWS
from app.modules.notes.router import router

module = Module(
    name="notes",
    router=router,
    models=models,
    tasks=tasks,
    topics=(service.NOTE_CHANGED,),
    subscriptions=(Subscription(service.NOTE_CHANGED, tasks.count_words_task),),
    permissions=(
        Permission(
            name="notes:note.read_any",
            scope="platform",
            description="Read every user's notes",
        ),
    ),
    flags=(Flag(name="notes.word_count", description="Count the words of a note"),),
    admin=AdminContribution(
        views=VIEWS,
        nav=(
            AdminNavItem(
                label_key="admin.notes",
                route="/notes",
                icon="sticky-note",
                permission="notes:note.read_any",
            ),
        ),
    ),
)

__all__ = ["module"]
```

The startup checks every declaration (`app.core.registry`); a name without the module's prefix, a name used twice, an admin entry that names an undeclared permission or a route that checks one stops the API and the worker with `RegistryError`.

Then add the module to `MODULES` in `src/app/modules/__init__.py`: the import and one entry, after the modules it depends on. There is no auto-discovery. The `name` of the `Module` must equal the folder name, and a unit test fails when a package under `src/app/modules/` is not listed. The order is the dependency order, and a unit test checks that a module imports only modules listed before it.

`src/app/modules/__init__.py`:

```python
"""The registered modules. Adding a module is one line in `MODULES`.

The order is the dependency order: a module may import only modules listed
before it (`tests/unit/core/test_import_direction.py` enforces this).
Importing this package reads no settings and opens no connection, so Alembic
can import it to see every module's tables.
"""

from app.core import Module
from app.modules import auth, notes, users

MODULES: tuple[Module, ...] = (users.module, auth.module, notes.module)
```

From now on `create_app()` mounts the router under `API_PREFIX`, the worker imports `tasks`, Alembic imports `models` and the admin registers the views of `admin`. The module also gets a kill switch `module.notes.enabled`: while an operator switches it off, its routes answer 503 `module_disabled` and its tasks are skipped, without code in the module ([runtime-config.md](runtime-config.md#kill-switches)).

### What a module declares

| Field | Naming | Read by |
|---|---|---|
| `permissions` | `Permission(name, scope, description, implies, own, sensitive, default_roles, default_roles_own)`; `name` is `<module>:<resource>.<action>`, scope `platform` or `organization`; fields and registry rules in [permissions.md](permissions.md#declaring-permissions) | the permission catalogue, `require_platform_permission` ([permissions.md](permissions.md#checking)), `require_org_permission` ([organizations.md](organizations.md#checking)) |
| `flags` | `<module>.<flag>`; `module.<name>.enabled` is reserved for the kill switch | `flag_enabled` ([runtime-config.md](runtime-config.md)) |
| `runtime_settings` | `<module>.<setting>`; the type of `default` is the setting's type; optional `minimum`, `maximum` (numbers) and `choices` | `runtime_setting` ([runtime-config.md](runtime-config.md)) |
| `audit_events` | a `StrEnum`; written with `record_audit(db, "<module>.<value>", ...)` | the audit trail ([audit.md](audit.md)) |
| `audit_failures` | members of the module's `audit_events` that record a failure | the audit search's `outcome` filter ([audit.md](audit.md#the-admin-api)) |
| `entities` | `EntityKind(name, read_permission, resolve, audit_columns)`; `name` is `<module>.<kind>`; see [Entities and audit references](#entities-and-audit-references) | the audit search's references and labels |
| `audit_refs` | `AuditRef(key, kind, event_module)`: `details[key]` holds the id of an entity of `kind` | the audit search's references |
| `topics` | `<module>.<event>` | the outbox (M0.3) |
| `subscriptions` | `Subscription(topic, task)` on any module's declared topic | the outbox relay (M0.3) |
| `notifications` | `<module>.<type>` | notification opt-outs (M2.4) |
| `user_data` | `UserDataHooks(export, erase)` | data export and account deletion (M1.4) |
| `admin` | `AdminContribution(router, sign_in_router, nav, views, jobs, cache_prefixes)`; `nav` and `jobs` name declared permissions; `router` is the module's `admin_router`, see below; `sign_in_router` is only for `auth`; a `nav` entry may carry a `badge` and `jobs` holds `AdminJob`s, see [Sidebar badges and admin jobs](#sidebar-badges-and-admin-jobs) | the admin control plane (M2.6) |
| `can_disable` | `False` only for modules everything else needs (`users`, `auth`) or whose state must stay visible (`permissions`), or without which the admin panel cannot be used (`admin`, `config`), or whose routes are all admin routes over core state (`audit`, `jobs`) | the kill switch ([runtime-config.md](runtime-config.md#kill-switches)) |

Flags and runtime settings are read where the decision is made, with no `await`:

```python
from app.core import flag_enabled, runtime_setting

if flag_enabled("notes.word_count", user_id=user.id):
    ...
max_length = runtime_setting("notes.max_length", int)
```

An operator changes them at runtime with `python -m app.cli flag ...` and `setting ...`; every process sees the change within a second ([runtime-config.md](runtime-config.md)).

A route that needs a platform permission lists `require_platform_permission("<module>:<resource>.<action>")` from `app.modules.users` in its `dependencies`, after the rate limit and before `AdminIdempotent`, as the dependency of an admin route; a `sensitive` permission adds the step-up (403 `step_up_required`, [permissions.md](permissions.md#checking)). A route under `/orgs/{org_id}/...` lists `require_org_permission("<module>:<resource>.<action>")` from `app.modules.organizations` in the same place and takes `member: OrgMember`; a table that holds an organization's data carries `org_id` and a row-level security policy ([module-features.md](module-features.md#guarding-organization-routes)). A module never defines a role: it declares permissions, and the default roles that hold them, in `Permission` ([permissions.md](permissions.md), [organizations.md](organizations.md)).

A module's admin `router` is mounted under `<API_PREFIX>/admin/<module>`, outside the OpenAPI document, behind the core guard `admin_access`: a request without an admin access token gets 401, and a token of the public API too ([authentication.md → Admin session](authentication.md#admin-session), [ADR 0021](adr/0021-admin-session-audience-and-step-up.md)). Admin routes take the admin with `AdminUser`, mark idempotent writes with `AdminIdempotent` and key rate limits with `by_admin_user`, all from `app.modules.users`; `CurrentUser`, `Idempotent` and `by_user` read the public token and refuse an admin one. `AdminContribution.sign_in_router` is mounted under the same prefix without `admin_access`; it exists for the routes that start and end the admin session, which only `auth` has. Admin routes live in the module's `router/` package, one file per route like the public ones, and the package exports a second router `admin_router` next to `router` (`src/app/modules/permissions/router/__init__.py` is the example); `Module(admin=AdminContribution(router=admin_router))` passes it on. The module named `admin` is the one exception to the path: its admin router is mounted under `<API_PREFIX>/admin` itself (`GET /admin/manifest`); an app module never needs this. A module without public routes leaves `router` empty. The registry is `app.state.registry` in the API; the worker builds the same one at import. Design: [ADR 0020](adr/0020-module-contract-v2.md).

### Sidebar badges and admin jobs

A sidebar entry may show a count, and a module may offer a task for a manual start. Both are part of `AdminContribution`.

**Badge.** `AdminNavItem(..., badge="/admin/<module>/<path>")` is the path, relative to `API_PREFIX`, of a GET route of the module's own admin router that answers `{"count": 3, "tone": "destructive"}` (`tone`: `neutral`, `primary`, `success`, `warning` or `destructive`; a count of 0 hides the badge). `build_registry` stops the API and the worker with `RegistryError` when the path is not under the module's admin prefix (`/admin/<module>/`; `/admin/` for the module `admin`), holds `?`, `#`, a backslash or a space, or names no GET route of that router. The manifest carries the path in `nav[].badge` (`null` for an entry without one), and the admin shell polls it every 60 seconds while the tab is visible ([backend-contract.md → Admin manifest](../../frontend/documentation/backend-contract.md#admin-manifest)). The route checks its own permission: give it the entry's, and let it run one cheap count. List it before a route with a path parameter at the same level (`/dead-letters/badge` before `/dead-letters/{dead_letter_id}`), or the parameter takes `badge` as an id. `jobs` uses a badge for its open dead letters.

**Admin job.** `AdminJob(task, params, permission, label_key)` in `AdminContribution.jobs` declares a task that an admin may start by hand; `params` is the Pydantic model of its keyword arguments. The module `jobs` lists the declared jobs with the JSON Schema of `params` (`GET /admin/jobs/admin-jobs`) and starts one with `POST /admin/jobs/admin-jobs/{task name}/runs`. The start needs `jobs:job.manage` **and** the job's own `permission`, a step-up and a reason. The body's `params` must validate against the model (422 at `body.params.<name>` otherwise); the task then receives `params.model_dump(mode="json")` as keyword arguments, so they are ids and primitives like every task's ([outbox.md → Admin dispatches](outbox.md#admin-dispatches)). The audit event `jobs.job_started` names the task, never the parameters, because they may name people. No built-in module declares an `AdminJob` yet, so the page of manual starts is empty until an app module does.

### Entities and audit references

The audit search shows what an id in an event names. A module declares the kinds of its objects that others may name, and which keys of its audit `details` hold such an id ([ADR 0034](adr/0034-entity-references-and-audit-search.md)):

```python
from collections.abc import Mapping, Sequence

from app.core import AuditRef, EntityKind, EntityLabel

async def note_labels(db: AsyncSession, ids: Sequence[str]) -> Mapping[str, EntityLabel]:
    """The title of each existing note in `ids`; one query."""
    ...

module = Module(
    name="notes",
    ...,
    audit_events=AuditEventType,
    audit_failures=(AuditEventType.SHARE_REFUSED,),
    entities=(
        EntityKind(
            name="notes.note",
            read_permission="notes:note.read_any",
            resolve=note_labels,
        ),
    ),
    audit_refs=(AuditRef(key="note_id", kind="notes.note"),),
)
```

- `resolve(db, ids)` gets the ids of one page as strings and returns an `EntityLabel(label, description=None)` for each one it finds (`description` is an optional second line that tells entities of the same name apart; `users.user` gives the email); a string that is not an id of the kind is left out. It runs one query, through the module's crud. A kind without `resolve` is shown with its id only. A label is never personal data beyond what `read_permission` already shows.
- `read_permission` is a declared platform permission. The search resolves a label only for an admin who holds it; the admin frontend shows a link only then.
- `audit_columns` (`actor`, `target`, `org`) says which `audit_events` columns point at the kind. Only `users.user` (actor, target) and `organizations.organization` (org) use it; each column belongs to one kind.
- `AuditRef(key, kind, event_module=None)` applies to the declaring module's events. `event_module` names another module's events or `core` for the core's own: `auth` declares `session_id` of its events as `users.session`, `permissions` declares `assignment_id` of `core.platform_role_*` as `permissions.platform_role_assignment`. Each `(event module, key)` has one meaning.
- `audit_failures` lists the members of `audit_events` that record a failure (a refused login); the search's `outcome=failure` selects them.

The registry refuses a kind without the module's prefix or with an undeclared or organization-scope `read_permission`, a column claimed twice, a reference to an undeclared kind or module, a key with two meanings, and a failure that is not a member of the module's own enum.

## Step 11: the migration

Start the local database, apply the existing migrations, let Alembic compare the models with the database and write the revision, then check it:

```bash
docker compose -f compose.dev.yaml up -d --wait
export ENVIRONMENT=dev   # reads the DB_* variables from .env.local; PowerShell: $env:ENVIRONMENT = "dev"
uv run alembic upgrade head
uv run alembic revision --autogenerate -m "add_notes"
uv run alembic upgrade head
uv run alembic downgrade -1
uv run alembic upgrade head
uv run alembic check
```

Alembic connects as the owner `app_owner` with `DB_OWNER_PASSWORD` ([README → Quick start](../README.md#quick-start)); `uv run python -m app.cli --env dev db migrate` does the same as `upgrade head`. The new table needs no `GRANT`: the owner's default privileges give `app_rw` access ([database.md → Roles](database.md#roles)). Apply migrations to your local database only. The post-write hooks in `alembic.ini` run ruff `--fix` and `ruff format` on the new file, so it already follows the house style. Read it anyway: autogenerate misses some changes (renamed columns, data migrations, server defaults you want, the values of a `value_enum` CHECK constraint) and its output is a draft. The constraint names come from the naming convention and are written out with `op.f(...)`. The revision id and the date differ on your machine. The result for the example:

`alembic/versions/20261122_1923_a79585c2bce8_add_notes.py`:

```python
"""add_notes

Revision ID: a79585c2bce8
Revises: b799370af501
Create Date: 2026-11-22 19:23:17.341824+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a79585c2bce8"
down_revision: str | Sequence[str] | None = "b799370af501"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    # ### commands auto generated by Alembic - please adjust! ###
    op.create_table(
        "notes",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("word_count", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"],
            ["users.id"],
            name=op.f("fk_notes_owner_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_notes")),
    )
    op.create_index(
        "ix_notes_owner_id_id",
        "notes",
        ["owner_id", "id"],
        unique=False,
    )
    # ### end Alembic commands ###


def downgrade() -> None:
    """Downgrade schema."""
    # ### commands auto generated by Alembic - please adjust! ###
    op.drop_index("ix_notes_owner_id_id", table_name="notes")
    op.drop_table("notes")
    # ### end Alembic commands ###
```

Never edit an applied migration; add a new one. The downgrade must work, as the commands above prove.

## Step 12: the tests

Every new endpoint gets a happy path, a validation error, an auth failure, a not-found or conflict case and one test that proves the side effect. A test must fail without the change it covers. Put the tests in `tests/unit/modules/notes/` and `tests/integration/modules/notes/`, each with an `__init__.py` that holds a one-line docstring (ruff `D104`), for example `"""Unit tests for the notes module."""`. Module-specific fixtures go into a `conftest.py` in your folder; never edit the root `conftest.py`.

**Unit tests** need no Docker. Rule: if the code under test needs no database or Redis, it is a unit test.

`tests/unit/modules/notes/test_schemas_and_responses.py`:

```python
"""Notes schemas bound their input; `note_to_response` maps a note without I/O."""

import uuid
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from app.modules import MODULES
from app.modules.notes import module
from app.modules.notes.models import Note
from app.modules.notes.schemas import CreateNoteRequest, UpdateNoteRequest
from app.modules.notes.service import note_to_response


def test_the_module_is_registered() -> None:
    assert module in MODULES


@pytest.mark.parametrize(
    "payload",
    [
        {"title": ""},
        {"title": "x" * 201},
        {"title": "ok", "body": "x" * 10_001},
        {"title": "ok", "owner_id": str(uuid.uuid4())},
    ],
    ids=["empty title", "long title", "long body", "unknown field"],
)
def test_create_request_rejects_invalid_input(payload: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        CreateNoteRequest.model_validate(payload)


def test_create_request_defaults_to_an_empty_body() -> None:
    assert CreateNoteRequest(title="Groceries").body == ""


def test_update_request_leaves_omitted_fields_unset() -> None:
    request = UpdateNoteRequest.model_validate({"title": "New"})

    assert request.title == "New"
    assert request.body is None


def test_response_carries_the_note_without_orm_types() -> None:
    created = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
    note = Note(
        id=uuid.uuid4(),
        owner_id=uuid.uuid4(),
        title="Groceries",
        body="milk eggs",
        word_count=2,
        created_at=created,
        updated_at=created,
    )

    response = note_to_response(note)

    assert response.id == str(note.id)
    assert response.title == "Groceries"
    assert response.word_count == 2
    assert response.created_at == created
```

**Integration tests** run against Postgres and Redis Testcontainers (Docker must run). They use the shared helpers in `tests/helpers.py`:

| Helper | Use |
|---|---|
| `register_and_login(client, username=...)` | register and sign in; returns the access token |
| `bearer(token)` | the `Authorization` header |
| `Db` (the `db` fixture) | plain SQL for assertions: `scalar`, `rows`, `one`, `execute` |
| `run_task(client, task, *args)` | run a task outside a request, in-process |
| `redis_dump()`, `assert_nothing_personal_in_redis(...)` | prove what is, and is not, stored in Redis |
| `log_events(caplog, name)` | read structured log events |

Fixtures: `client` runs tasks in-process (a failing task fails the test), `redis_broker_client` leaves them in the Redis stream, `captured_emails` replaces the mailer. Registering a user needs `captured_emails`. The database is truncated before each test. Do not mock the database. Add a helper to `tests/helpers.py` instead of copying one into your test module.

`tests/integration/modules/notes/test_notes.py`:

```python
"""Integration tests for `/api/v1/notes`: CRUD, ownership and the word-count task.

Real PostgreSQL and Redis come from the integration fixtures. The task runs
in-process, so a count is stored before the request answers. `captured_emails`
is needed for register.
"""

import uuid

import pytest
from fastapi.testclient import TestClient

from app.modules.notes.tasks import count_words_task
from tests.helpers import (
    Db,
    assert_nothing_personal_in_redis,
    bearer,
    redis_dump,
    register_and_login,
    run_task,
)

NOTES = "/api/v1/notes"
SECRET_BODY = "dentist appointment on the third"


def _create(client: TestClient, token: str, title: str, body: str = "") -> str:
    r = client.post(NOTES, json={"title": title, "body": body}, headers=bearer(token))
    assert r.status_code == 201, r.text
    note_id: str = r.json()["id"]
    return note_id


@pytest.mark.usefixtures("captured_emails")
class TestCreateNote:
    def test_creates_a_note_and_counts_its_words(self, client: TestClient) -> None:
        token = register_and_login(client, username="alice")
        note_id = _create(client, token, "Groceries", "milk eggs  and\nflour")

        r = client.get(f"{NOTES}/{note_id}", headers=bearer(token))

        assert r.status_code == 200
        assert r.json()["title"] == "Groceries"
        assert r.json()["word_count"] == 4

    def test_rejects_an_empty_title(self, client: TestClient) -> None:
        token = register_and_login(client, username="alice")
        r = client.post(NOTES, json={"title": ""}, headers=bearer(token))

        assert r.status_code == 422
        assert r.json()["code"] == "validation_error"
        assert r.json()["errors"][0]["field"] == "title"

    def test_requires_authentication(self, client: TestClient) -> None:
        r = client.post(NOTES, json={"title": "x"})

        assert r.status_code == 401
        assert r.json()["code"] == "unauthorized"

    def test_queued_task_holds_the_note_id_and_no_content(
        self, redis_broker_client: TestClient
    ) -> None:
        token = register_and_login(redis_broker_client, username="alice")
        note_id = _create(redis_broker_client, token, "Appointment", SECRET_BODY)

        assert note_id.encode() in redis_dump()
        assert_nothing_personal_in_redis(SECRET_BODY, "Appointment")


@pytest.mark.usefixtures("captured_emails")
class TestOwnership:
    def test_lists_only_own_notes_newest_first(self, client: TestClient) -> None:
        alice = register_and_login(client, username="alice")
        bob = register_and_login(client, username="bob")
        _create(client, alice, "first")
        _create(client, alice, "second")
        _create(client, bob, "bobs")

        r = client.get(NOTES, headers=bearer(alice))

        assert [note["title"] for note in r.json()["items"]] == ["second", "first"]
        assert r.json()["next_cursor"] is None

    def test_answers_404_for_another_users_note(
        self, client: TestClient, db: Db
    ) -> None:
        alice = register_and_login(client, username="alice")
        bob = register_and_login(client, username="bob")
        note_id = _create(client, alice, "private")

        read = client.get(f"{NOTES}/{note_id}", headers=bearer(bob))
        write = client.patch(
            f"{NOTES}/{note_id}", json={"title": "mine now"}, headers=bearer(bob)
        )
        delete = client.delete(f"{NOTES}/{note_id}", headers=bearer(bob))

        assert [read.status_code, write.status_code, delete.status_code] == [404] * 3
        assert read.json()["code"] == "note_not_found"
        assert db.scalar("SELECT title FROM notes") == "private"

    def test_deletes_own_note(self, client: TestClient, db: Db) -> None:
        token = register_and_login(client, username="alice")
        note_id = _create(client, token, "gone")

        r = client.delete(f"{NOTES}/{note_id}", headers=bearer(token))

        assert r.status_code == 204
        assert db.scalar("SELECT count(*) FROM notes") == 0


@pytest.mark.usefixtures("captured_emails")
class TestCountWordsTask:
    def test_is_idempotent(self, client: TestClient, db: Db) -> None:
        token = register_and_login(client, username="alice")
        note_id = _create(client, token, "t", "one two three")

        run_task(client, count_words_task, note_id)
        run_task(client, count_words_task, note_id)

        assert db.scalar("SELECT word_count FROM notes") == 3

    def test_skips_a_note_that_was_deleted(self, client: TestClient) -> None:
        run_task(client, count_words_task, str(uuid.uuid4()))
```

## Step 13: regenerate the OpenAPI snapshot

Your routes change the API contract, so the snapshot test fails until you regenerate the committed document:

```bash
UPDATE_OPENAPI_SNAPSHOT=1 uv run pytest tests/unit/core/test_openapi_contract.py
```

Review the diff of `tests/unit/core/openapi_snapshot.json`: it must contain only your paths and schemas.

No other core file changes. The core tests read the tables and tasks from `Module.models` and `Module.tasks` and fail only when a table or task exists outside a registered module. To pin your module's own tables and task names, add a test like `tests/unit/modules/auth/test_module_contents.py`, with the helpers `module_tables` and `declared_tasks` from `tests/helpers.py`:

```python
from app.modules.notes import module
from tests.helpers import declared_tasks, module_tables


def test_declares_its_table_and_task() -> None:
    assert module_tables(module) == {"notes"}
    assert [t.task_name for t in declared_tasks(module.tasks)] == ["notes.count_words"]
```

Queued messages carry task names, so renaming a task strands them: choose the name once.

## Step 14: run the gates

```bash
uv run ruff check src tests run.py alembic
uv run ruff format --check src tests run.py alembic
uv run ty check
uv run pytest
```

`uv run pytest tests/unit --no-cov` is the fast loop without Docker. Then start `uv run python run.py dev`, open `http://localhost:8000/docs` and try the routes.

## What the tests enforce

| Test | Rule |
|---|---|
| `tests/unit/core/test_module_layout.py` | A module contains only the vocabulary files and a flat `templates/` folder (no `base.html`); `router` is always a flat package; `service`, `crud` and `schemas` are a file or a flat package, never both. |
| `tests/unit/core/test_import_direction.py` | Every module package is listed in `MODULES` under its folder name; modules import `app.core`, not its submodules; the core never imports `app.modules`; a module imports only modules listed before it. |
| `tests/unit/core/test_model_registry.py` | Importing `app.modules` registers exactly the tables of the modules' `models` files plus the core's own (`idempotency_keys`), without `ENVIRONMENT` and without reading settings; no other table exists; a declared `models` file maps at least one table. |
| `tests/unit/core/test_idempotency.py` | A route with `Idempotent` uses POST, PUT, PATCH or DELETE, takes no form body, has at least one `rate_limit` before the marker, lists the marker last in its `dependencies`, and its OpenAPI operation documents the header and the idempotency errors. |
| `tests/unit/core/test_openapi_contract.py` | Every module path is under the prefix; every module route declares problem-detail errors; the document equals the snapshot. |
| `tests/unit/core/test_taskiq_and_logging.py` | The worker serves exactly the core's tasks and the tasks of every `Module.tasks`, each name once; the scheduler finds every `schedule` label. |

## Docstrings and comments

House style ([AGENTS.md → Comments and docstrings](../AGENTS.md#comments-and-docstrings)), as in the example: English, Google-style docstrings with single backticks, `Args:`, `Returns:` and `Raises:` where they add something, and an inline comment only for a WHY the code cannot express. Public functions and classes need a docstring (ruff `D`, google convention); route docstrings are user-facing. No ADR, review or phase IDs in code: they belong in commit messages and ADRs.

## More features

Pagination, rate limits, idempotent routes and the other features a module can use are in [Module features](module-features.md).
