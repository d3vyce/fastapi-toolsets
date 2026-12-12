"""Row-watching helpers: poll a database row until it changes."""

import asyncio
from typing import Any, TypeVar

from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlalchemy.orm import DeclarativeBase

from ..exceptions import NotFoundError

_M = TypeVar("_M", bound=DeclarativeBase)


async def wait_for_row_change(
    session: AsyncSession,
    model: type[_M],
    pk_value: Any,
    *,
    columns: list[str] | None = None,
    interval: float = 0.5,
    timeout: float | None = None,
) -> _M:
    """Poll a database row until a change is detected.

    Queries the row every ``interval`` seconds and returns the model instance
    once a change is detected in any column (or only the specified ``columns``).

    Args:
        session: AsyncSession instance.
        model: SQLAlchemy model class.
        pk_value: Primary key value of the row to watch.
        columns: Optional list of column names to watch. If None, all columns
            are watched.
        interval: Polling interval in seconds (default: 0.5).
        timeout: Maximum time to wait in seconds. None means wait forever.

    Returns:
        The refreshed model instance with updated values.

    Raises:
        NotFoundError: If the row does not exist or is deleted during polling.
        TimeoutError: If timeout expires before a change is detected.

    Example:
        ```python
        from fastapi_toolsets.db import wait_for_row_change

        # Wait for any column to change
        updated = await wait_for_row_change(session, User, user_id)

        # Watch specific columns with a timeout
        updated = await wait_for_row_change(
            session, User, user_id,
            columns=["status", "email"],
            interval=1.0,
            timeout=30.0,
        )
        ```
    """
    bind = getattr(session, "bind", None)
    if bind is None:
        raise TypeError(
            "wait_for_row_change requires a session bound to an engine "
            "(session.bind is None)"
        )
    # Join a caller's open transaction through a savepoint, so a failed or
    # cancelled poll only rolls back its own savepoint.
    join_mode = (
        "create_savepoint"
        if isinstance(bind, AsyncConnection) and bind.in_transaction()
        else "conditional_savepoint"
    )
    # Carry the session's execution options over, e.g. ``schema_translate_map``.
    watcher = AsyncSession(
        bind=bind,
        expire_on_commit=False,
        join_transaction_mode=join_mode,
        execution_options=session.sync_session.execution_options,
    )
    try:

        async def _reload() -> _M | None:
            async with watcher.begin():
                return await watcher.get(model, pk_value, populate_existing=True)

        instance = await _reload()
        if instance is None:
            raise NotFoundError(f"{model.__name__} with pk={pk_value!r} not found")

        if columns is not None:
            watch_cols = columns
        else:
            watch_cols = [attr.key for attr in model.__mapper__.column_attrs]

        initial = {col: getattr(instance, col) for col in watch_cols}

        elapsed = 0.0
        while True:
            await asyncio.sleep(interval)
            elapsed += interval

            if timeout is not None and elapsed >= timeout:
                raise TimeoutError(
                    f"No change detected on {model.__name__} "
                    f"with pk={pk_value!r} within {timeout}s"
                )

            instance = await _reload()

            if instance is None:
                raise NotFoundError(
                    f"{model.__name__} with pk={pk_value!r} was deleted"
                )

            current = {col: getattr(instance, col) for col in watch_cols}
            if current != initial:
                return instance
    finally:
        await watcher.close()
