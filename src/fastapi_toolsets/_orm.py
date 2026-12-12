"""SQLAlchemy state and expression helpers."""

from collections.abc import Iterable, Sequence
from typing import Any

from sqlalchemy import FromClause, Table, tuple_
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Mapper
from sqlalchemy.sql.base import Executable
from sqlalchemy.sql.elements import ClauseElement


def key_expr(columns: Sequence[Any]) -> Any:
    """*columns* as one comparable expression: the column, or a tuple of them."""
    return columns[0] if len(columns) == 1 else tuple_(*columns)


def joined_tables(targets: Iterable[Any]) -> list[Any]:
    """Tables that joining *targets*, mapped classes or tables, brings in.

    An aliased target is left out: it can never repeat a table.
    """
    tables: list[Any] = []
    for target in targets:
        info = sa_inspect(target, raiseerr=False)
        if isinstance(info, Mapper):
            tables.extend(info.tables)
        elif isinstance(info, Table):
            tables.append(info)
    return tables


def is_to_many(rels: Iterable[Any]) -> bool:
    """True if the relationship path *rels* crosses a collection."""
    return any(rel.property.uselist for rel in rels)


def is_expired(obj: Any) -> bool:
    """True when *obj* or any of its attributes must be re-read from the database."""
    state = sa_inspect(obj)
    return bool(state.expired or state.expired_attributes)


def loaded_relationships(obj: Any) -> set[str]:
    """Relationship keys currently loaded on *obj*."""
    state = sa_inspect(obj, raiseerr=False)
    if state is None:
        return set()
    unloaded = state.unloaded
    return {
        rel.key
        for rel in state.mapper.relationships
        if rel.key not in unloaded and rel.lazy not in ("dynamic", "write_only")
    }


class TablesStatement(Executable, ClauseElement):
    """``{prefix} {tables} {suffix}`` with the table names rendered by the dialect.

    Names are quoted and schema-qualified, and ``schema_translate_map`` applies.
    """

    inherit_cache = False

    def __init__(
        self, prefix: str, tables: Sequence[FromClause], suffix: str = ""
    ) -> None:
        self.prefix = prefix
        self.tables = list(tables)
        self.suffix = suffix


@compiles(TablesStatement)
def _compile_tables_statement(
    element: TablesStatement, compiler: Any, **kw: Any
) -> str:
    names = ", ".join(compiler.preparer.format_table(t) for t in element.tables)
    return " ".join(p for p in (element.prefix, names, element.suffix) if p)
