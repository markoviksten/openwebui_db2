"""Dialect-portable helpers for statements that differ between databases."""

from __future__ import annotations

from typing import Any, Sequence

from sqlalchemy import String, literal
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.functions import FunctionElement


def is_db2(bind: Any) -> bool:
    """Return True if the engine/connection/session bind uses the Db2 dialect."""
    return getattr(getattr(bind, 'dialect', None), 'name', None) == 'db2'


# Db2 limits on recursive CTEs: explicit JOIN ... ON and plain UNION are rejected, so the
# recursive member must use an implicit join and UNION ALL guarded by a depth counter.
DB2_MAX_RECURSION_DEPTH = 50


def recursive_cte(base: Any, step: Any, name: str | None = None) -> Any:
    """Build a recursive CTE from ``base`` and ``step(chain)`` (a select using implicit joins).

    On PostgreSQL/SQLite this is ``base UNION step`` (terminates on cycles). On Db2 it is
    ``UNION ALL`` with a depth column capped at ``DB2_MAX_RECURSION_DEPTH``; callers must
    select columns by name and not depend on the extra ``depth`` column.
    """
    from open_webui.internal.db import engine

    if engine.dialect.name != 'db2':
        chain = base.cte(name, recursive=True)
        return chain.union(step(chain))
    chain = base.add_columns(literal(0).label('depth')).cte(name, recursive=True)
    return chain.union_all(
        step(chain).add_columns((chain.c.depth + 1).label('depth')).where(chain.c.depth < DB2_MAX_RECURSION_DEPTH)
    )


async def insert_ignore_conflicts(db: Any, model: Any, rows: Sequence[dict], index_elements: Sequence[str]) -> None:
    """Insert rows, skipping those that violate a unique constraint.

    Uses ``ON CONFLICT DO NOTHING`` on PostgreSQL/SQLite. Db2 has no such clause, so each
    row is inserted in its own savepoint and unique violations are ignored.
    The caller commits.
    """
    if not rows:
        return
    dialect = db.bind.dialect.name
    if dialect == 'sqlite':
        from sqlalchemy.dialects.sqlite import insert
    elif dialect == 'postgresql':
        from sqlalchemy.dialects.postgresql import insert
    else:
        for row in rows:
            try:
                async with db.begin_nested():
                    await db.execute(model.__table__.insert().values(**row))
            except IntegrityError:
                continue
        return
    await db.execute(insert(model).on_conflict_do_nothing(index_elements=list(index_elements)), list(rows))


class JsonValue(FunctionElement):
    """Db2 ``JSON_VALUE(column, path RETURNING VARCHAR(n))`` with a dynamic SQL path expression."""

    type = String()
    inherit_cache = True
    name = 'json_value'

    def __init__(self, column: Any, path: Any, returning: str = 'VARCHAR(32000)') -> None:
        """Build the call; *path* is a SQL expression, *returning* the Db2 return type."""
        super().__init__(column, path)
        self.returning = returning


@compiles(JsonValue)
def _compile_json_value(element: JsonValue, compiler: Any, **kw: Any) -> str:
    """Render ``JSON_VALUE`` with an explicit return type."""
    column, path = list(element.clauses)
    return f'JSON_VALUE({compiler.process(column, **kw)}, {compiler.process(path, **kw)} RETURNING {element.returning})'


class JsonQuery(FunctionElement):
    """Db2 ``JSON_QUERY(column, path RETURNING CLOB(1M))`` with a dynamic SQL path expression."""

    type = String()
    inherit_cache = True
    name = 'json_query'


@compiles(JsonQuery)
def _compile_json_query(element: JsonQuery, compiler: Any, **kw: Any) -> str:
    """Render ``JSON_QUERY`` returning a CLOB."""
    column, path = list(element.clauses)
    return f'JSON_QUERY({compiler.process(column, **kw)}, {compiler.process(path, **kw)} RETURNING CLOB(1M))'
