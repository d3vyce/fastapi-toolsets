"""Tests for ``PathDependency`` and ``BodyDependency``: signature and fetching."""

import datetime
import decimal
import inspect
import uuid
from collections.abc import AsyncGenerator, Callable
from datetime import UTC
from typing import Annotated, Any, cast, get_args

import pytest
from fastapi import FastAPI
from fastapi.params import Depends
from sqlalchemy import BigInteger, DateTime, Integer, Numeric, Time
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from fastapi_toolsets.crud import CrudFactory
from fastapi_toolsets.dependencies import (
    BodyDependency,
    PathDependency,
    _session_depends,
    _value_check,
)
from fastapi_toolsets.exceptions import NotFoundError, init_exceptions_handlers
from fastapi_toolsets.pytest import create_async_client

from .conftest import (
    Event,
    IntRole,
    Role,
    RoleCreate,
    RoleCrud,
    User,
    create_role,
    create_user,
    raises_if,
)


async def mock_get_db() -> AsyncGenerator[AsyncSession, None]:
    """Session dependency stand-in; the tests pass the session explicitly."""
    yield None  # type: ignore[misc]  # ty:ignore[invalid-yield]


MockSessionDep = Annotated[AsyncSession, Depends(mock_get_db)]
_UncachedSessionDep = Annotated[AsyncSession, Depends(mock_get_db, use_cache=False)]
_AnnotatedNoDepends = Annotated[AsyncSession, "not_a_depends"]


def _path(**kwargs: Any) -> Any:
    """``PathDependency`` on ``User.id`` with the default session dep."""
    return PathDependency(User, User.id, session_dep=mock_get_db, **kwargs)


def _body(**kwargs: Any) -> Any:
    """``BodyDependency`` on ``User.id`` bound to the ``user_id`` body field."""
    return BodyDependency(
        User, User.id, session_dep=mock_get_db, body_field="user_id", **kwargs
    )


def _signature(dep: Any) -> inspect.Signature:
    return inspect.signature(dep.dependency)


async def _user_with_role(session: AsyncSession) -> User:
    role = await create_role(session, "load_opts_role")
    user = await create_user(session, "load_opts", role_id=role.id)
    session.expunge_all()
    return user


def _alias_depends(alias: Any) -> Depends:
    """The ``Depends`` object of an ``Annotated`` alias."""
    return get_args(alias)[1]


@pytest.mark.parametrize(
    ("session_dep", "expected"),
    [
        (mock_get_db, mock_get_db),
        (_AnnotatedNoDepends, _AnnotatedNoDepends),
    ],
    ids=["plain_callable", "annotated_without_depends"],
)
def test_session_depends_wraps_other_values(session_dep: Any, expected: Any):
    """Anything but ``Annotated[..., Depends(fn)]`` is wrapped in a new ``Depends``."""
    depends = _session_depends(session_dep)

    assert isinstance(depends, Depends) and depends.dependency is expected


@pytest.mark.parametrize("alias", [MockSessionDep, _UncachedSessionDep])
def test_session_depends_reuses_the_annotated_depends(alias: Any):
    """The alias's own ``Depends`` is reused, so its options are kept."""
    assert _session_depends(alias) is _alias_depends(alias)


class TestSignature:
    """Both factories expose a lookup parameter and a ``session`` parameter."""

    @pytest.mark.parametrize(
        ("dep", "param", "annotation"),
        [
            (
                PathDependency(Role, Role.id, session_dep=mock_get_db),
                "role_id",
                uuid.UUID,
            ),
            (
                PathDependency(
                    Role, Role.id, session_dep=mock_get_db, param_name="role_uuid"
                ),
                "role_uuid",
                uuid.UUID,
            ),
            (
                PathDependency(User, User.username, session_dep=mock_get_db),
                "user_username",
                str,
            ),
            (
                BodyDependency(
                    Role, Role.id, session_dep=mock_get_db, body_field="role_id"
                ),
                "role_id",
                uuid.UUID,
            ),
            (
                BodyDependency(
                    User, User.id, session_dep=mock_get_db, body_field="user_uuid"
                ),
                "user_uuid",
                uuid.UUID,
            ),
        ],
        ids=[
            "path/default_name",
            "path/custom_name",
            "path/string_field",
            "body/role_id",
            "body/custom_field",
        ],
    )
    def test_lookup_param_and_session(self, dep: Any, param: str, annotation: type):
        """The param is named after the model field (or the override) and typed by it."""
        assert isinstance(dep, Depends)
        sig = _signature(dep)

        assert set(sig.parameters) == {param, "session"}
        assert sig.parameters[param].annotation is annotation
        assert sig.parameters["session"].annotation is AsyncSession
        assert isinstance(sig.parameters["session"].default, Depends)
        assert sig.parameters["session"].default.dependency is mock_get_db

    @pytest.mark.parametrize(
        "dep",
        [
            PathDependency(Role, Role.id, session_dep=_UncachedSessionDep),
            BodyDependency(
                Role, Role.id, session_dep=_UncachedSessionDep, body_field="role_id"
            ),
        ],
        ids=["path", "body"],
    )
    def test_annotated_session_dep_keeps_its_depends(self, dep: Any):
        """``Annotated[AsyncSession, Depends(fn, ...)]`` injects that same ``Depends``."""
        assert isinstance(dep, Depends)
        session = _signature(dep).parameters["session"]

        assert session.default is _alias_depends(_UncachedSessionDep)
        assert session.default.use_cache is False


class TestFetch:
    """The generated dependency fetches one row by the lookup parameter."""

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "make_dep",
        [
            lambda dep: PathDependency(Role, Role.id, session_dep=dep),
            lambda dep: BodyDependency(
                Role, Role.id, session_dep=dep, body_field="role_id"
            ),
        ],
        ids=["path", "body"],
    )
    @pytest.mark.parametrize(
        "session_dep", [mock_get_db, MockSessionDep], ids=["plain", "annotated"]
    )
    async def test_fetches_row_by_field(
        self, db_session: AsyncSession, make_dep: Callable[..., Any], session_dep: Any
    ):
        role = await RoleCrud.create(db_session, RoleCreate(name="test_role"))
        dep = make_dep(session_dep)

        result = await dep.dependency(session=db_session, role_id=role.id)

        assert result.id == role.id
        assert result.name == "test_role"

    @pytest.mark.anyio
    async def test_bare_crud_leaves_relation_unloaded(self, db_session: AsyncSession):
        """Baseline for the load-option tests: without options nothing is eager-loaded."""
        user = await _user_with_role(db_session)

        result = await _path().dependency(session=db_session, user_id=user.id)

        assert "role" in sa_inspect(result).unloaded

    @pytest.mark.anyio
    @pytest.mark.parametrize("factory", [_path, _body], ids=["path", "body"])
    @pytest.mark.parametrize("option", ["load_options", "crud"])
    async def test_load_options_and_crud_eager_load(
        self, db_session: AsyncSession, factory: Callable[..., Any], option: str
    ):
        """Both ``load_options=`` and a configured ``crud=`` eager-load the relation."""
        user = await _user_with_role(db_session)
        eager = [selectinload(User.role)]
        value: Any = eager
        if option == "crud":
            value = CrudFactory(User, default_load_options=eager)
        dep = factory(**{option: value})

        result = await dep.dependency(session=db_session, user_id=user.id)

        assert "role" not in sa_inspect(result).unloaded
        assert result.role.name == "load_opts_role"

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("model", "field", "value"),
        [
            (IntRole, IntRole.id, 2**31),
            (Event, Event.occurred_at, datetime.datetime(2024, 1, 1, tzinfo=UTC)),
        ],
        ids=["integer-out-of-range", "aware-on-naive-datetime"],
    )
    async def test_a_value_the_column_cannot_hold_is_not_found(
        self, model: Any, field: Any, value: Any
    ):
        """No row can match, so the dependency answers 404 without a query."""
        dep = PathDependency(model, field, session_dep=mock_get_db, param_name="key")

        with pytest.raises(NotFoundError):
            await dep.dependency(session=cast(AsyncSession, None), key=value)

    @pytest.mark.parametrize(
        ("col_type", "value", "rejected"),
        [
            (Integer(), 2**31 - 1, False),
            (Integer(), 2**31, True),
            (BigInteger(), 2**31, False),
            (DateTime(), datetime.datetime(2024, 1, 1, tzinfo=UTC), True),
            (DateTime(timezone=True), datetime.datetime(2024, 1, 1), False),
            (Time(), datetime.time(10, tzinfo=UTC), False),
            (Time(timezone=True), datetime.time(10), True),
            (ARRAY(Integer()), [1, 2], False),
            (Numeric(5, 2), decimal.Decimal("1.235"), False),
        ],
    )
    def test_only_values_the_database_rejects_are_checked(
        self, col_type: Any, value: Any, rejected: bool
    ):
        check = _value_check(col_type)

        with raises_if(ValueError, rejected):
            if check is not None:
                check(value)

    def test_crud_bound_to_another_model_is_rejected(self):
        """A crud= for a different model would silently query the wrong table.

        ``ty`` rejects this statically; the runtime guard covers untyped callers.
        """
        with pytest.raises(ValueError, match="bound to Role, not User"):
            _path(crud=cast(Any, RoleCrud))


def _app(session: AsyncSession) -> FastAPI:
    """An app reading ``user_id`` from the path on GET and from the body on POST."""

    async def get_db() -> AsyncGenerator[AsyncSession, None]:
        yield session

    app = init_exceptions_handlers(FastAPI())
    by_path = PathDependency(User, User.id, session_dep=get_db)
    by_body = BodyDependency(User, User.id, session_dep=get_db, body_field="user_id")

    @app.get("/users/{user_id}")
    async def read(user: User = by_path) -> dict[str, str]:
        return {"username": user.username}

    @app.post("/assign")
    async def assign(user: User = by_body) -> dict[str, str]:
        return {"username": user.username}

    return app


class TestHttp:
    """Through a real app, each factory reads its value where it is documented."""

    @staticmethod
    async def _request(client: Any, where: str, user_id: uuid.UUID) -> Any:
        if where == "path":
            return await client.get(f"/users/{user_id}")
        return await client.post("/assign", json={"user_id": str(user_id)})

    @pytest.mark.anyio
    @pytest.mark.parametrize("where", ["path", "body"])
    async def test_fetches_the_row_or_answers_404(
        self, db_session: AsyncSession, where: str
    ):
        user = await create_user(db_session, "http")

        async with create_async_client(_app(db_session)) as client:
            found = await self._request(client, where, user.id)
            missing = await self._request(client, where, uuid.uuid4())

        assert found.status_code == 200
        assert found.json() == {"username": "http"}
        assert missing.status_code == 404

    @pytest.mark.anyio
    async def test_a_body_field_sent_in_the_query_is_rejected(
        self, db_session: AsyncSession
    ):
        user = await create_user(db_session, "http")

        async with create_async_client(_app(db_session)) as client:
            response = await client.post("/assign", params={"user_id": str(user.id)})

        assert response.status_code == 422

    def test_openapi_documents_each_location(self):
        schema = _app(cast(AsyncSession, None)).openapi()
        read = schema["paths"]["/users/{user_id}"]["get"]
        assign = schema["paths"]["/assign"]["post"]
        ref = assign["requestBody"]["content"]["application/json"]["schema"]["$ref"]
        body = schema["components"]["schemas"][ref.rsplit("/", 1)[1]]

        assert [(p["name"], p["in"]) for p in read["parameters"]] == [
            ("user_id", "path")
        ]
        assert "parameters" not in assign
        assert list(body["properties"]) == ["user_id"]
