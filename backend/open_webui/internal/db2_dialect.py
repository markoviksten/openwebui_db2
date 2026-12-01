"""IBM Db2 dialect customisations for Open WebUI.

Provides a sync dialect (``db2+ibm_db_owui``), the type compiler shared with the
async dialect in ``db2_async`` and an Alembic implementation. Built on ``ibm_db_sa``.

* ``JSON``/``Text``/``UnicodeText`` become ``CLOB`` (Db2 cannot index a CLOB) but
  ``VARCHAR(512)`` when the column is a key, unique, indexed or a foreign key.
* ``String`` without a length becomes ``VARCHAR(2048)`` instead of invalid DDL.
"""

from __future__ import annotations

import re
from typing import Any

from alembic.ddl.impl import DefaultImpl
from sqlalchemy.dialects import registry
from sqlalchemy.exc import CompileError
from sqlalchemy.schema import Column
from sqlalchemy.sql import operators, sqltypes
from sqlalchemy.sql.elements import BinaryExpression, False_, True_

from ibm_db_sa.base import DB2Compiler, DB2TypeCompiler
from ibm_db_sa.ibm_db import DB2Dialect_ibm_db

KEY_VARCHAR_LENGTH = 512
STRING_VARCHAR_LENGTH = 2048
# The ibm_db driver allocates a bind buffer proportional to the declared CLOB size
# (512M costs ~900 MB of RSS per column), so keep the declared size modest.
LOB_SIZE = '32M'


def _is_key_column(column: Any) -> bool:
    """Return True if the column takes part in a key, unique constraint, index or FK."""
    if not isinstance(column, Column):
        return False
    if column.primary_key or column.unique or column.index or column.foreign_keys:
        return True
    table = column.table
    if table is None:
        return False
    if any(col is column for index in table.indexes for col in index.columns):
        return True
    return any(col is column for c in table.constraints if hasattr(c, 'columns') for col in c.columns)


class OwuiDB2TypeCompiler(DB2TypeCompiler):
    """Type compiler mapping Open WebUI's unbounded types to Db2 types."""

    def _lob_or_key(self, type_: Any, **kw: Any) -> str:
        if _is_key_column(kw.get('type_expression')):
            return f'VARCHAR({KEY_VARCHAR_LENGTH})'
        return f'CLOB({LOB_SIZE})'

    def visit_JSON(self, type_: Any, **kw: Any) -> str:
        """JSON is stored as text."""
        return self._lob_or_key(type_, **kw)

    def visit_CLOB(self, type_: Any, **kw: Any) -> str:
        """Large text, or VARCHAR for key columns."""
        return self._lob_or_key(type_, **kw)

    def visit_TEXT(self, type_: Any, **kw: Any) -> str:
        """Large text, or VARCHAR for key columns."""
        return self._lob_or_key(type_, **kw)

    def visit_text(self, type_: Any, **kw: Any) -> str:
        """Large text, or VARCHAR for key columns."""
        return self._lob_or_key(type_, **kw)

    def visit_unicode_text(self, type_: Any, **kw: Any) -> str:
        """Large text (UTF-8 database), or VARCHAR for key columns."""
        return self._lob_or_key(type_, **kw)

    def visit_VARCHAR(self, type_: Any, **kw: Any) -> str:
        """VARCHAR with a default length when none is given."""
        return f'VARCHAR({type_.length or STRING_VARCHAR_LENGTH})'

    def visit_string(self, type_: Any, **kw: Any) -> str:
        """String with a default length when none is given."""
        return self.visit_VARCHAR(type_, **kw)

    def visit_unicode(self, type_: Any, **kw: Any) -> str:
        """Unicode strings are plain VARCHAR in a UTF-8 database."""
        return self.visit_VARCHAR(type_, **kw)


_SAFE_JSON_KEY = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')
_LARGE_JSON_KEYS = frozenset({'content', 'md', 'search_text', 'text', 'output', 'description'})


def _json_path(binary: Any) -> tuple[Any, str, str]:
    """Flatten nested JSON subscripts into ``(column_expr, '$.a.b[0]', last_key)``."""
    keys: list[Any] = []
    node = binary
    while isinstance(node, BinaryExpression) and node.operator in (
        operators.json_getitem_op,
        operators.json_path_getitem_op,
    ):
        value = node.right.value
        keys[:0] = list(value) if isinstance(value, (list, tuple)) else [value]
        node = node.left
    path = '$'
    for key in keys:
        if isinstance(key, int):
            path += f'[{key}]'
        elif _SAFE_JSON_KEY.match(str(key)):
            path += f'.{key}'
        else:
            raise CompileError(f'Unsupported JSON key for Db2: {key!r}')
    return node, path, str(keys[-1]) if keys else ''


class OwuiDB2Compiler(DB2Compiler):
    """Compile SQLAlchemy JSON subscripts to Db2 ``JSON_VALUE`` / ``JSON_QUERY``."""

    def for_update_clause(self, select: Any, **kw: Any) -> str:
        """Render FOR UPDATE as a Db2 lock-request clause (no debug f-string on ForUpdateArg)."""
        arg = getattr(select, '_for_update_arg', None)
        if arg is None:
            return ''
        clause = (
            ' WITH RS USE AND KEEP SHARE LOCKS' if getattr(arg, 'read', False) else ' WITH RS USE AND KEEP UPDATE LOCKS'
        )
        if getattr(arg, 'skip_locked', False):
            clause += ' SKIP LOCKED DATA'
        return clause

    def visit_json_getitem_op_binary(self, binary: Any, operator: Any, **kw: Any) -> str:
        """Render ``col['a']['b']`` and its ``as_string/as_boolean/as_integer`` casts."""
        column, path, last = _json_path(binary)
        col_sql = self.process(column, **kw)
        type_ = binary.type
        if isinstance(type_, sqltypes.JSON):
            return f"JSON_QUERY({col_sql}, '{path}' RETURNING CLOB(1M))"
        returning = 'CLOB(1M)' if last in _LARGE_JSON_KEYS else 'VARCHAR(32000)'
        value = f"JSON_VALUE({col_sql}, '{path}' RETURNING {returning})"
        if isinstance(type_, sqltypes.Boolean):
            return f"(CASE {value} WHEN 'true' THEN 1 WHEN 'false' THEN 0 END)"
        if isinstance(type_, sqltypes.Integer):
            return f'CAST({value} AS BIGINT)'
        if isinstance(type_, sqltypes.Numeric):
            return f'CAST({value} AS DOUBLE)'
        return value

    visit_json_path_getitem_op_binary = visit_json_getitem_op_binary

    def _is_bool(self, binary: Any, operator: Any, negate: bool, **kw: Any) -> str:
        """Render ``x IS [NOT] TRUE/FALSE`` as NULL-safe integer comparisons."""
        right = binary.right
        if not isinstance(right, (True_, False_)):
            op = ' IS NOT ' if negate else ' IS '
            return self.process(binary.left, **kw) + op + self.process(right, **kw)
        target = 1 if isinstance(right, True_) else 0
        left = self.process(binary.left, **kw)
        other = 1 - target
        if negate:
            return f'(COALESCE({left}, {other}) <> {target})'
        return f'(COALESCE({left}, {other}) = {target})'

    def visit_is__binary(self, binary: Any, operator: Any, **kw: Any) -> str:
        """Render ``IS`` with boolean literals."""
        return self._is_bool(binary, operator, False, **kw)

    def visit_is_not_binary(self, binary: Any, operator: Any, **kw: Any) -> str:
        """Render ``IS NOT`` with boolean literals."""
        return self._is_bool(binary, operator, True, **kw)


def drop_partial_indexes(metadata: Any) -> None:
    """Remove PostgreSQL/SQLite partial indexes from metadata; Db2 has no partial indexes."""
    for table in metadata.tables.values():
        for index in list(table.indexes):
            opts = index.dialect_options
            if opts['postgresql']['where'] is not None or opts['sqlite']['where'] is not None:
                table.indexes.discard(index)


class OwuiDB2Mixin:
    """Shared dialect settings: ``db2`` name, type compiler and JSON codec hooks."""

    name = 'db2'
    type_compiler = OwuiDB2TypeCompiler
    type_compiler_cls = OwuiDB2TypeCompiler
    statement_compiler = OwuiDB2Compiler
    supports_native_json = False

    def do_execute(self, cursor: Any, statement: str, parameters: Any, context: Any = None) -> None:
        """Execute a statement; Db2 warnings (SQLSTATE 01xxx, e.g. SQL0605W) are not errors."""
        try:
            super().do_execute(cursor, statement, parameters, context)
        except self.dbapi.Warning:
            pass

    def __init__(self, json_serializer: Any = None, json_deserializer: Any = None, **kwargs: Any) -> None:
        """Accept the engine's JSON codec like the PostgreSQL dialects do."""
        super().__init__(**kwargs)
        self._json_serializer = json_serializer
        self._json_deserializer = json_deserializer


class DB2Dialect_owui(OwuiDB2Mixin, DB2Dialect_ibm_db):
    """Sync dialect (``db2+ibm_db_owui``) used for startup, Alembic and config."""

    driver = 'ibm_db_owui'
    supports_statement_cache = True


class Db2Impl(DefaultImpl):
    """Alembic implementation for Db2 (DDL is not transactional)."""

    __dialect__ = 'db2'
    transactional_ddl = False


def register() -> None:
    """Register the Open WebUI Db2 dialects with SQLAlchemy (idempotent)."""
    registry.register('db2.ibm_db_owui', 'open_webui.internal.db2_dialect', 'DB2Dialect_owui')
    registry.register('db2.ibm_db_async', 'open_webui.internal.db2_async', 'DB2Dialect_ibm_db_async')


register()
