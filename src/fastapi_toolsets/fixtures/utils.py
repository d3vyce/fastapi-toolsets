"""Fixture loading utilities for database seeding."""

import inspect
from collections.abc import Iterator
from enum import Enum
from itertools import chain
from typing import Any, TypeVar, cast

from sqlalchemy import ColumnElement, Table, Text, case, literal, or_, select
from sqlalchemy import cast as sa_cast
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import DeclarativeBase, selectinload
from sqlalchemy.orm.exc import UnmappedColumnError
from sqlalchemy.orm.interfaces import MANYTOONE, ExecutableOption, ORMOption

from .._orm import is_expired
from ..db import transaction
from ..logger import get_logger
from .enum import LoadStrategy
from .registry import (
    Fixture,
    FixtureRegistry,
    LookupRows,
    _lookups_in,
    _normalize_contexts,
    _Snapshot,
)

logger = get_logger()

_T = TypeVar("_T")

_MAX_PARAMS = 32767
"""Most parameters asyncpg accepts in one statement."""


def _instance_to_dict(instance: DeclarativeBase) -> dict[str, Any]:
    """Extract column values from a model instance, skipping unset server-default columns."""
    state = sa_inspect(instance)
    state_dict = state.dict
    result: dict[str, Any] = {}
    for prop in state.mapper.column_attrs:
        if prop.key not in state_dict:
            continue
        val = state_dict[prop.key]
        if val is None:
            col = prop.columns[0]

            if (
                col.server_default is not None
                or (col.default is not None and col.default.is_callable)
                or col.autoincrement is True
            ):
                continue
        result[prop.key] = val
    return result


def _get_table_chain(model_cls: type[DeclarativeBase]) -> list[type[DeclarativeBase]]:
    """Return [root, ..., model_cls] for joined-table inheritance, or [model_cls]."""
    chain: list[type[DeclarativeBase]] = []
    current = sa_inspect(model_cls)
    while current is not None:
        chain.append(current.class_)
        current = current.inherits
    chain.reverse()
    seen: set[int] = set()
    result: list[type[DeclarativeBase]] = []
    for cls in chain:
        tid = id(cls.__table__)
        if tid not in seen:  # pragma: no branch
            seen.add(tid)
            result.append(cls)
    return result


def _attr_key(model_cls: type[DeclarativeBase], col: Any) -> str | None:
    """Attribute name mapping *col* on *model_cls*, or None if unmapped."""
    try:
        return sa_inspect(model_cls).get_property_by_column(col).key
    except UnmappedColumnError:
        return None


def _instance_to_dict_for_cls(
    instance: DeclarativeBase, cls: type[DeclarativeBase]
) -> dict[str, Any]:
    """Values for the columns of cls's own table, keyed by column key."""
    values = _instance_to_dict(instance)
    result: dict[str, Any] = {}
    for col in cls.__table__.columns:
        key = _attr_key(type(instance), col)
        if key is not None and key in values:
            result[col.key] = values[key]
    return result


def _group_by_type(
    instances: list[DeclarativeBase],
) -> list[tuple[type[DeclarativeBase], list[DeclarativeBase]]]:
    """Group instances by their concrete model class, preserving insertion order."""
    groups: dict[type[DeclarativeBase], list[DeclarativeBase]] = {}
    for instance in instances:
        groups.setdefault(type(instance), []).append(instance)
    return list(groups.items())


def _group_by_column_set(
    dicts: list[dict[str, Any]],
    instances: list[DeclarativeBase],
) -> list[tuple[list[dict[str, Any]], list[DeclarativeBase]]]:
    """Group (dict, instance) pairs by their dict key sets."""
    groups: dict[
        frozenset[str], tuple[list[dict[str, Any]], list[DeclarativeBase]]
    ] = {}
    for d, inst in zip(dicts, instances):
        key = frozenset(d)
        if key not in groups:
            groups[key] = ([], [])
        groups[key][0].append(d)
        groups[key][1].append(inst)
    return list(groups.values())


def _grouped_table_dicts(
    model_cls: type[DeclarativeBase], instances: list[DeclarativeBase]
) -> Iterator[
    tuple[type[DeclarativeBase], list[dict[str, Any]], list[DeclarativeBase]]
]:
    """Yield (cls, group_dicts, group_instances) per table in the inheritance
    chain and per column-set group.

    A group of empty dicts is kept: its rows take every column's default.
    """
    for cls in _get_table_chain(model_cls):
        dicts = [_instance_to_dict_for_cls(i, cls) for i in instances]
        for group_dicts, group_instances in _group_by_column_set(dicts, instances):
            yield cls, group_dicts, group_instances


def _chunks(items: list[_T], size: int) -> Iterator[list[_T]]:
    """Split *items* into lists of at most *size*."""
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _rows_per_statement(table: Table) -> int:
    """Rows of *table* one INSERT ... VALUES can hold."""
    # Column defaults add parameters, so count every column. One row's worth is
    # kept for the ``onupdate`` values of a MERGE.
    return max(1, _MAX_PARAMS // len(table.columns) - 1)


class _ContextNeeded(Exception):
    """An ``onupdate`` callable read its execution context."""


class _NoContext:
    """Stands for the execution context, which an upsert does not have."""

    def __getattr__(self, name: str) -> Any:
        raise _ContextNeeded


def _onupdate_values(
    table: Table, excluded: Any, update_cols: list[str]
) -> dict[str, ColumnElement[Any]]:
    """``onupdate`` values for an upsert, applied only to rows it changes."""
    # Compared as text: some types, such as json, have no equality operator.
    changed = or_(
        *(
            sa_cast(table.c[key], Text).is_distinct_from(sa_cast(excluded[key], Text))
            for key in update_cols
        )
    )
    values: dict[str, ColumnElement[Any]] = {}
    for col in table.columns:
        if col.onupdate is None or col.primary_key or col.key in update_cols:
            continue
        default = cast(Any, col.onupdate)
        if default.is_sequence:
            new = default.next_value()
        elif default.is_clause_element:
            new = default.arg
        elif default.is_callable:
            try:
                new = literal(default.arg(_NoContext()), col.type)
            except _ContextNeeded:
                continue
        else:
            new = literal(default.arg, col.type)
        values[col.key] = case((changed, new), else_=col)
    return values


async def _batch_insert(
    session: AsyncSession,
    model_cls: type[DeclarativeBase],
    instances: list[DeclarativeBase],
) -> None:
    """INSERT all instances, raises on conflict."""
    for cls, group_dicts, group_instances in _grouped_table_dicts(model_cls, instances):
        table = cast(Table, cls.__table__)
        missing_pk_cols = [
            col for col in table.primary_key.columns if col.key not in group_dicts[0]
        ]
        if not missing_pk_cols:
            await session.execute(pg_insert(table), group_dicts)
            continue
        stmt = pg_insert(table).returning(
            *missing_pk_cols, sort_by_parameter_order=True
        )
        result = await session.execute(stmt, group_dicts)
        for inst, row in zip(group_instances, result):
            for col, val in zip(missing_pk_cols, row):
                setattr(inst, cast(str, _attr_key(model_cls, col)), val)


async def _batch_merge(
    session: AsyncSession,
    model_cls: type[DeclarativeBase],
    instances: list[DeclarativeBase],
) -> None:
    """UPSERT: insert new rows, update existing ones with the provided values."""
    for cls, group_dicts, _ in _grouped_table_dicts(model_cls, instances):
        table = cast(Table, cls.__table__)
        pk_names = [col.name for col in table.primary_key]
        pk_names_set = set(pk_names)
        own_col_keys = {col.key for col in table.columns}
        non_pk_cols = [k for k in own_col_keys if k not in pk_names_set]

        inserted_keys = set(group_dicts[0])
        update_cols = [col for col in non_pk_cols if col in inserted_keys]

        for chunk in _chunks(group_dicts, _rows_per_statement(table)):
            stmt = pg_insert(table).values(chunk)
            if update_cols:
                stmt = stmt.on_conflict_do_update(
                    index_elements=pk_names,
                    set_={
                        **{col: stmt.excluded[col] for col in update_cols},
                        **_onupdate_values(table, stmt.excluded, update_cols),
                    },
                )
            else:
                stmt = stmt.on_conflict_do_nothing(index_elements=pk_names)

            await session.execute(stmt)


async def _batch_skip_existing(
    session: AsyncSession,
    model_cls: type[DeclarativeBase],
    instances: list[DeclarativeBase],
) -> list[DeclarativeBase]:
    """INSERT only rows that do not already exist; return the inserted ones."""
    if len(_get_table_chain(model_cls)) > 1:
        loaded: list[DeclarativeBase] = []
        for inst in instances:
            pk = _get_primary_key(inst)
            if pk is None or not await session.get(model_cls, pk):
                session.add(inst)
                loaded.append(inst)
        await session.flush()
        return loaded

    mapper = model_cls.__mapper__
    table = cast(Table, model_cls.__table__)
    pk_names = [col.name for col in mapper.primary_key]

    no_pk: list[DeclarativeBase] = []
    with_pk_pairs: list[tuple[DeclarativeBase, Any]] = []
    for inst in instances:
        pk = _get_primary_key(inst)
        if pk is None:
            no_pk.append(inst)
        else:
            with_pk_pairs.append((inst, pk))

    loaded = list(no_pk)
    if no_pk:
        no_pk_dicts = [_instance_to_dict_for_cls(i, model_cls) for i in no_pk]
        for group_dicts, group_instances in _group_by_column_set(no_pk_dicts, no_pk):
            stmt = pg_insert(table).returning(
                *mapper.primary_key, sort_by_parameter_order=True
            )
            result = await session.execute(stmt, group_dicts)
            for inst, row in zip(group_instances, result):
                for col, val in zip(mapper.primary_key, row):
                    setattr(inst, cast(str, _attr_key(model_cls, col)), val)

    if with_pk_pairs:
        with_pk = [i for i, _ in with_pk_pairs]
        with_pk_dicts = [_instance_to_dict_for_cls(i, model_cls) for i in with_pk]
        for group_dicts, group_insts in _group_by_column_set(with_pk_dicts, with_pk):
            inserted_pks: set[Any] = set()
            for chunk in _chunks(group_dicts, _rows_per_statement(table)):
                stmt = (
                    pg_insert(table)
                    .values(chunk)
                    .on_conflict_do_nothing(index_elements=pk_names)
                )
                result = await session.execute(stmt.returning(*mapper.primary_key))
                inserted_pks.update(
                    row[0] if len(pk_names) == 1 else tuple(row) for row in result
                )
            loaded.extend(
                inst
                for inst, pk in zip(
                    group_insts, [_get_primary_key(i) for i in group_insts]
                )
                if pk in inserted_pks
            )

    return loaded


def _relationship_load_options(model: type[DeclarativeBase]) -> list[ExecutableOption]:
    """Build selectinload options for the direct relationships of a model."""
    return [
        selectinload(getattr(model, rel.key))
        for rel in model.__mapper__.relationships
        # Write-only and dynamic relationships cannot be eager loaded.
        if rel.lazy not in ("write_only", "dynamic")
    ]


async def _reload_with_relationships(
    session: AsyncSession,
    instances: list[DeclarativeBase],
    load_options: list[ExecutableOption],
) -> list[DeclarativeBase]:
    """Reload instances in a single bulk query with relationship eager-loading."""
    model = type(instances[0])
    mapper = model.__mapper__
    pk_cols = mapper.primary_key

    if len(pk_cols) == 1:
        pk_key = cast(str, _attr_key(model, pk_cols[0]))
        pk_attr = getattr(model, pk_key)
        # The identity stays readable on an expired row.
        pks = [(sa_inspect(i).identity or (getattr(i, pk_key),))[0] for i in instances]
        by_pk: dict[Any, DeclarativeBase] = {}
        for chunk in _chunks(pks, _MAX_PARAMS):
            result = await session.execute(
                select(model)
                .where(pk_attr.in_(chunk))
                .options(*load_options)
                .execution_options(populate_existing=True)
            )
            by_pk.update(
                (getattr(row, pk_key), row) for row in result.unique().scalars()
            )
        return [by_pk[pk] for pk in pks]

    # Composite PK: fall back to per-instance reload
    reloaded: list[DeclarativeBase] = []
    for instance in instances:
        pk = sa_inspect(instance).identity or _get_primary_key(instance)
        refreshed = await session.get(
            model,
            pk,
            options=cast(list[ORMOption], load_options),
            populate_existing=True,
        )
        if refreshed is not None:  # pragma: no branch
            reloaded.append(refreshed)
    return reloaded


async def _refresh_loaded(
    session: AsyncSession, instances: list[DeclarativeBase]
) -> list[DeclarativeBase]:
    """Re-select freshly written rows, eager-loading relationships."""
    if not instances:
        return []
    refreshed: list[DeclarativeBase | None] = [None] * len(instances)
    for model_cls, group in _group_by_type(instances):
        positions = [i for i, inst in enumerate(instances) if type(inst) is model_cls]
        load_options = _relationship_load_options(model_cls)
        for pos, new in zip(
            positions, await _reload_with_relationships(session, group, load_options)
        ):
            refreshed[pos] = new
    return cast(list[DeclarativeBase], refreshed)


async def _refresh_expired(
    session: AsyncSession, instances: list[DeclarativeBase]
) -> None:
    """Flush the changes of the hooks and re-read the rows they expired."""
    await session.flush()
    await _refresh_loaded(
        session,
        [i for i in instances if sa_inspect(i).persistent and is_expired(i)],
    )


async def _load_ordered(
    session: AsyncSession,
    registry: FixtureRegistry,
    ordered_names: list[str],
    strategy: LoadStrategy,
    contexts: tuple[str, ...] | None = None,
    *,
    run_hooks: bool = True,
    lookup_rows: LookupRows | None = None,
) -> dict[str, list[DeclarativeBase]]:
    """Load fixtures in order using batch Core INSERT statements."""
    results: dict[str, list[DeclarativeBase]] = {}
    lookups: LookupRows = {} if lookup_rows is None else lookup_rows

    def build(name: str) -> list[tuple[Fixture, list[DeclarativeBase]]]:
        variants = (
            registry.get_load_variants(name, *contexts)
            if contexts is not None
            else registry.get_variants(name)
        )
        with _lookups_in(lookups):
            built = [(v, list(v.func())) for v in variants]
        for variant, rows in built:
            if strategy is LoadStrategy.MERGE:
                _require_primary_keys(name, rows)
            _require_foreign_keys(name, rows, strategy)
            lookups[id(variant)] = (variant, [_Snapshot(row) for row in rows])
        return built

    # MERGE checks every fixture before any write. The other strategies build
    # each fixture after its dependencies, which may read their generated keys.
    prebuilt: dict[str, list[tuple[Fixture, list[DeclarativeBase]]]] = {}
    if strategy is LoadStrategy.MERGE:
        prebuilt = {name: build(name) for name in ordered_names}

    for name in ordered_names:
        built = prebuilt[name] if name in prebuilt else build(name)
        instances = [inst for _, rows in built for inst in rows]
        if not instances:
            results[name] = []
            continue

        model_name = type(instances[0]).__name__
        written: list[DeclarativeBase] = []

        async with transaction(session):
            for model_cls, group in _group_by_type(instances):
                match strategy:
                    case LoadStrategy.INSERT:
                        await _batch_insert(session, model_cls, group)
                        written.extend(group)
                    case LoadStrategy.MERGE:
                        await _batch_merge(session, model_cls, group)
                        written.extend(group)
                    case LoadStrategy.SKIP_EXISTING:
                        inserted = await _batch_skip_existing(session, model_cls, group)
                        written.extend(inserted)
                    case _:  # pragma: no cover
                        pass

            loaded = await _refresh_loaded(session, written)

            # The reload returns new objects in the order of *written*.
            reloaded = {id(old): new for old, new in zip(written, loaded)}
            pairs = [
                [
                    (snapshot, reloaded[id(row)])
                    for snapshot, row in zip(lookups[id(variant)][1], rows)
                    if id(row) in reloaded
                ]
                for variant, rows in built
            ]
            for snapshot, row in chain.from_iterable(pairs):
                snapshot.update_columns(row)

            hooks = [
                (variant.after_load, [row for _, row in kept])
                for (variant, _), kept in zip(built, pairs)
                if run_hooks and variant.after_load and kept
            ]
            if hooks:
                with _lookups_in(lookups):
                    for hook, hook_rows in hooks:
                        outcome = hook(session, hook_rows)
                        if inspect.isawaitable(outcome):
                            await outcome
                await _refresh_expired(session, loaded)
                for snapshot, row in chain.from_iterable(pairs):
                    snapshot.update_columns(row)

        results[name] = loaded
        logger.info("Loaded fixture '%s': %d %s(s)", name, len(loaded), model_name)

    return results


def _require_primary_keys(name: str, instances: list[DeclarativeBase]) -> None:
    """Raise ``ValueError`` if an instance has no primary key, which MERGE needs."""
    for instance in instances:
        if _get_primary_key(instance) is None:
            raise ValueError(
                f"Fixture '{name}': a {type(instance).__name__} instance has no "
                "primary key set. LoadStrategy.MERGE needs a primary key on every "
                "instance: set the keys or use LoadStrategy.INSERT."
            )


def _require_foreign_keys(
    name: str, instances: list[DeclarativeBase], strategy: LoadStrategy
) -> None:
    """Raise ``ValueError`` if a relationship is set without its foreign key."""
    for instance in instances:
        state = sa_inspect(instance)
        # Rows of an earlier load carry the relationships that were reloaded.
        if not state.transient:
            continue
        # This path goes through the unit of work, which fills the foreign keys.
        if (
            strategy is LoadStrategy.SKIP_EXISTING
            and len(_get_table_chain(type(instance))) > 1
        ):
            continue
        for rel in state.mapper.relationships:
            if rel.viewonly or rel.secondary is not None:
                continue
            for related in state.attrs[rel.key].history.added:
                if related is None:
                    continue
                holder = instance if rel.direction is MANYTOONE else related
                for _, column in rel.synchronize_pairs:
                    key = _attr_key(type(holder), column)
                    if key is None or getattr(holder, key) is not None:
                        continue
                    raise ValueError(
                        f"Fixture '{name}': {type(instance).__name__}.{rel.key} is "
                        f"set but {type(holder).__name__}.{key} is not. Fixtures "
                        "only write columns: set the foreign key, and return the "
                        "related rows from a fixture."
                    )


def _get_primary_key(instance: DeclarativeBase) -> Any | None:
    """Get the primary key value of a model instance."""
    model_cls = type(instance)
    pk_keys = [
        cast(str, _attr_key(model_cls, col)) for col in model_cls.__mapper__.primary_key
    ]

    if len(pk_keys) == 1:
        return getattr(instance, pk_keys[0], None)

    pk_values = tuple(getattr(instance, key, None) for key in pk_keys)
    if all(v is not None for v in pk_values):
        return pk_values
    return None


async def load_fixtures(
    session: AsyncSession,
    registry: FixtureRegistry,
    *names: str,
    strategy: LoadStrategy = LoadStrategy.MERGE,
    run_hooks: bool = True,
) -> dict[str, list[DeclarativeBase]]:
    """Load specific fixtures by name with dependencies.

    All context variants of each requested fixture are loaded and merged.

    Args:
        session: Database session
        registry: Fixture registry
        *names: Fixture names to load (dependencies auto-resolved)
        strategy: How to handle existing records
        run_hooks: Call the fixtures' ``after_load`` hooks

    Returns:
        Dict mapping fixture names to loaded instances
    """
    ordered = registry.resolve_dependencies(*names)
    return await _load_ordered(
        session, registry, ordered, strategy, run_hooks=run_hooks
    )


async def load_fixtures_by_context(
    session: AsyncSession,
    registry: FixtureRegistry,
    *contexts: str | Enum,
    strategy: LoadStrategy = LoadStrategy.MERGE,
    run_hooks: bool = True,
) -> dict[str, list[DeclarativeBase]]:
    """Load all fixtures for specific contexts.

    Args:
        session: Database session
        registry: Fixture registry
        *contexts: Contexts to load (e.g., ``Context.TESTING``, or plain
            strings for custom contexts)
        strategy: How to handle existing records
        run_hooks: Call the fixtures' ``after_load`` hooks

    Returns:
        Dict mapping fixture names to loaded instances
    """
    context_strings = tuple(_normalize_contexts(contexts))
    ordered = registry.resolve_context_dependencies(*contexts)
    return await _load_ordered(
        session,
        registry,
        ordered,
        strategy,
        contexts=context_strings,
        run_hooks=run_hooks,
    )
