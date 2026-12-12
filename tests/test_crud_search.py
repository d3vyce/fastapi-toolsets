"""Tests for pagination, search, facets, filter_by, ordering and the params dependencies."""

import base64
import datetime
import decimal
import inspect
import uuid
from typing import Any

import pytest
from pydantic import BaseModel
from sqlalchemy import (
    BigInteger,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Time,
    Uuid,
    and_,
    select,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    aliased,
    mapped_column,
    relationship,
    selectinload,
)
from sqlalchemy.sql.elements import UnaryExpression

from fastapi_toolsets._orm import joined_tables
from fastapi_toolsets.crud import (
    CrudFactory,
    InvalidFacetFilterError,
    InvalidFacetValueError,
    InvalidSearchColumnError,
    SearchConfig,
    UnsupportedFacetTypeError,
    get_searchable_fields,
)
from fastapi_toolsets.crud.factory import _CursorDirection, _encode_cursor
from fastapi_toolsets.crud.search import (
    _EMPTY_PLAN,
    _coerce_bool,
    _coercer,
    _facet_rows,
    build_filter_by,
    build_search_filters,
    build_search_plan,
    facet_keys,
)
from fastapi_toolsets.exceptions import (
    ApiException,
    InvalidCursorError,
    InvalidOrderFieldError,
    NoSearchableFieldsError,
)
from fastapi_toolsets.schemas import (
    CursorPagination,
    OffsetPagination,
    PaginationType,
    PydanticBase,
)

from .conftest import (
    Article,
    ArticleCreate,
    ArticleCrud,
    ArticleRead,
    Color,
    Event,
    EventCreate,
    EventCrud,
    EventDateCursorCrud,
    EventDateTimeCursorCrud,
    EventRead,
    IntRole,
    IntRoleCreate,
    IntRoleCursorCrud,
    IntRoleRead,
    Order,
    OrderCreate,
    OrderCrud,
    OrderRead,
    OrderStatus,
    Permission,
    Post,
    PostCrud,
    PostWithTagsRead,
    Product,
    ProductCreate,
    ProductCrud,
    ProductNumericCursorCrud,
    ProductRead,
    Role,
    RoleCreate,
    RoleCrud,
    RoleCursorCrud,
    RoleRead,
    Tag,
    User,
    UserCreate,
    UserCrud,
    UserCursorCrud,
    UserRead,
    UserWithRoleRead,
    capture_sql,
    create_role,
    create_user,
    created_tables,
    post_tags,
    raises_if,
    selects,
)

# Models only compiled to SQL, never created in the database.


class _LocalBase(DeclarativeBase):
    pass


class _Node(_LocalBase):
    __tablename__ = "nodes"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("nodes.id"))

    children: Mapped[list["_Node"]] = relationship()
    parent: Mapped["_Node | None"] = relationship(
        remote_side=lambda: _Node.id, viewonly=True
    )


class _Shelf(_LocalBase):
    __tablename__ = "shelves"

    id: Mapped[int] = mapped_column(primary_key=True)

    active_books: Mapped[list["_Book"]] = relationship(
        primaryjoin=lambda: and_(_Shelf.id == _Book.shelf_id, _Book.title != "old"),
        viewonly=True,
    )


class _Book(_LocalBase):
    __tablename__ = "books"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str]
    shelf_id: Mapped[int] = mapped_column(ForeignKey("shelves.id"))


class _CompositeOrder(_LocalBase):
    __tablename__ = "composite_orders"

    a: Mapped[int] = mapped_column(primary_key=True)
    b: Mapped[int] = mapped_column(primary_key=True)

    lines: Mapped[list["_Line"]] = relationship()


class _Line(_LocalBase):
    __tablename__ = "order_lines"
    __table_args__ = (
        ForeignKeyConstraint(
            ["order_a", "order_b"], ["composite_orders.a", "composite_orders.b"]
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    sku: Mapped[str]
    order_a: Mapped[int]
    order_b: Mapped[int]


class _Counter(_LocalBase):
    __tablename__ = "counters"

    id: Mapped[int] = mapped_column(primary_key=True)
    value: Mapped[int]


class _Ranked(_LocalBase):
    __tablename__ = "ranked"
    __table_args__ = (Index("ranked_code", "code", unique=True),)

    id: Mapped[int] = mapped_column(primary_key=True)
    score: Mapped[int]
    rank: Mapped[int] = mapped_column(unique=True)
    code: Mapped[int]


class _Sparse(_LocalBase):
    __tablename__ = "sparse"

    id: Mapped[int] = mapped_column(primary_key=True)
    score: Mapped[int | None]
    rank: Mapped[int | None] = mapped_column(unique=True)


class _Measure(_LocalBase):
    __tablename__ = "measures"

    id: Mapped[int] = mapped_column(primary_key=True)
    amount: Mapped[decimal.Decimal] = mapped_column(Numeric)
    ratio: Mapped[float] = mapped_column(Float)


class _Ticket(_LocalBase):
    __tablename__ = "tickets"

    code: Mapped[str] = mapped_column(String(20), primary_key=True)
    priority: Mapped[int]


class _Writer(_LocalBase):
    __tablename__ = "writers"

    id: Mapped[int] = mapped_column(primary_key=True)
    name_: Mapped[str] = mapped_column("name")


class _Draft(_LocalBase):
    __tablename__ = "drafts"

    id: Mapped[int] = mapped_column(primary_key=True)
    title_: Mapped[str] = mapped_column("title")
    writer_id: Mapped[int] = mapped_column(ForeignKey("writers.id"))

    writer: Mapped[_Writer] = relationship()


class _Reserved(_LocalBase):
    __tablename__ = "reserved"

    id: Mapped[int] = mapped_column(primary_key=True)
    search: Mapped[str]
    order: Mapped[int]


class _Team(_LocalBase):
    __tablename__ = "teams"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]

    players: Mapped[list["_Player"]] = relationship()


class _Player(_LocalBase):
    __tablename__ = "players"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id"))


class _Match(_LocalBase):
    __tablename__ = "matches"

    id: Mapped[int] = mapped_column(primary_key=True)
    home_id: Mapped[int] = mapped_column(ForeignKey("teams.id"))
    away_id: Mapped[int] = mapped_column(ForeignKey("teams.id"))

    home: Mapped[_Team] = relationship(foreign_keys=[home_id])
    away: Mapped[_Team] = relationship(foreign_keys=[away_id])


class _Crate(_LocalBase):
    __tablename__ = "crates"

    id: Mapped[int] = mapped_column(primary_key=True)
    sizes: Mapped[list[int]] = mapped_column(ARRAY(Integer))


def _sql(model, filters) -> str:
    return str(select(*model.__mapper__.primary_key).where(*filters))


# Schemas and crud classes


class _PostTitle(PydanticBase):
    id: uuid.UUID
    title: str


class _TicketRead(PydanticBase):
    code: str
    priority: int


class _PermissionRead(PydanticBase):
    subject: str
    action: str


class _MatchRead(PydanticBase):
    id: int


class _CrateRead(PydanticBase):
    id: int


class _NodeRead(PydanticBase):
    id: int


class _UserFilter(BaseModel):
    username: str | None = None
    is_active: bool | None = None


UserSearchCrud = CrudFactory(
    User,
    searchable_fields=[User.username, (User.role, Role.name)],
    facet_fields=[User.is_active, (User.role, Role.name), (User.role, Role.id)],
    order_fields=[User.username, (User.role, Role.name)],
    cursor_column=User.id,
)
PostTagSearchCrud = CrudFactory(
    Post, searchable_fields=[Post.title, (Post.tags, Tag.name)], cursor_column=Post.id
)
PostTagAuthorCursorCrud = CrudFactory(
    Post,
    searchable_fields=[Post.title, (Post.tags, Tag.name)],
    cursor_column=Post.author_id,
)
PostFacetCrud = CrudFactory(
    Post,
    searchable_fields=[Post.title],
    facet_fields=[Post.is_published, (Post.tags, Tag.name), (Post.tags, Tag.id)],
    cursor_column=Post.id,
)
PermissionFacetCrud = CrudFactory(Permission, facet_fields=[Permission.action])
OrderFacetCrud = CrudFactory(
    Order,
    facet_fields=[Order.status, Order.priority, Order.color],
    cursor_column=Order.id,
)
ArticleFacetCrud = CrudFactory(Article, facet_fields=[Article.labels])
ArticleJsonCrud = CrudFactory(Article, facet_fields=[Article.metadata_])

_POST_COUNT = 10


async def _users(session: AsyncSession, *names: str, role: Role | None = None):
    role_id = role.id if role else None
    return [await create_user(session, name, role_id=role_id) for name in names]


async def _roles(session: AsyncSession, count: int) -> list[Role]:
    return [await create_role(session, f"role{i:02d}") for i in range(count)]


async def _posts_with_tags(session: AsyncSession) -> None:
    """10 posts, each with 3 tags whose names all contain "shared"."""
    author, *_ = await _users(session, "fanout")
    for i in range(_POST_COUNT):
        tags = [Tag(name=f"shared-{i}-{j}") for j in range(3)]
        session.add_all(tags)
        session.add(Post(title=f"post{i:02d}", author_id=author.id, tags=tags))
    await session.flush()


async def _orders(session: AsyncSession) -> None:
    for name, status, priority, color in (
        ("order-1", OrderStatus.PENDING, 1, Color.RED),
        ("order-2", OrderStatus.SHIPPED, 3, Color.BLUE),
        ("order-3", OrderStatus.CANCELLED, 1, Color.RED),
    ):
        await OrderCrud.create(
            session,
            OrderCreate(name=name, status=status, priority=priority, color=color),
        )


async def _league(session: AsyncSession, *players: tuple[str, int]) -> None:
    """Teams ab, bc, ca, *players* as (name, team), matches ab-bc, ca-ab, bc-ca."""
    session.add_all(_Team(id=i, name=name) for i, name in enumerate(["ab", "bc", "ca"]))
    await session.flush()
    session.add_all(
        _Player(id=i, name=name, team_id=team) for i, (name, team) in enumerate(players)
    )
    session.add_all(
        _Match(id=i, home_id=h, away_id=a)
        for i, (h, a) in enumerate([(0, 1), (2, 0), (1, 2)])
    )
    await session.commit()


async def _products(session: AsyncSession, count: int) -> None:
    """Products p0, p1, ... priced 1.99, 2.99, ..."""
    for i in range(count):
        await ProductCrud.create(
            session, ProductCreate(name=f"p{i}", price=decimal.Decimal(f"{i + 1}.99"))
        )


async def _events(session: AsyncSession, count: int) -> None:
    """Events e0, e1, ... an hour and a day apart from 2024-01-01."""
    base = datetime.datetime(2024, 1, 1)
    for i in range(count):
        await EventCrud.create(
            session,
            EventCreate(
                name=f"e{i}",
                occurred_at=base + datetime.timedelta(hours=i),
                scheduled_date=datetime.date(2024, 1, i + 1),
            ),
        )


def _aggregates(statements: list[str]) -> list[str]:
    return [sql for sql in statements if "array_agg" in sql]


async def _paginate(crud, method: str, session: AsyncSession, **kwargs):
    return await getattr(crud, f"{method}_paginate")(session, **kwargs)


_methods = pytest.mark.parametrize("method", ["offset", "cursor"])


def _paging(method: str) -> dict[str, Any]:
    """The first-page argument of the *method* params dependency."""
    return {"page": 1} if method == "offset" else {"cursor": None}


class TestOffsetPaginate:
    """Pages, totals and has_more."""

    @pytest.mark.anyio
    async def test_pages_carry_the_total_and_has_more(self, db_session):
        roles = await _roles(db_session, 12)

        first = await RoleCrud.offset_paginate(
            db_session, items_per_page=5, order_by=Role.name, schema=RoleRead
        )
        last = await RoleCrud.offset_paginate(
            db_session, page=3, items_per_page=5, order_by=Role.name, schema=RoleRead
        )
        beyond = await RoleCrud.offset_paginate(
            db_session, page=9, items_per_page=5, schema=RoleRead
        )
        filtered = await RoleCrud.offset_paginate(
            db_session, filters=[Role.name < "role03"], schema=RoleRead
        )

        assert isinstance(first.pagination, OffsetPagination)
        assert [r.id for r in first.data] == [r.id for r in roles[:5]]
        assert first.pagination.total_count == 12 and first.pagination.has_more
        assert first.pagination.page == 1 and first.pagination.items_per_page == 5
        assert [r.id for r in last.data] == [roles[10].id, roles[11].id]
        assert not last.pagination.has_more and last.pagination.total_count == 12
        assert beyond.data == [] and beyond.pagination.total_count == 12
        assert filtered.pagination.total_count == 3

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("count", "has_more"), [(5, False), (10, False), (15, True)]
    )
    async def test_without_a_total_an_extra_row_sets_has_more(
        self, db_session, count, has_more
    ):
        await _roles(db_session, count)

        result = await RoleCrud.offset_paginate(
            db_session, items_per_page=10, include_total=False, schema=RoleRead
        )

        assert result.pagination.total_count is None
        assert result.pagination.has_more is has_more
        assert len(result.data) == min(count, 10)

    @pytest.mark.anyio
    async def test_a_short_page_gives_the_total_without_a_count(
        self, engine, db_session
    ):
        await _roles(db_session, 3)

        with capture_sql(engine) as statements:
            short = await RoleCrud.offset_paginate(db_session, schema=RoleRead)
        with capture_sql(engine) as counted:
            beyond = await RoleCrud.offset_paginate(db_session, page=5, schema=RoleRead)

        assert short.pagination.total_count == 3 and len(statements) == 1
        assert beyond.pagination.total_count == 3
        assert any("count(" in sql for sql in counted)

    @pytest.mark.anyio
    async def test_schema_filters_the_fields(self, db_session):
        await _users(db_session, "alice")

        result = await UserCrud.offset_paginate(db_session, schema=UserRead)

        assert result.data[0].username == "alice"
        assert not hasattr(result.data[0], "email")


class TestCursorPaginate:
    """Forward and backward traversal, and the cursor column types."""

    @pytest.mark.anyio
    async def test_traversal_visits_every_row_once(self, db_session):
        roles = await _roles(db_session, 9)
        seen: list[uuid.UUID] = []
        cursor = None

        for _ in range(9):
            page = await RoleCursorCrud.cursor_paginate(
                db_session, cursor=cursor, items_per_page=4, schema=RoleRead
            )
            seen += [r.id for r in page.data]
            cursor = page.pagination.next_cursor
            if cursor is None:
                break

        assert isinstance(page.pagination, CursorPagination)
        assert sorted(seen) == sorted(r.id for r in roles)
        assert not page.pagination.has_more and len(page.data) == 1

    @pytest.mark.anyio
    async def test_prev_cursor_walks_back_to_the_same_pages(self, db_session):
        await _roles(db_session, 9)

        page1 = await RoleCursorCrud.cursor_paginate(
            db_session, items_per_page=3, schema=RoleRead
        )
        page2 = await RoleCursorCrud.cursor_paginate(
            db_session,
            cursor=page1.pagination.next_cursor,
            items_per_page=3,
            schema=RoleRead,
        )
        page3 = await RoleCursorCrud.cursor_paginate(
            db_session,
            cursor=page2.pagination.next_cursor,
            items_per_page=3,
            schema=RoleRead,
        )
        back2 = await RoleCursorCrud.cursor_paginate(
            db_session,
            cursor=page3.pagination.prev_cursor,
            items_per_page=3,
            schema=RoleRead,
        )
        back1 = await RoleCursorCrud.cursor_paginate(
            db_session,
            cursor=back2.pagination.prev_cursor,
            items_per_page=3,
            schema=RoleRead,
        )

        assert page1.pagination.prev_cursor is None
        assert page3.pagination.next_cursor is None
        assert [r.id for r in back2.data] == [r.id for r in page2.data]
        assert back2.pagination.prev_cursor is not None
        assert back2.pagination.next_cursor is not None
        assert [r.id for r in back1.data] == [r.id for r in page1.data]
        assert back1.pagination.prev_cursor is None

    @pytest.mark.anyio
    async def test_going_back_before_the_first_row_is_empty(self, db_session):
        await IntRoleCursorCrud.create(db_session, IntRoleCreate(name="only"))
        before_all = _encode_cursor(0, direction=_CursorDirection.PREV)

        empty = await IntRoleCursorCrud.cursor_paginate(
            db_session, cursor=before_all, schema=IntRoleRead
        )
        nothing = await RoleCursorCrud.cursor_paginate(db_session, schema=RoleRead)

        assert empty.data == []
        assert empty.pagination.next_cursor is None
        assert empty.pagination.prev_cursor is None
        assert nothing.data == [] and not nothing.pagination.has_more

    @pytest.mark.anyio
    async def test_order_by_and_load_options_apply(self, db_session):
        role = await RoleCrud.create(db_session, RoleCreate(name="manager"))
        await _users(db_session, "c", "a", "b", role=role)

        result = await UserCursorCrud.cursor_paginate(
            db_session,
            order_by=User.username.desc(),
            load_options=[selectinload(User.role)],
            schema=UserWithRoleRead,
        )

        assert all(u.role is not None for u in result.data)
        assert len(result.data) == 3

    @pytest.mark.anyio
    @pytest.mark.parametrize("kind", ["integer", "datetime", "date", "numeric"])
    async def test_cursor_values_round_trip_for_each_column_type(
        self, db_session, kind
    ):
        if kind == "integer":
            for i in range(5):
                await IntRoleCursorCrud.create(db_session, IntRoleCreate(name=f"r{i}"))
        elif kind == "numeric":
            await _products(db_session, 5)
        else:
            await _events(db_session, 5)
        crud, schema = {
            "integer": (IntRoleCursorCrud, IntRoleRead),
            "datetime": (EventDateTimeCursorCrud, EventRead),
            "date": (EventDateCursorCrud, EventRead),
            "numeric": (ProductNumericCursorCrud, ProductRead),
        }[kind]

        page1 = await crud.cursor_paginate(db_session, items_per_page=3, schema=schema)
        page2 = await crud.cursor_paginate(
            db_session,
            cursor=page1.pagination.next_cursor,
            items_per_page=3,
            schema=schema,
        )

        assert len(page1.data) == 3 and page1.pagination.has_more
        assert len(page2.data) == 2 and not page2.pagination.has_more
        assert {e.id for e in page1.data}.isdisjoint({e.id for e in page2.data})

    @pytest.mark.anyio
    async def test_rows_sharing_a_cursor_value_are_all_visited(self, db_session):
        tied = datetime.datetime(2024, 1, 1)
        for i, hour in enumerate([0, 1, 1, 1, 2]):
            await EventCrud.create(
                db_session,
                EventCreate(
                    name=f"e{i}",
                    occurred_at=tied + datetime.timedelta(hours=hour),
                    scheduled_date=datetime.date(2024, 1, 1),
                ),
            )

        forward: list[uuid.UUID] = []
        page = None
        cursor = None
        for _ in range(6):
            page = await EventDateTimeCursorCrud.cursor_paginate(
                db_session, cursor=cursor, items_per_page=1, schema=EventRead
            )
            forward += [e.id for e in page.data]
            cursor = page.pagination.next_cursor
            if cursor is None:
                break

        backward: list[uuid.UUID] = []
        assert page is not None
        cursor = page.pagination.prev_cursor
        while cursor is not None:
            page = await EventDateTimeCursorCrud.cursor_paginate(
                db_session, cursor=cursor, items_per_page=1, schema=EventRead
            )
            backward += [e.id for e in page.data]
            cursor = page.pagination.prev_cursor

        assert len(forward) == len(set(forward)) == 5
        assert backward == forward[-2::-1]

    @pytest.mark.anyio
    async def test_a_string_primary_key_resumes_ties(self, engine):
        crud = CrudFactory(_Ticket, cursor_column=_Ticket.priority)
        async with (
            created_tables(engine, _LocalBase.metadata),
            async_sessionmaker(engine, expire_on_commit=False)() as session,
        ):
            session.add_all(
                _Ticket(code=code, priority=priority)
                for code, priority in [("a", 1), ("c", 2), ("b", 2), ("d", 3)]
            )
            await session.commit()

            forward: list[str] = []
            cursor = None
            for _ in range(5):
                page = await crud.cursor_paginate(
                    session, cursor=cursor, items_per_page=1, schema=_TicketRead
                )
                forward += [t.code for t in page.data]
                cursor = page.pagination.next_cursor
                if cursor is None:
                    break

            back = await crud.cursor_paginate(
                session,
                cursor=page.pagination.prev_cursor,
                items_per_page=2,
                schema=_TicketRead,
            )

        assert forward == ["a", "b", "c", "d"]
        assert [t.code for t in back.data] == ["b", "c"]

    @pytest.mark.anyio
    @pytest.mark.parametrize("size", [1, 2, 3, 10])
    @pytest.mark.parametrize(
        ("column", "joined"), [("score", False), ("score", True), ("rank", False)]
    )
    async def test_null_cursor_values_come_last_both_ways(
        self, engine, column, joined, size
    ):
        cursor_column = getattr(_Sparse, column)
        crud = CrudFactory(_Sparse, cursor_column=cursor_column)
        values = {
            "score": [2, None, 1, None, 2, 3, None],
            "rank": [5, None, 1, None, 3, 2, None],
        }[column]
        expected = sorted(
            range(1, len(values) + 1),
            key=lambda i: (values[i - 1] is None, values[i - 1] or 0, i),
        )
        other = aliased(_Sparse)
        # A raw join counts as repeating rows, which pages by grouped keys.
        joins: Any = [(other, other.id == _Sparse.id)] if joined else None

        async def page(cursor: str | None) -> Any:
            return await crud.cursor_paginate(
                session,
                cursor=cursor,
                joins=joins,
                items_per_page=size,
                schema=_NodeRead,
            )

        async with (
            created_tables(engine, _LocalBase.metadata),
            async_sessionmaker(engine, expire_on_commit=False)() as session,
        ):
            session.add_all(
                _Sparse(id=i, **{column: v}) for i, v in enumerate(values, start=1)
            )
            await session.commit()

            forward: list[list[int]] = []
            current = await page(None)
            forward.append([n.id for n in current.data])
            while current.pagination.next_cursor is not None:
                current = await page(current.pagination.next_cursor)
                forward.append([n.id for n in current.data])
            backward: list[list[int]] = []
            while current.pagination.prev_cursor is not None:
                current = await page(current.pagination.prev_cursor)
                backward.append([n.id for n in current.data])

        assert [i for ids in forward for i in ids] == expected
        assert backward == forward[-2::-1]

    @pytest.mark.anyio
    async def test_a_forward_page_reads_the_null_rows_apart(self, engine):
        """No IS NULL in the keyset, so a ``(column, pk)`` index serves it."""
        crud = CrudFactory(_Sparse, cursor_column=_Sparse.score)

        async with (
            created_tables(engine, _LocalBase.metadata),
            async_sessionmaker(engine, expire_on_commit=False)() as session,
        ):
            session.add_all(
                _Sparse(id=i, score=v) for i, v in enumerate([1, 2, 3, None], start=1)
            )
            await session.commit()

            first = await crud.cursor_paginate(
                session, items_per_page=1, schema=_NodeRead
            )
            with capture_sql(engine) as within:
                second = await crud.cursor_paginate(
                    session,
                    cursor=first.pagination.next_cursor,
                    items_per_page=1,
                    schema=_NodeRead,
                )
            with capture_sql(engine) as crossing:
                last = await crud.cursor_paginate(
                    session,
                    cursor=second.pagination.next_cursor,
                    items_per_page=2,
                    schema=_NodeRead,
                )

        assert [n.id for n in second.data] == [2]
        assert [n.id for n in last.data] == [3, 4]
        assert last.pagination.next_cursor is None
        assert ["IS NULL" in sql for sql in selects(within)] == [False]
        assert ["IS NULL" in sql for sql in selects(crossing)] == [False, True]

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("column", "payload"),
        [
            (_Sparse.score, b"\xff\xfe"),
            (_Sparse.score, b"{}"),
            (_Sparse.score, b"[]"),
            (_Sparse.score, b'{"val": "1", "dir": "sideways"}'),
            (_Sparse.score, b'{"val": ["1"], "dir": "next"}'),
            (_Sparse.score, b'{"val": "one", "dir": "next"}'),
            (_Sparse.score, b'{"val": "99999999999", "dir": "next"}'),
            (_Sparse.score, b'{"val": "1", "dir": "next", "key": ["1", "2"]}'),
            (_Sparse.score, b'{"val": "1", "dir": "next", "key": [1]}'),
            (_Sparse.score, b'{"val": null, "dir": "next"}'),
            (_Counter.value, b'{"val": null, "dir": "next", "key": ["1"]}'),
            (_Ticket.priority, b'{"val": "1", "dir": "next", "key": ["a\\u0000"]}'),
            (_Ticket.priority, b'{"val": "1", "dir": "next", "key": ["\\ud800"]}'),
            (_Sparse.score, b"[" * 100_000 + b"]" * 100_000),
        ],
        ids=[
            "not-utf8",
            "no-value",
            "not-an-object",
            "direction",
            "value-type",
            "value",
            "out-of-range",
            "key-length",
            "key-type",
            "null-without-key",
            "null-in-a-required-column",
            "nul-in-a-string-key",
            "surrogate-in-a-string-key",
            "too-deep",
        ],
    )
    async def test_a_tampered_cursor_raises(self, engine, column, payload):
        crud = CrudFactory(column.class_, cursor_column=column)
        cursor = base64.urlsafe_b64encode(payload).decode().rstrip("=")
        async with (
            created_tables(engine, _LocalBase.metadata),
            async_sessionmaker(engine, expire_on_commit=False)() as session,
        ):
            with pytest.raises(InvalidCursorError):
                await crud.cursor_paginate(session, cursor=cursor, schema=_NodeRead)

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("crud", "value", "valid"),
        [
            (ProductNumericCursorCrud, "12345678.99", True),
            (ProductNumericCursorCrud, "NaN", True),
            (ProductNumericCursorCrud, "123456789", False),
            (ProductNumericCursorCrud, "Infinity", False),
            (ProductNumericCursorCrud, "sNaN", False),
            (EventDateTimeCursorCrud, "2024-01-01 00:00:00", True),
            (EventDateTimeCursorCrud, "2024-01-01 00:00:00+01:00", False),
        ],
    )
    async def test_a_cursor_value_must_fit_the_column(
        self, db_session, crud, value, valid
    ):
        key = [str(uuid.uuid4())]
        cursor = _encode_cursor(value, key=key)

        with raises_if(InvalidCursorError, not valid):
            await crud.cursor_paginate(db_session, cursor=cursor, schema=ProductRead)

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("column", "value", "valid"),
        [
            (_Measure.amount, "9" * 131072 + ".5", True),
            (_Measure.amount, "1e-16383", True),
            (_Measure.amount, "1e131072", False),
            (_Measure.amount, "1e999999", False),
            (_Measure.amount, "1e-16384", False),
            (_Measure.ratio, "1e308", True),
            (_Measure.ratio, "5e-324", True),
            (_Measure.ratio, "Infinity", True),
            (_Measure.ratio, "1e309", False),
            (_Measure.ratio, "-1e309", False),
            (_Measure.ratio, "1e-330", False),
        ],
    )
    async def test_a_cursor_exponent_must_fit_the_column(
        self, engine, column, value, valid
    ):
        crud = CrudFactory(_Measure, cursor_column=column)
        cursor = _encode_cursor(value, key=["1"])
        async with (
            created_tables(engine, _LocalBase.metadata),
            async_sessionmaker(engine, expire_on_commit=False)() as session,
        ):
            with raises_if(InvalidCursorError, not valid):
                await crud.cursor_paginate(session, cursor=cursor, schema=_NodeRead)

    @pytest.mark.anyio
    async def test_cursor_without_a_key_resumes_on_the_value(self, db_session):
        base = datetime.datetime(2024, 1, 1)
        for i in range(3):
            await EventCrud.create(
                db_session,
                EventCreate(
                    name=f"e{i}",
                    occurred_at=base + datetime.timedelta(hours=i),
                    scheduled_date=datetime.date(2024, 1, 1),
                ),
            )

        page = await EventDateTimeCursorCrud.cursor_paginate(
            db_session, cursor=_encode_cursor(base), schema=EventRead
        )

        assert [e.name for e in page.data] == ["e1", "e2"]

    @pytest.mark.parametrize(
        "column, tiebreak",
        [
            (_Ranked.id, []),
            (_Ranked.rank, []),
            (_Ranked.code, []),
            (_Ranked.score, ["id"]),
            (_CompositeOrder.a, ["b"]),
        ],
    )
    def test_only_a_non_unique_cursor_column_is_tiebroken(self, column, tiebreak):
        crud = CrudFactory(column.class_, cursor_column=column)

        assert [a.key for a in crud._tiebreak_attrs(column)] == tiebreak

    @pytest.mark.anyio
    async def test_unsupported_cursor_column_and_missing_column_raise(self, db_session):
        by_name = CrudFactory(Role, cursor_column=Role.name)
        await _roles(db_session, 2)

        page1 = await by_name.cursor_paginate(
            db_session, items_per_page=1, schema=RoleRead
        )

        with pytest.raises(ValueError, match="Unsupported cursor column type"):
            await by_name.cursor_paginate(
                db_session, cursor=page1.pagination.next_cursor, schema=RoleRead
            )
        with pytest.raises(ValueError, match="cursor_column is not set"):
            await RoleCrud.cursor_paginate(db_session, schema=RoleRead)


class TestPaginate:
    """The unified paginate() entry point."""

    @pytest.mark.anyio
    async def test_dispatches_on_the_pagination_type(self, db_session):
        await _roles(db_session, 3)

        offset = await RoleCursorCrud.paginate(
            db_session,
            pagination_type=PaginationType.OFFSET,
            include_total=False,
            schema=RoleRead,
        )
        cursor = await RoleCursorCrud.paginate(
            db_session, pagination_type=PaginationType.CURSOR, schema=RoleRead
        )

        assert isinstance(offset.pagination, OffsetPagination)
        assert offset.pagination.total_count is None
        assert isinstance(cursor.pagination, CursorPagination)
        assert len(offset.data) == len(cursor.data) == 3

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({"items_per_page": 0}, "items_per_page must be >= 1"),
            ({"page": 0}, "page must be >= 1"),
            ({"pagination_type": "neither"}, "Unknown pagination_type"),
        ],
    )
    async def test_invalid_arguments_raise(self, db_session, kwargs, message):
        with pytest.raises(ValueError, match=message):
            await RoleCursorCrud.paginate(db_session, schema=RoleRead, **kwargs)


class TestSearch:
    """Search over direct, related, enum and non-string columns."""

    @pytest.mark.anyio
    async def test_search_matches_direct_and_related_columns(self, db_session):
        admin = await RoleCrud.create(db_session, RoleCreate(name="admin"))
        await _users(db_session, "alice", role=admin)
        await _users(db_session, "bob", "carol")

        by_name = await UserSearchCrud.offset_paginate(
            db_session, search="ALI", schema=UserRead
        )
        by_role = await UserSearchCrud.offset_paginate(
            db_session, search="adm", order_by=User.username, schema=UserRead
        )
        explicit = await UserCrud.offset_paginate(
            db_session, search="test.com", search_fields=[User.email], schema=UserRead
        )
        filtered = await UserCrud.offset_paginate(
            db_session,
            search="o",
            search_fields=[User.username],
            filters=[User.username != "bob"],
            schema=UserRead,
        )
        nothing = await UserSearchCrud.offset_paginate(
            db_session, search="zzz", schema=UserRead
        )

        assert [u.username for u in by_name.data] == ["alice"]
        assert [u.username for u in by_role.data] == ["alice"]
        assert explicit.pagination.total_count == 3
        assert [u.username for u in filtered.data] == ["carol"]
        assert nothing.data == [] and nothing.pagination.total_count == 0

    @pytest.mark.anyio
    async def test_search_config_controls_case_fields_and_match_mode(self, db_session):
        await _users(db_session, "Alice", "alice2", "bob")

        sensitive = await UserCrud.offset_paginate(
            db_session,
            search=SearchConfig(query="Alice", case_sensitive=True),
            search_fields=[User.username],
            schema=UserRead,
        )
        both = await UserCrud.offset_paginate(
            db_session,
            search=SearchConfig(query="alice", fields=[User.username, User.email]),
            schema=UserRead,
        )
        every = await UserCrud.offset_paginate(
            db_session,
            search=SearchConfig(query="alice2", match_mode="all"),
            search_fields=[User.username, User.email],
            schema=UserRead,
        )
        blank = await UserCrud.offset_paginate(
            db_session, search="   ", search_fields=[User.username], schema=UserRead
        )

        assert [u.username for u in sensitive.data] == ["Alice"]
        assert both.pagination.total_count == 2
        assert [u.username for u in every.data] == ["alice2"]
        assert blank.pagination.total_count == 3

    @pytest.mark.anyio
    async def test_match_all_does_not_require_the_added_primary_key(self, db_session):
        alice, _ = await _users(db_session, "alice", "bob")
        crud = CrudFactory(User, searchable_fields=[User.username, User.email])

        async def found(query: str, mode: Any, **kwargs: Any) -> list[str]:
            page = await crud.offset_paginate(
                db_session,
                search=SearchConfig(query=query, match_mode=mode),
                schema=UserRead,
                **kwargs,
            )
            return [u.username for u in page.data]

        key = str(alice.id)
        params = await crud.offset_paginate_params()(page=1, items_per_page=20)
        params["search"] = SearchConfig(query="alice", match_mode="all")
        routed = await crud.offset_paginate(db_session, **params, schema=UserRead)
        assert [u.username for u in routed.data] == ["alice"]
        assert await found("alice", "all") == ["alice"]
        assert await found(key, "any") == ["alice"]
        assert await found(key, "all", search_column="id") == ["alice"]

    @pytest.mark.anyio
    async def test_search_casts_non_string_and_enum_columns(self, db_session):
        user_id = uuid.UUID("12345678-1234-5678-1234-567812345678")
        await UserCrud.create(
            db_session, UserCreate(id=user_id, username="john", email="j@test.com")
        )
        await _orders(db_session)

        by_id = await UserCrud.offset_paginate(
            db_session, search="12345678", schema=UserRead
        )
        by_status = await OrderCrud.offset_paginate(
            db_session,
            search="SHIPPED",
            search_fields=[Order.status, Order.color],
            schema=OrderRead,
        )
        by_color = await OrderCrud.offset_paginate(
            db_session,
            search="blue",
            search_fields=[Order.name, Order.color],
            schema=OrderRead,
        )

        assert [u.id for u in by_id.data] == [user_id]
        assert [o.name for o in by_status.data] == ["order-2"]
        assert [o.name for o in by_color.data] == ["order-2"]

    @pytest.mark.anyio
    async def test_a_missing_relationship_does_not_hide_the_row(self, db_session):
        admin = await RoleCrud.create(db_session, RoleCreate(name="admin"))
        await _users(db_session, "with_role", role=admin)
        await _users(db_session, "no_role")

        result = await UserSearchCrud.offset_paginate(
            db_session, search="role", schema=UserRead
        )

        assert result.pagination.total_count == 2

    @pytest.mark.anyio
    @_methods
    async def test_search_column_narrows(self, db_session, method):
        admin = await RoleCrud.create(db_session, RoleCreate(name="admin"))
        await _users(db_session, "admin-user")
        await _users(db_session, "alice", role=admin)

        narrowed = await _paginate(
            UserSearchCrud,
            method,
            db_session,
            search="admin",
            search_column="username",
            schema=UserRead,
        )
        everywhere = await _paginate(
            UserSearchCrud, method, db_session, search="admin", schema=UserRead
        )

        assert [u.username for u in narrowed.data] == ["admin-user"]
        assert len(everywhere.data) == 2
        assert narrowed.search_columns == ["id", "username", "role__name"]

    @pytest.mark.anyio
    @_methods
    @pytest.mark.parametrize("search", ["x", "", None])
    async def test_unknown_search_column_is_rejected(self, db_session, method, search):
        with pytest.raises(InvalidSearchColumnError) as exc:
            await _paginate(
                UserSearchCrud,
                method,
                db_session,
                search=search,
                search_column="email",
                schema=UserRead,
            )

        assert exc.value.column == "email"
        assert exc.value.valid_columns == ["id", "role__name", "username"]

    @pytest.mark.anyio
    @_methods
    async def test_response_metadata_follows_the_configured_fields(
        self, db_session, method
    ):
        await _users(db_session, "alice")

        configured = await _paginate(
            UserSearchCrud, method, db_session, schema=UserRead
        )
        overridden = await _paginate(
            UserSearchCrud,
            method,
            db_session,
            search_fields=[User.email],
            order_fields=[User.email, User.username],
            schema=UserRead,
        )
        plain = await _paginate(
            CrudFactory(User, cursor_column=User.id),
            method,
            db_session,
            schema=UserRead,
        )

        assert configured.search_columns == ["id", "username", "role__name"]
        assert configured.order_columns == ["role__name", "username"]
        assert overridden.search_columns == ["email"]
        assert overridden.order_columns == ["email", "username"]
        assert plain.search_columns == ["id"] and plain.order_columns is None

    @pytest.mark.anyio
    @_methods
    async def test_relationships_to_one_table_are_searched_filtered_and_faceted(
        self, engine, method
    ):
        home, away = (_Match.home, _Team.name), (_Match.away, _Team.name)
        crud = CrudFactory(
            _Match,
            searchable_fields=[home, away],
            facet_fields=[home, away],
            cursor_column=_Match.id,
        )
        async with (
            created_tables(engine, _LocalBase.metadata),
            async_sessionmaker(engine, expire_on_commit=False)() as session,
        ):
            await _league(session)

            async def ids(**kwargs: Any) -> list[int]:
                page = await _paginate(
                    crud, method, session, schema=_MatchRead, **kwargs
                )
                return [m.id for m in page.data]

            searched = await ids(search="ab")
            filtered = await ids(filter_by={"home__name": "ab", "away__name": "bc"})
            mixed = await _paginate(
                crud,
                method,
                session,
                search="ca",
                filter_by={"away__name": "ab"},
                schema=_MatchRead,
            )
            ordered = await ids(
                search="a",
                search_fields=[home],
                order_by=_Team.name,
                order_joins=[_Match.away],
            )

        assert searched == [0, 1]
        assert filtered == [0]
        assert [m.id for m in mixed.data] == [1]
        assert mixed.filter_attributes == {
            "home__name": ["ca"],
            "away__name": ["ab", "ca"],
        }
        assert sorted(ordered) == [0, 1]

    @pytest.mark.anyio
    @_methods
    async def test_to_many_filter_with_order_on_the_same_table(self, engine, method):
        players = (_Match.home, _Team.players, _Player.name)
        crud = CrudFactory(
            _Match,
            searchable_fields=[players],
            facet_fields=[players],
            cursor_column=_Match.id,
        )
        async with (
            created_tables(engine, _LocalBase.metadata),
            async_sessionmaker(engine, expire_on_commit=False)() as session,
        ):
            await _league(session, ("ann", 0), ("bob", 1), ("bea", 2))

            page = await _paginate(
                crud,
                method,
                session,
                search="b",
                filter_by={"home__players__name": ["bob"]},
                order_by=_Team.name,
                order_joins=[_Match.away],
                schema=_MatchRead,
            )

        assert [m.id for m in page.data] == [2]
        assert page.filter_attributes == {"home__players__name": ["bea", "bob"]}

    @pytest.mark.anyio
    async def test_like_wildcards_match_literally(self, db_session):
        crud = CrudFactory(Role, searchable_fields=[Role.name])
        for name in ["50% off", "a_b", "c\\d", "500 off", "axb"]:
            await create_role(db_session, name)

        async def names(search: str) -> list[str]:
            page = await crud.offset_paginate(
                db_session, search=search, schema=RoleRead
            )
            return [r.name for r in page.data]

        assert {s: await names(s) for s in ["%", "_", "\\", "0%"]} == {
            "%": ["50% off"],
            "_": ["a_b"],
            "\\": ["c\\d"],
            "0%": ["50% off"],
        }

    @pytest.mark.anyio
    @_methods
    async def test_caller_joins_on_a_searched_and_filtered_table(
        self, db_session, method
    ):
        admin = await create_role(db_session, "admin")
        await _users(db_session, "alice", role=admin)
        await _users(db_session, "bob")

        page = await _paginate(
            UserSearchCrud,
            method,
            db_session,
            joins=[(Role, User.role_id == Role.id)],
            search="adm",
            filter_by={"role__name": ["admin"]},
            schema=UserRead,
        )

        assert [u.username for u in page.data] == ["alice"]
        assert page.filter_attributes["role__name"] == ["admin"]

    def test_searchable_fields_are_detected_from_the_mapper(self):
        user_fields = get_searchable_fields(User)
        role_fields = get_searchable_fields(Role)

        assert User.username in user_fields and User.email in user_fields
        assert (User.role, Role.name) in user_fields
        assert role_fields == [Role.name]
        assert get_searchable_fields(User, include_relationships=False) == [
            f for f in user_fields if not isinstance(f, tuple)
        ]
        with pytest.raises(NoSearchableFieldsError) as exc:
            build_search_filters(_Counter, "x")
        assert isinstance(exc.value, ApiException)
        assert exc.value.model is _Counter

    def test_searchable_fields_use_the_attribute_names(self):
        fields = get_searchable_fields(_Draft)

        assert fields == [_Draft.title_, (_Draft.writer, _Writer.name_)]


class TestSearchFilters:
    """build_search_plan and build_search_filters: the page form and the aggregate form."""

    def test_related_fields_are_joined_for_the_page_and_subqueried_for_aggregates(
        self,
    ):
        fields = [Post.title, (Post.tags, Tag.name)]

        page_filters, page_joins = build_search_filters(Post, "x", search_fields=fields)
        agg_filters, agg_joins = build_search_filters(
            Post, "x", search_fields=fields, to_many_subqueries=True
        )
        one_filters, one_joins = build_search_filters(
            User,
            "admin",
            search_fields=[(User.role, Role.name), (User.role, Role.id)],
            to_many_subqueries=True,
        )

        assert page_joins == [Post.tags] and "JOIN" not in _sql(Post, page_filters)
        assert agg_joins == []
        assert "posts.id IN (SELECT post_tags.post_id" in _sql(Post, agg_filters)
        assert one_joins == []
        assert "users.role_id IN (SELECT roles.id" in _sql(User, one_filters)

    def test_fields_on_one_relationship_share_a_subquery(self):
        filters, _ = build_search_filters(
            Post,
            SearchConfig(query="1", match_mode="all"),
            search_fields=[(Post.tags, Tag.name), (Post.tags, Tag.id)],
            to_many_subqueries=True,
        )

        sql = _sql(Post, filters)
        assert len(filters) == 1 and sql.count("IN (SELECT") == 1
        assert "tags.name" in sql and "CAST(tags.id AS VARCHAR)" in sql

    def test_subquery_keys_match_the_relationship_shape(self):
        self_filters, _ = build_search_filters(
            _Node,
            "x",
            search_fields=[(_Node.children, _Node.name)],
            to_many_subqueries=True,
        )
        composite_filters, _ = build_search_filters(
            _CompositeOrder,
            "x",
            search_fields=[(_CompositeOrder.lines, _Line.sku)],
            to_many_subqueries=True,
        )

        assert "FROM nodes" in str(self_filters[0].right)
        assert "(composite_orders.a, composite_orders.b) IN" in _sql(
            _CompositeOrder, composite_filters
        )

    @pytest.mark.parametrize(
        ("model", "field"),
        [
            (_Shelf, (_Shelf.active_books, _Book.title)),
            (Post, (aliased(Post).tags, Tag.name)),
        ],
        ids=["custom-join", "alias"],
    )
    def test_relationships_the_subquery_cannot_express_stay_joined(self, model, field):
        _, joins = build_search_filters(
            model, "x", search_fields=[field], to_many_subqueries=True
        )

        assert len(joins) == 1

    @pytest.mark.parametrize(
        ("to_one", "kept_joined"),
        [(_Node.parent, False), (aliased(_Node).parent, True)],
        ids=["semi-joinable", "alias"],
    )
    def test_to_one_fields_are_subqueried_with_the_to_many_ones(
        self, to_one, kept_joined
    ):
        fields = [(to_one, _Node.name), (_Node.children, _Node.name)]

        plan = build_search_plan(_Node, "x", fields)

        sql = _sql(_Node, plan.agg_filters)
        assert plan.agg_joins == ([to_one] if kept_joined else [])
        assert "nodes.id IN (SELECT nodes.parent_id" in sql
        assert sql.count("IN (SELECT") == (1 if kept_joined else 2)

    def test_search_column_is_checked_without_a_query(self):
        valid = build_search_plan(User, " ", [User.username], search_column="username")
        unconfigured = build_search_plan(_Crate, "")

        with pytest.raises(InvalidSearchColumnError):
            build_search_plan(User, "", [User.username], search_column="email")
        assert valid == _EMPTY_PLAN and unconfigured == _EMPTY_PLAN

    def test_casts_only_non_string_columns(self):
        plain, _ = build_search_filters(User, "john", search_fields=[User.username])
        cast, _ = build_search_filters(User, "1a", search_fields=[User.id])
        enum, _ = build_search_filters(Order, "x", search_fields=[Order.status])

        assert "CAST" not in str(plain[0])
        assert "CAST" in str(cast[0]) and "CAST" in str(enum[0])

    @pytest.mark.parametrize(
        ("field", "search", "kept"),
        [
            (IntRole.id, "-12", True),
            (IntRole.id, "a1", False),
            (User.id, "AB-12", True),
            (User.id, "xyz", False),
            (User.id, "1%", False),
            (User.id, "1_", False),
            (User.id, SearchConfig(query="AB", case_sensitive=True), False),
        ],
        ids=[
            "int-digits",
            "int-letters",
            "uuid-hex",
            "uuid-non-hex",
            "like-percent",
            "like-underscore",
            "case-sensitive",
        ],
    )
    def test_skips_integer_and_uuid_fields_that_cannot_contain_the_query(
        self, field, search, kept
    ):
        model = field.class_
        filters, _ = build_search_filters(model, search, search_fields=[field])

        sql = _sql(model, filters)
        assert ("CAST" in sql) is kept
        assert sql.endswith("WHERE false") is not kept

    def test_a_skipped_field_drops_out_of_match_any_and_fails_match_all(self):
        fields = [User.id, User.username]

        any_filters, _ = build_search_filters(User, "john", search_fields=fields)
        all_filters, _ = build_search_filters(
            User, SearchConfig(query="john", match_mode="all"), search_fields=fields
        )

        any_sql = _sql(User, any_filters)
        assert "CAST" not in any_sql and "users.username" in any_sql
        assert _sql(User, all_filters).endswith("WHERE false")

    def test_joins_that_would_repeat_a_table_are_subqueried(self):
        fields = [(_Match.home, _Team.name), (_Match.away, _Team.name)]

        plan = build_search_plan(_Match, "x", fields)
        own_team = build_search_plan(_Match, "x", fields[:1])
        after_filter = build_search_plan(
            _Match, "x", fields[:1], other_joins=[_Match.away]
        )
        self_ref = build_search_plan(
            _Node, "x", [(_Node.parent, _Node.name), (_Node.children, _Node.name)]
        )

        sql = _sql(_Match, plan.page_filters)
        assert plan.page_joins == [] and sql.count("IN (SELECT teams.id") == 2
        assert own_team.page_joins == [_Match.home]
        assert after_filter.page_joins == []
        assert self_ref.page_joins == [] and self_ref.agg_joins == []

    def test_tables_joined_by_the_caller_count_as_joined(self):
        facets = [(_Match.home, _Team.name)]

        filters, joins = build_filter_by(
            {"home__name": "a"}, facets, other_joins=joined_tables([_Team])
        )
        plan = build_search_plan(
            _Match, "x", facets, other_joins=joined_tables([_Team.__table__])
        )
        aliased_team, _ = build_filter_by(
            {"home__name": "a"}, facets, other_joins=joined_tables([aliased(_Team)])
        )

        assert joins == [] and "IN (SELECT" in str(filters["home__name"])
        assert plan.page_joins == []
        assert "IN (SELECT" not in str(aliased_team["home__name"])

    def test_filter_by_joins_that_would_repeat_a_table_are_subqueried(self):
        facets = [(_Match.home, _Team.name), (_Match.away, _Team.name)]

        both, both_joins = build_filter_by(
            {"home__name": "a", "away__name": "b"}, facets
        )
        one, one_joins = build_filter_by({"home__name": "a"}, facets)
        _, ordered_joins = build_filter_by(
            {"home__name": "a"}, facets, other_joins=[_Match.away]
        )

        assert both_joins == []
        assert all("IN (SELECT" in str(f) for f in both.values())
        assert one_joins == [_Match.home]
        assert "IN (SELECT" not in str(one["home__name"])
        assert ordered_joins == []

    def test_to_many_filters_stay_joined_when_other_filters_move(self):
        players = (_Match.home, _Team.players)
        facets = [
            (*players, _Player.name),
            (*players, _Player.id),
            (_Match.away, _Team.name),
        ]

        filters, joins = build_filter_by(
            {"home__players__name": "a", "home__players__id": 1, "away__name": "b"},
            facets,
        )

        assert joins == list(players)
        assert "IN (SELECT" not in str(filters["home__players__name"])
        assert "IN (SELECT" in str(filters["away__name"])

    def test_to_many_filters_move_when_they_would_repeat_a_table(self):
        facets = [(_Match.home, _Team.players, _Player.name), (_Match.away, _Team.name)]

        filters, joins = build_filter_by(
            {"home__players__name": "a"}, facets, other_joins=[_Match.away]
        )
        both, both_joins = build_filter_by(
            {"home__players__name": "a", "away__name": "b"},
            facets,
            other_joins=[_Match.away],
        )

        assert joins == []
        assert "IN (SELECT" in str(filters["home__players__name"])
        assert both_joins == [_Match.away]
        assert "IN (SELECT" not in str(both["away__name"])


_fan_out = pytest.mark.parametrize(
    "fan_out",
    [{}, {"order_by": Tag.name, "order_joins": [Post.tags]}],
    ids=["search", "order_join"],
)


class TestToManyJoins:
    """A to-many or raw join must not shrink, repeat or miscount pages."""

    @pytest.mark.anyio
    @_fan_out
    async def test_offset_pages_are_full_and_complete(self, db_session, fan_out):
        await _posts_with_tags(db_session)
        seen: list[str] = []

        for page in (1, 2):
            result = await PostTagSearchCrud.offset_paginate(
                db_session,
                page=page,
                items_per_page=5,
                search="shared",
                **fan_out,
                load_options=[selectinload(Post.tags)],
                schema=PostWithTagsRead,
            )
            assert result.pagination.total_count == _POST_COUNT
            assert len(result.data) == 5
            assert all(len(p.tags) == 3 for p in result.data)
            seen += [p.title for p in result.data]
        beyond = await PostTagSearchCrud.offset_paginate(
            db_session,
            page=99,
            items_per_page=5,
            search="shared",
            **fan_out,
            schema=_PostTitle,
        )

        assert len(set(seen)) == _POST_COUNT
        assert beyond.data == [] and beyond.pagination.total_count == _POST_COUNT

    @pytest.mark.anyio
    @_fan_out
    async def test_has_more_counts_entities_not_joined_rows(self, db_session, fan_out):
        await _posts_with_tags(db_session)

        pages = [
            await PostTagSearchCrud.offset_paginate(
                db_session,
                page=page,
                items_per_page=5,
                search="shared",
                **fan_out,
                include_total=False,
                schema=_PostTitle,
            )
            for page in (1, 2)
        ]

        assert [len(p.data) for p in pages] == [5, 5]
        assert [p.pagination.has_more for p in pages] == [True, False]

    @pytest.mark.anyio
    @_fan_out
    @pytest.mark.parametrize(
        "crud", [PostTagSearchCrud, PostTagAuthorCursorCrud], ids=["pk", "tied"]
    )
    async def test_cursor_traverses_every_row(self, db_session, fan_out, crud):
        await _posts_with_tags(db_session)
        seen: list[str] = []
        cursor = None

        for _ in range(_POST_COUNT):
            result = await crud.cursor_paginate(
                db_session,
                cursor=cursor,
                items_per_page=3,
                search="shared",
                **fan_out,
                schema=_PostTitle,
            )
            seen += [p.title for p in result.data]
            cursor = result.pagination.next_cursor
            if cursor is None:
                break

        assert len(seen) == len(set(seen)) == _POST_COUNT

    @pytest.mark.anyio
    async def test_ordering_by_a_related_column_collapses_it(self, db_session):
        await _posts_with_tags(db_session)

        result = await PostTagSearchCrud.offset_paginate(
            db_session,
            items_per_page=5,
            search="shared",
            order_by=Tag.name.desc(),
            order_joins=[Post.tags],
            schema=_PostTitle,
        )

        assert [p.title for p in result.data] == [f"post0{i}" for i in (9, 8, 7, 6, 5)]

    @pytest.mark.anyio
    @_methods
    async def test_a_raw_to_many_join_returns_full_pages(self, db_session, method):
        await _posts_with_tags(db_session)
        joins: list[Any] = [(post_tags, post_tags.c.post_id == Post.id)]

        result = await _paginate(
            PostTagSearchCrud,
            method,
            db_session,
            joins=joins,
            items_per_page=5,
            schema=_PostTitle,
        )
        rows = await PostCrud.get_multi(
            db_session, joins=joins, outer_join=True, limit=5
        )

        assert len(result.data) == 5 and result.pagination.has_more
        if method == "offset":
            assert result.pagination.total_count == _POST_COUNT
        assert len({r.id for r in rows}) == 5

    @pytest.mark.anyio
    async def test_total_matches_the_page_for_match_all(self, db_session):
        await _posts_with_tags(db_session)

        result = await PostTagSearchCrud.offset_paginate(
            db_session,
            search=SearchConfig(query="1", match_mode="all"),
            search_fields=[Post.title, (Post.tags, Tag.name)],
            schema=_PostTitle,
        )

        assert [p.title for p in result.data] == ["post01"]
        assert result.pagination.total_count == 1

    @pytest.mark.anyio
    async def test_count_is_distinct_only_when_a_join_can_repeat_rows(
        self, engine, db_session
    ):
        await _posts_with_tags(db_session)

        with capture_sql(engine) as plain:
            searched = await PostTagSearchCrud.offset_paginate(
                db_session,
                items_per_page=5,
                search="shared",
                include_facets=False,
                schema=_PostTitle,
            )
        with capture_sql(engine) as raw:
            joined = await PostTagSearchCrud.offset_paginate(
                db_session,
                items_per_page=5,
                joins=[(post_tags, post_tags.c.post_id == Post.id)],
                include_facets=False,
                schema=_PostTitle,
            )
        with capture_sql(engine) as filtered:
            narrowed = await PostFacetCrud.offset_paginate(
                db_session,
                items_per_page=1,
                filter_by={"tags__name": ["shared-0-0", "shared-0-1"]},
                include_facets=False,
                schema=_PostTitle,
            )

        assert "count(*)" in next(sql for sql in plain if "count(" in sql)
        assert any("count(distinct(" in sql for sql in raw)
        assert any("count(distinct(" in sql for sql in filtered)
        assert searched.pagination.total_count == joined.pagination.total_count == 10
        assert narrowed.pagination.total_count == 1
        assert [p.title for p in narrowed.data] == ["post00"]

    @pytest.mark.anyio
    async def test_a_composite_key_is_counted_whole(self, engine, db_session):
        db_session.add_all(
            [
                Permission(subject="users", action="read"),
                Permission(subject="users", action="write"),
                Permission(subject="posts", action="read"),
                Role(name="viewer"),
                Role(name="editor"),
            ]
        )
        await db_session.flush()

        with capture_sql(engine) as statements:
            result = await PermissionFacetCrud.offset_paginate(
                db_session,
                items_per_page=2,
                joins=[(Role, Role.name.isnot(None))],
                schema=_PermissionRead,
            )

        assert result.pagination.total_count == 3 and len(result.data) == 2
        assert result.filter_attributes == {"action": ["read", "write"]}
        aggregate = _aggregates(statements)[0]
        assert "SELECT DISTINCT permissions.subject" in aggregate
        assert aggregate.count("FROM permissions") == 1

    def test_a_facet_with_a_custom_join_condition_keeps_the_join(self):
        rows, _ = _facet_rows(
            _Shelf, [_Shelf.active_books], _Book.title, [], [], prefiltered=False
        )
        sql = str(rows)

        assert "JOIN books" in sql and "IN (SELECT" not in sql


class TestFacets:
    """Distinct values per facet field, with and without filters."""

    @pytest.mark.anyio
    @_methods
    async def test_facets_list_distinct_typed_values(self, db_session, method):
        await _orders(db_session)

        result = await _paginate(OrderFacetCrud, method, db_session, schema=OrderRead)
        overridden = await _paginate(
            OrderFacetCrud,
            method,
            db_session,
            facet_fields=[Order.name],
            schema=OrderRead,
        )
        off = await _paginate(
            OrderFacetCrud, method, db_session, include_facets=False, schema=OrderRead
        )
        none = await _paginate(
            CrudFactory(Order, cursor_column=Order.id),
            method,
            db_session,
            schema=OrderRead,
        )

        assert result.filter_attributes == {
            "status": ["PENDING", "SHIPPED", "CANCELLED"],
            "priority": [1, 3],
            "color": ["RED", "BLUE"],
        }
        assert overridden.filter_attributes == {
            "name": ["order-1", "order-2", "order-3"]
        }
        assert off.filter_attributes is None and none.filter_attributes is None

    @pytest.mark.anyio
    async def test_bool_facets_keep_python_bools(self, db_session):
        await _users(db_session, "alice")
        await UserCrud.create(
            db_session, UserCreate(username="bob", email="b@test.com", is_active=False)
        )

        result = await UserSearchCrud.offset_paginate(db_session, schema=UserRead)

        assert result.filter_attributes is not None
        assert result.filter_attributes["is_active"] == [False, True]

    @pytest.mark.anyio
    async def test_facets_follow_the_filters_and_the_search(self, db_session):
        admin = await RoleCrud.create(db_session, RoleCreate(name="admin"))
        editor = await RoleCrud.create(db_session, RoleCreate(name="editor"))
        await _users(db_session, "alice", role=admin)
        await _users(db_session, "bob", role=editor)
        await _users(db_session, "carol")
        await ArticleCrud.create(
            db_session, ArticleCreate(title="a", labels=["x", "y"])
        )
        await ArticleCrud.create(db_session, ArticleCreate(title="b", labels=["z"]))

        everyone = await UserSearchCrud.offset_paginate(db_session, schema=UserRead)
        filtered = await UserSearchCrud.offset_paginate(
            db_session, filters=[User.username == "bob"], schema=UserRead
        )
        searched = await UserSearchCrud.offset_paginate(
            db_session, search="admin", schema=UserRead
        )
        arrays = await ArticleFacetCrud.offset_paginate(
            db_session, filters=[Article.title == "a"], schema=ArticleRead
        )

        assert everyone.filter_attributes is not None
        assert everyone.filter_attributes["role__name"] == ["admin", "editor"]
        assert filtered.filter_attributes is not None
        assert filtered.filter_attributes["role__name"] == ["editor"]
        assert searched.filter_attributes is not None
        assert searched.filter_attributes["role__name"] == ["admin"]
        assert arrays.filter_attributes == {"labels": ["x", "y"]}

    @pytest.mark.anyio
    @_methods
    async def test_search_and_filter_by_share_one_relationship_join(
        self, db_session, method
    ):
        admin = await RoleCrud.create(db_session, RoleCreate(name="admin"))
        editor = await RoleCrud.create(db_session, RoleCreate(name="editor"))
        await _users(db_session, "alice", role=admin)
        await _users(db_session, "bob", role=editor)

        result = await _paginate(
            UserSearchCrud,
            method,
            db_session,
            search="admin",
            filter_by={"role__name": "admin", "role__id": str(admin.id)},
            schema=UserRead,
        )

        assert [u.username for u in result.data] == ["alice"]
        assert result.filter_attributes is not None
        assert result.filter_attributes["role__name"] == ["admin"]

    @pytest.mark.anyio
    async def test_to_many_facets_see_the_matching_rows_only(self, db_session):
        await _posts_with_tags(db_session)
        tag = (
            await db_session.execute(select(Tag).where(Tag.name == "shared-0-0"))
        ).scalar_one()

        one_post = await PostFacetCrud.offset_paginate(
            db_session, filters=[Post.title == "post03"], schema=_PostTitle
        )
        narrowed = await PostFacetCrud.offset_paginate(
            db_session, filter_by={"tags__id": tag.id}, schema=_PostTitle
        )
        shared = await PostFacetCrud.offset_paginate(
            db_session, search="post", filter_by={"tags__id": tag.id}, schema=_PostTitle
        )

        assert one_post.filter_attributes is not None
        assert one_post.filter_attributes["tags__name"] == [
            "shared-3-0",
            "shared-3-1",
            "shared-3-2",
        ]
        for result in (narrowed, shared):
            assert result.pagination.total_count == 1
            assert result.filter_attributes is not None
            assert result.filter_attributes["tags__name"] == ["shared-0-0"]
            assert result.filter_attributes["is_published"] == [False]

    @pytest.mark.anyio
    async def test_to_many_search_and_filter_by_match_one_row_everywhere(
        self, db_session
    ):
        author, *_ = await _users(db_session, "writer")
        red, blue, both = Tag(name="red"), Tag(name="blue"), Tag(name="red blue")
        db_session.add_all(
            [
                Post(
                    title="a", author_id=author.id, is_published=True, tags=[red, blue]
                ),
                Post(title="b", author_id=author.id, tags=[both]),
            ]
        )
        await db_session.flush()
        crud = CrudFactory(
            Post,
            searchable_fields=[(Post.tags, Tag.name)],
            facet_fields=[Post.is_published, (Post.tags, Tag.name)],
        )

        result = await crud.offset_paginate(
            db_session,
            items_per_page=1,
            search="red",
            filter_by={"tags__name": ["blue", "red blue"]},
            schema=_PostTitle,
        )

        assert [p.title for p in result.data] == ["b"]
        assert result.pagination.total_count == 1
        assert result.filter_attributes is not None
        assert result.filter_attributes["is_published"] == [False]

    @pytest.mark.anyio
    async def test_cursor_facets_describe_the_whole_result(self, db_session):
        await _posts_with_tags(db_session)

        first = await PostFacetCrud.cursor_paginate(
            db_session, items_per_page=5, search="post", schema=_PostTitle
        )
        second = await PostFacetCrud.cursor_paginate(
            db_session,
            cursor=first.pagination.next_cursor,
            items_per_page=5,
            search="post",
            schema=_PostTitle,
        )

        assert first.filter_attributes is not None
        assert len(first.filter_attributes["tags__name"]) == 3 * _POST_COUNT
        assert second.filter_attributes == first.filter_attributes

    @pytest.mark.anyio
    async def test_the_total_and_the_facets_share_one_filtered_scan(
        self, engine, db_session
    ):
        await _posts_with_tags(db_session)

        with capture_sql(engine) as statements:
            result = await PostFacetCrud.offset_paginate(
                db_session,
                items_per_page=5,
                search="post0",
                filter_by={"is_published": "false"},
                schema=_PostTitle,
            )
        with capture_sql(engine) as unfiltered:
            plain = await PostFacetCrud.offset_paginate(
                db_session, items_per_page=5, schema=_PostTitle
            )
        with capture_sql(engine) as cursor:
            await PostFacetCrud.cursor_paginate(
                db_session, search="post0", schema=_PostTitle
            )

        shared = _aggregates(statements)
        assert len(shared) == 1 and shared[0].startswith("WITH")
        assert "count(" in shared[0] and shared[0].count("ILIKE") == 1
        assert result.pagination.total_count == _POST_COUNT
        assert result.filter_attributes is not None
        assert result.filter_attributes["is_published"] == [False]
        assert len(result.filter_attributes["tags__name"]) == 3 * _POST_COUNT
        assert "WITH" not in _aggregates(unfiltered)[0]
        assert "count(" in _aggregates(unfiltered)[0]
        assert plain.pagination.total_count == _POST_COUNT
        assert _aggregates(cursor)[0].startswith("WITH")
        assert "count(" not in _aggregates(cursor)[0]


class TestFilterBy:
    """filter_by on direct, related, bool, array and enum columns."""

    @pytest.mark.anyio
    @_methods
    async def test_filter_by_narrows_the_page_but_not_its_own_facet(
        self, db_session, method
    ):
        await _users(db_session, "alice", "bob")
        crud = CrudFactory(User, facet_fields=[User.username], cursor_column=User.id)

        scalar = await _paginate(
            crud, method, db_session, filter_by={"username": "alice"}, schema=UserRead
        )
        listed = await _paginate(
            crud,
            method,
            db_session,
            filter_by={"username": ["alice", "bob"]},
            schema=UserRead,
        )
        model = await _paginate(
            crud,
            method,
            db_session,
            filter_by=_UserFilter(username="bob"),
            schema=UserRead,
        )
        combined = await _paginate(
            crud,
            method,
            db_session,
            filters=[User.username != "alice"],
            filter_by={"username": ["alice", "bob"]},
            schema=UserRead,
        )

        assert [u.username for u in scalar.data] == ["alice"]
        assert scalar.filter_attributes == {"username": ["alice", "bob"]}
        assert len(listed.data) == 2
        assert [u.username for u in model.data] == ["bob"]
        assert [u.username for u in combined.data] == ["bob"]
        with pytest.raises(InvalidFacetFilterError) as exc:
            await _paginate(
                crud, method, db_session, filter_by={"nope": "x"}, schema=UserRead
            )
        assert exc.value.key == "nope" and exc.value.valid_keys == {"username"}

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("false", {"bob"}),
            ("true", {"alice"}),
            (True, {"alice"}),
            (["true", "false"], {"alice", "bob"}),
        ],
    )
    async def test_bool_filters_coerce_strings(self, db_session, value, expected):
        await _users(db_session, "alice")
        await UserCrud.create(
            db_session, UserCreate(username="bob", email="b@test.com", is_active=False)
        )

        result = await UserSearchCrud.offset_paginate(
            db_session, filter_by={"is_active": value}, schema=UserRead
        )

        assert {u.username for u in result.data} == expected

    @pytest.mark.parametrize("value", [42, "maybe"])
    def test_bool_coercion_rejects_other_values(self, value):
        with pytest.raises(ValueError, match="Cannot coerce"):
            _coerce_bool(value)

    @pytest.mark.anyio
    async def test_array_filters_check_containment_or_overlap(self, db_session):
        for title, labels in (
            ("Post 1", ["python", "fastapi"]),
            ("Post 2", ["rust", "axum"]),
            ("Post 3", ["python", "django"]),
        ):
            await ArticleCrud.create(
                db_session, ArticleCreate(title=title, labels=labels)
            )

        single = await ArticleFacetCrud.offset_paginate(
            db_session, filter_by={"labels": "python"}, schema=ArticleRead
        )
        overlap = await ArticleFacetCrud.offset_paginate(
            db_session, filter_by={"labels": ["rust", "django"]}, schema=ArticleRead
        )

        assert {a.title for a in single.data} == {"Post 1", "Post 3"}
        assert single.filter_attributes == {
            "labels": ["axum", "django", "fastapi", "python", "rust"]
        }
        assert {a.title for a in overlap.data} == {"Post 2", "Post 3"}
        with pytest.raises(UnsupportedFacetTypeError) as exc:
            await ArticleJsonCrud.offset_paginate(
                db_session, filter_by={"metadata_": {"k": "v"}}, schema=ArticleRead
            )
        assert exc.value.key == "metadata_" and "JSON" in exc.value.col_type

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("filter_by", "expected"),
        [
            ({"status": OrderStatus.PENDING}, {"order-1"}),
            (
                {"status": [OrderStatus.PENDING, OrderStatus.SHIPPED]},
                {"order-1", "order-2"},
            ),
            ({"status": "PENDING"}, {"order-1"}),
            ({"status": ["PENDING", "SHIPPED"]}, {"order-1", "order-2"}),
            ({"color": Color.BLUE}, {"order-2"}),
            ({"color": ["RED"]}, {"order-1", "order-3"}),
            ({"priority": OrderStatus.PENDING}, {"order-1", "order-3"}),
            ({"priority": 3}, {"order-2"}),
            ({"priority": "3"}, {"order-2"}),
            ({"priority": ["1", "3"]}, {"order-1", "order-2", "order-3"}),
        ],
        ids=[
            "int-enum-member",
            "int-enum-list",
            "int-enum-name",
            "int-enum-names",
            "str-enum-member",
            "str-enum-names",
            "integer-with-member",
            "integer-with-int",
            "integer-with-str",
            "integer-with-strs",
        ],
    )
    async def test_enum_and_integer_filters(self, db_session, filter_by, expected):
        await _orders(db_session)

        result = await OrderFacetCrud.offset_paginate(
            db_session, filter_by=filter_by, schema=OrderRead
        )

        assert {o.name for o in result.data} == expected

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("seed", "crud", "schema", "filter_by", "expected"),
        [
            (
                _products,
                CrudFactory(Product, facet_fields=[Product.price]),
                ProductRead,
                {"price": ["1.99", "3.99"]},
                {"p0", "p2"},
            ),
            (
                _events,
                CrudFactory(Event, facet_fields=[Event.scheduled_date]),
                EventRead,
                {"scheduled_date": "2024-01-02"},
                {"e1"},
            ),
            (
                _events,
                CrudFactory(Event, facet_fields=[Event.occurred_at]),
                EventRead,
                {"occurred_at": ["2024-01-01T00:00:00"]},
                {"e0"},
            ),
        ],
        ids=["numeric", "date", "datetime"],
    )
    async def test_string_values_coerced_to_column_type(
        self, db_session, seed, crud, schema, filter_by, expected
    ):
        """Query parameters arrive as strings, whatever the column type."""
        await seed(db_session, 3)

        result = await crud.offset_paginate(
            db_session, filter_by=filter_by, schema=schema
        )

        assert {row.name for row in result.data} == expected

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            (Order.status, 1),
            (Order.status, [1, 3]),
            (Order.status, "LOST"),
            (Order.priority, "high"),
            (Order.priority, ["1", "1.5"]),
            (User.is_active, "maybe"),
            ((User.role, Role.id), ["not-a-uuid"]),
            (Event.scheduled_date, "tomorrow"),
            (_Crate.sizes, ["x"]),
            (IntRole.id, "2147483648"),
        ],
        ids=[
            "int-enum-plain-int",
            "int-enum-plain-list",
            "int-enum-unknown-name",
            "integer-not-a-number",
            "integer-list-with-float",
            "bool",
            "uuid",
            "date",
            "array",
            "integer-out-of-range",
        ],
    )
    def test_invalid_value_raises(self, field, value):
        key = facet_keys([field])[0]

        with pytest.raises(InvalidFacetValueError) as exc:
            build_filter_by({key: value}, [field])

        assert exc.value.key == key and exc.value.value == value

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("value", "expected"),
        [(["1", "4"], [0, 1]), ("3", [1])],
        ids=["overlap", "contains"],
    )
    async def test_array_values_coerced_to_item_type(self, engine, value, expected):
        crud = CrudFactory(_Crate, facet_fields=[_Crate.sizes])
        async with (
            created_tables(engine, _LocalBase.metadata),
            async_sessionmaker(engine, expire_on_commit=False)() as session,
        ):
            session.add_all([_Crate(id=0, sizes=[1, 2]), _Crate(id=1, sizes=[3, 4])])
            await session.commit()

            page = await crud.offset_paginate(
                session, filter_by={"sizes": value}, schema=_CrateRead
            )

        assert sorted(c.id for c in page.data) == expected

    @pytest.mark.anyio
    async def test_a_self_referential_key_with_filters_keeps_the_aggregates(
        self, engine
    ):
        crud = CrudFactory(_Node, facet_fields=[_Node.name, (_Node.parent, _Node.name)])
        async with (
            created_tables(engine, _LocalBase.metadata),
            async_sessionmaker(engine, expire_on_commit=False)() as session,
        ):
            session.add(_Node(id=1, name="boss"))
            await session.flush()
            session.add_all(
                [
                    _Node(id=2, name="a", parent_id=1),
                    _Node(id=3, name="b", parent_id=1),
                    _Node(id=4, name="c", parent_id=2),
                ]
            )
            await session.commit()

            page = await crud.offset_paginate(
                session,
                # The parent itself is filtered out, but still names the children.
                filters=[_Node.id > 1],
                filter_by={"parent__name": ["boss"]},
                items_per_page=1,
                schema=_NodeRead,
            )

        assert page.pagination.total_count == 2
        assert page.filter_attributes is not None
        assert page.filter_attributes["name"] == ["a", "b"]

    @pytest.mark.parametrize(
        ("col_type", "value", "fits"),
        [
            (SmallInteger(), "32767", True),
            (SmallInteger(), "32768", False),
            (Integer(), "-2147483648", True),
            (Integer(), "-2147483649", False),
            (BigInteger(), str(2**63 - 1), True),
            (BigInteger(), str(2**63), False),
            (Numeric(5, 2), "999.99", True),
            (Numeric(5, 2), "1.230", True),
            (Numeric(5, 2), "1.235", False),
            (Numeric(5), "1.5", False),
            (Numeric(5), "0.000", True),
            (Numeric(), "1.2345", True),
            (Numeric(5, 2), "-999.995", False),
            (Numeric(5, 2), "Infinity", False),
            (Numeric(), "1e400", True),
            (Float(10), "1e30", True),
            (DateTime(), "2024-01-01T00:00:00", True),
            (DateTime(), "2024-01-01T00:00:00+01:00", False),
            (DateTime(timezone=True), "2024-01-01T00:00:00Z", True),
            (DateTime(timezone=True), "2024-01-01T00:00:00", False),
            (Time(), "10:00:00Z", False),
            (Time(timezone=True), "10:00:00", False),
            (Enum("alpha", "beta", name="kind"), "alpha", True),
            (Enum("alpha", "beta", name="kind"), "gamma", False),
            (Uuid(as_uuid=False), "9bcff59b-e95d-43a6-935e-b63a81a6b367", True),
            (Uuid(as_uuid=False), "not-a-uuid", False),
        ],
    )
    def test_values_must_fit_the_column(self, col_type, value, fits):
        with raises_if(ValueError, not fits):
            _coercer(col_type)(value)

    def test_array_items_follow_the_item_type_rules(self):
        assert _coercer(ARRAY(Order.color.type))("RED") is Color.RED
        assert _coercer(ARRAY(User.is_active.type))("true") is True


class TestParams:
    """The FastAPI dependencies built by *_paginate_params()."""

    @pytest.mark.parametrize(
        ("factory", "fixed", "name"),
        [
            (
                "offset_paginate_params",
                {"page", "items_per_page"},
                "RoleOffsetPaginateParams",
            ),
            (
                "cursor_paginate_params",
                {"cursor", "items_per_page"},
                "RoleCursorPaginateParams",
            ),
            (
                "paginate_params",
                {"pagination_type", "page", "cursor", "items_per_page"},
                "RolePaginateParams",
            ),
        ],
    )
    def test_each_dependency_exposes_its_pagination_params(self, factory, fixed, name):
        dep = getattr(RoleCursorCrud, factory)(
            default_page_size=42,
            max_page_size=50,
            search=False,
            filter=False,
            order=False,
        )
        sig = inspect.signature(dep)
        size = sig.parameters["items_per_page"].default

        assert set(sig.parameters) == fixed
        assert dep.__name__ == name
        assert size.default == 42
        assert next(m.le for m in size.metadata if hasattr(m, "le")) == 50

    @pytest.mark.parametrize(
        "factory",
        ["offset_paginate_params", "cursor_paginate_params", "paginate_params"],
    )
    @pytest.mark.parametrize("default_page_size", [0, 51])
    def test_default_page_size_outside_bounds_is_rejected(
        self, factory, default_page_size
    ):
        with pytest.raises(ValueError, match="default_page_size"):
            getattr(RoleCursorCrud, factory)(
                default_page_size=default_page_size, max_page_size=50
            )

    def test_default_pagination_type_is_coerced_to_the_enum(self):
        dep = RoleCursorCrud.paginate_params(
            default_pagination_type="cursor",  # ty:ignore[invalid-argument-type]
            search=False,
            filter=False,
            order=False,
        )
        default = inspect.signature(dep).parameters["pagination_type"].default

        assert default.default is PaginationType.CURSOR

    @pytest.mark.anyio
    async def test_fixed_options_are_forwarded_not_exposed(self):
        offset = RoleCrud.offset_paginate_params(
            include_total=False, search=False, filter=False, order=False
        )
        unified = RoleCursorCrud.paginate_params(
            default_pagination_type=PaginationType.CURSOR,
            include_facets=False,
            search=False,
            filter=False,
            order=False,
        )

        assert await offset(page=2, items_per_page=10) == {
            "page": 2,
            "items_per_page": 10,
            "include_total": False,
            "include_facets": True,
            "search_fields": [],
            "facet_fields": [],
            "order_fields": [],
        }
        params = await unified(
            pagination_type=PaginationType.OFFSET, page=1, cursor=None, items_per_page=5
        )
        assert params["include_total"] is True and params["include_facets"] is False
        assert (
            inspect.signature(unified).parameters["pagination_type"].default.default
            == PaginationType.CURSOR
        )
        assert "include_total" not in inspect.signature(unified).parameters

    @pytest.mark.anyio
    @_methods
    async def test_the_result_unpacks_into_the_paginator(self, db_session, method):
        await _users(db_session, "alice", "bob")
        dep = getattr(UserSearchCrud, f"{method}_paginate_params")()

        params = await dep(items_per_page=10, search="ali", **_paging(method))
        result = await _paginate(
            UserSearchCrud, method, db_session, **params, schema=UserRead
        )

        assert [u.username for u in result.data] == ["alice"]

    @pytest.mark.anyio
    async def test_the_unified_result_unpacks_into_paginate(self, db_session):
        dep = RoleCursorCrud.paginate_params()

        params = await dep(
            pagination_type=PaginationType.CURSOR,
            page=1,
            cursor=None,
            items_per_page=10,
        )
        result = await RoleCursorCrud.paginate(db_session, **params, schema=RoleRead)

        assert isinstance(result.pagination, CursorPagination)

    def test_search_filter_and_order_params_follow_the_fields(self):
        full = UserSearchCrud.offset_paginate_params()
        off = UserSearchCrud.offset_paginate_params(
            search=False, filter=False, order=False
        )
        overridden = UserSearchCrud.offset_paginate_params(
            search_fields=[User.email],
            facet_fields=[User.email],
            order_fields=[User.email],
        )
        bare = RoleCrud.offset_paginate_params()

        assert set(inspect.signature(full).parameters) == {
            "page",
            "items_per_page",
            "search",
            "search_column",
            "is_active",
            "role__name",
            "role__id",
            "order_by",
            "order",
        }
        assert set(inspect.signature(off).parameters) == {"page", "items_per_page"}
        params = inspect.signature(overridden).parameters
        assert set(params) == {
            "page",
            "items_per_page",
            "search",
            "search_column",
            "email",
            "order_by",
            "order",
        }
        assert params["search_column"].default.json_schema_extra["enum"] == ["email"]
        assert "email" in params["order_by"].default.description
        column = inspect.signature(full).parameters["search_column"]
        assert column.default.json_schema_extra["enum"] == [
            "id",
            "username",
            "role__name",
        ]
        assert set(inspect.signature(bare).parameters) == {
            "page",
            "items_per_page",
            "search",
            "search_column",
        }

    def test_no_fields_means_no_params(self):
        crud = CrudFactory(Role)
        crud.searchable_fields = None

        dep = crud.offset_paginate_params()

        assert set(inspect.signature(dep).parameters) == {"page", "items_per_page"}
        with pytest.raises(ValueError, match="conflicts with a reserved"):
            CrudFactory(
                _Reserved, facet_fields=[_Reserved.search]
            ).offset_paginate_params()
        with pytest.raises(ValueError, match="conflicts with a reserved"):
            CrudFactory(
                _Reserved, facet_fields=[_Reserved.order], order_fields=[_Reserved.id]
            ).offset_paginate_params()
        unordered = CrudFactory(_Reserved, facet_fields=[_Reserved.order])
        params = inspect.signature(unordered.offset_paginate_params()).parameters
        assert "order" in params

    @pytest.mark.anyio
    async def test_awaiting_the_dependency_collects_the_values(self):
        dep = UserSearchCrud.offset_paginate_params(default_order_field=User.username)
        plain = UserSearchCrud.offset_paginate_params(default_order="desc")

        given = await dep(
            page=1,
            items_per_page=20,
            search="ali",
            search_column="username",
            is_active=["true"],
            role__name=None,
            role__id=None,
            order_by="role__name",
            order="desc",
        )
        empty = await dep(page=1, items_per_page=20)
        none = await plain(page=1, items_per_page=20)

        assert given["search"] == "ali" and given["search_column"] == "username"
        assert given["filter_by"] == {"is_active": ["true"]}
        assert given["order_joins"] == [User.role]
        assert str(given["order_by"]).endswith("DESC")
        assert "search" not in empty and "search_column" not in empty
        assert empty["filter_by"] is None
        assert isinstance(empty["order_by"], UnaryExpression)
        assert str(empty["order_by"]).endswith("ASC")
        assert none["order_by"] is None
        assert inspect.signature(plain).parameters["order"].default.default == "desc"
        with pytest.raises(InvalidOrderFieldError) as exc:
            await dep(page=1, items_per_page=20, order_by="nope")
        assert exc.value.field == "nope"
        assert exc.value.valid_fields == ["role__name", "username"]

    @pytest.mark.anyio
    async def test_the_default_order_applies_without_order_fields(self):
        crud = CrudFactory(User)
        dep = crud.offset_paginate_params(
            default_order_field=User.username, default_order="desc"
        )
        off = crud.offset_paginate_params(
            default_order_field=User.username, order=False
        )

        result = await dep(page=1, items_per_page=20)

        assert str(result["order_by"]) == str(User.username.desc())
        assert not {"order_by", "order"} & set(inspect.signature(dep).parameters)
        assert "order_by" not in await off(page=1, items_per_page=20)

    @pytest.mark.anyio
    @_methods
    async def test_a_relation_order_field_joins_and_sorts(self, db_session, method):
        beta = await RoleCrud.create(db_session, RoleCreate(name="beta"))
        alpha = await RoleCrud.create(db_session, RoleCreate(name="alpha"))
        await _users(db_session, "u1", role=beta)
        await _users(db_session, "u2", role=alpha)
        await _users(db_session, "u3")
        dep = getattr(UserSearchCrud, f"{method}_paginate_params")()

        params = await dep(
            items_per_page=20, order_by="role__name", order="asc", **_paging(method)
        )
        result = await _paginate(
            UserSearchCrud, method, db_session, **params, schema=UserRead
        )

        usernames = [u.username for u in result.data]
        assert len(usernames) == 3
        if method == "offset":
            assert usernames.index("u2") < usernames.index("u1")

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "kwargs",
        [
            {"search": False, "filter": False, "order": False},
            {"search_fields": [], "facet_fields": [], "order_fields": []},
        ],
        ids=["flags", "empty-overrides"],
    )
    async def test_disabled_features_leave_the_response_metadata(
        self, db_session, kwargs
    ):
        await _users(db_session, "bob")

        off = await UserSearchCrud.offset_paginate(
            db_session,
            **(
                await UserSearchCrud.offset_paginate_params(**kwargs)(
                    page=1, items_per_page=10
                )
            ),
            schema=UserRead,
        )
        on = await UserSearchCrud.offset_paginate(
            db_session,
            **(
                await UserSearchCrud.offset_paginate_params()(page=1, items_per_page=10)
            ),
            schema=UserRead,
        )

        assert off.search_columns is None and off.order_columns is None
        assert off.filter_attributes is None
        assert on.search_columns == ["id", "username", "role__name"]
        assert on.order_columns == ["role__name", "username"]
        assert on.filter_attributes == {
            "is_active": [True],
            "role__name": [],
            "role__id": [],
        }

    def test_facet_keys_join_the_path(self):
        assert facet_keys([User.username, (User.role, Role.name)]) == [
            "username",
            "role__name",
        ]
        assert facet_keys([(User.role, Role.users, User.email)]) == [
            "role__users__email"
        ]
