"""
IBM Db2 vector backend (Db2 12.1+ native ``VECTOR`` type and ``VECTOR_DISTANCE``).

Chunks live in one table (``DOCUMENT_CHUNK``) partitioned by ``COLLECTION_NAME``, like the
pgvector backend. Vectors shorter than ``DB2_VECTOR_LENGTH`` are zero-padded (this keeps
cosine/euclidean ranking intact), longer vectors are rejected.
"""

from __future__ import annotations

import logging
import math
import re
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Tuple

from open_webui.config import (
    DB2_VECTOR_CREATE_INDEX,
    DB2_VECTOR_DB_URL,
    DB2_VECTOR_DISTANCE_STRATEGY,
    DB2_VECTOR_INITIALIZE_MAX_VECTOR_LENGTH,
    DB2_VECTOR_POOL_SIZE,
    DB2_VECTOR_SCHEMA,
)
from open_webui.internal import db2_dialect  # noqa: F401  # registers the Db2 dialects
from open_webui.retrieval.vector.main import GetResult, SearchResult, VectorDBBase, VectorItem
from open_webui.retrieval.vector.utils import process_metadata
from open_webui.utils.json_codec import JSONCodec
from sqlalchemy import create_engine
from sqlalchemy.engine import Connection
from sqlalchemy.pool import QueuePool

log = logging.getLogger(__name__)

TABLE = 'DOCUMENT_CHUNK'
_SAFE_KEY = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')
_SAFE_IDENT = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')


def _vector_literal(vec: List[float], length: int) -> str:
    """Format a vector as Db2 text ``[a,b,...]``, zero-padded to ``length``."""
    if len(vec) > length:
        raise ValueError(f'Embedding has {len(vec)} dimensions but DB2_VECTOR_INITIALIZE_MAX_VECTOR_LENGTH is {length}')
    values = [float(x) for x in vec] + [0.0] * (length - len(vec))
    return '[' + ','.join(repr(v) for v in values) + ']'


def _safe_json(value: Any) -> Dict[str, Any]:
    """Return a metadata dict from a stored JSON string (``{}`` on anything unusable)."""
    if isinstance(value, dict):
        return value
    if isinstance(value, (bytes, bytearray)):
        value = value.decode('utf-8', 'replace')
    if isinstance(value, str) and value:
        try:
            parsed = JSONCodec.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


class Db2VectorClient(VectorDBBase):
    """Vector store on IBM Db2 using the native VECTOR type."""

    def __init__(self) -> None:
        """Connect, then create the chunk table and (optionally) the vector index."""
        if not DB2_VECTOR_DB_URL:
            raise ValueError('Db2 vector backend requires DB2_VECTOR_DB_URL (or a db2:// DATABASE_URL).')
        self.length = int(DB2_VECTOR_INITIALIZE_MAX_VECTOR_LENGTH)
        strategy = DB2_VECTOR_DISTANCE_STRATEGY
        if strategy not in ('cosine', 'euclidean', 'dot'):
            raise ValueError("DB2_VECTOR_DISTANCE_STRATEGY must be 'cosine', 'euclidean' or 'dot'")
        self.strategy = strategy
        schema = DB2_VECTOR_SCHEMA
        if schema and not _SAFE_IDENT.match(schema):
            raise ValueError('DB2_VECTOR_SCHEMA must be a plain identifier')
        self.table = f'{schema.upper()}.{TABLE}' if schema else TABLE
        self.index_name = f'{schema.upper()}.{TABLE}_VEC_IDX' if schema else f'{TABLE}_VEC_IDX'
        self.engine = create_engine(
            DB2_VECTOR_DB_URL,
            poolclass=QueuePool,
            pool_size=DB2_VECTOR_POOL_SIZE,
            max_overflow=0,
            pool_pre_ping=True,
            pool_recycle=3600,
        )
        self._init_schema(DB2_VECTOR_CREATE_INDEX)

    @contextmanager
    def _conn(self) -> Iterator[Connection]:
        """Yield a pooled connection; roll back on error, commit on success."""
        with self.engine.connect() as conn:
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def _init_schema(self, create_index: bool) -> None:
        """Create the chunk table and index if they do not exist yet."""
        with self._conn() as conn:
            exists = conn.exec_driver_sql(
                'SELECT 1 FROM SYSCAT.TABLES WHERE TABSCHEMA = COALESCE(?, CURRENT SCHEMA) AND TABNAME = ?',
                (DB2_VECTOR_SCHEMA.upper() or None, TABLE),
            ).fetchone()
            if exists:
                return
            conn.exec_driver_sql(
                f'CREATE TABLE {self.table} ('
                'ID VARCHAR(512) NOT NULL PRIMARY KEY, '
                'COLLECTION_NAME VARCHAR(512) NOT NULL, '
                f'EMBEDDING VECTOR({self.length}, FLOAT32), '
                'TEXT CLOB(16M), VMETADATA CLOB(4M))'
            )
            conn.exec_driver_sql(f'CREATE INDEX {TABLE}_COLL_IDX ON {self.table} (COLLECTION_NAME)')
        if create_index:
            try:
                with self._conn() as conn:
                    conn.exec_driver_sql(
                        f'CREATE VECTOR INDEX {self.index_name} ON {self.table} (EMBEDDING) '
                        f'WITH DISTANCE {self._metric()}'
                    )
            except Exception as e:  # index is an optimisation only
                log.warning('Db2 vector index not created: %s', str(e).splitlines()[0][:200])

    def _metric(self) -> str:
        """Db2 metric keyword for the configured strategy."""
        return {'cosine': 'COSINE', 'euclidean': 'EUCLIDEAN', 'dot': 'DOT'}[self.strategy]

    def _score(self, dist: float) -> float:
        """Convert a Db2 distance into a score where higher is better."""
        if math.isnan(dist) or math.isinf(dist):
            return 0.0
        if self.strategy == 'cosine':
            return min(1.0, max(0.0, 1.0 - dist))
        if self.strategy == 'dot':
            return -dist  # Db2 DOT distance is the negated dot product
        return 1.0 / (1.0 + max(0.0, dist))

    def _filter_sql(self, expr: Any) -> Tuple[str, List[Any]]:
        """Translate a Mongo-like filter (``$and``/``$or``/``$in``/equality) into SQL + params."""
        if not expr or not isinstance(expr, dict):
            return '', []
        for op, joiner in (('$and', ' AND '), ('$or', ' OR ')):
            if op in expr:
                parts: List[str] = []
                params: List[Any] = []
                for sub in expr.get(op) or []:
                    sql, p = self._filter_sql(sub)
                    if sql:
                        parts.append(sql)
                        params.extend(p)
                return ('(' + joiner.join(parts) + ')' if parts else ''), params
        clauses: List[str] = []
        params = []
        for key, value in expr.items():
            if key.startswith('$'):
                continue
            if not _SAFE_KEY.match(key):
                raise ValueError(f'Unsupported metadata filter key: {key!r}')
            col = f"JSON_VALUE(VMETADATA, '$.{key}' RETURNING VARCHAR(512))"
            if isinstance(value, dict) and '$in' in value:
                values = [str(v) for v in (value.get('$in') or [])]
                if not values:
                    clauses.append('1=0')
                    continue
                clauses.append(f'{col} IN ({",".join(["CAST(? AS VARCHAR(512))"] * len(values))})')
                params.extend(values)
            else:
                clauses.append(f'{col} = CAST(? AS VARCHAR(512))')
                params.append(str(value))
        return ('(' + ' AND '.join(clauses) + ')' if clauses else ''), params

    def _rows(self, items: List[VectorItem], collection_name: str) -> List[Tuple[Any, ...]]:
        """Build insert parameter tuples."""
        rows = []
        for item in items:
            meta = process_metadata(item.get('metadata') or {})
            rows.append(
                (
                    str(item['id']),
                    collection_name,
                    _vector_literal(item['vector'], self.length),
                    item.get('text') or '',
                    JSONCodec.dumps(meta),
                )
            )
        return rows

    def _insert_rows(self, conn: Connection, rows: List[Tuple[Any, ...]]) -> None:
        """Insert prepared rows using one statement per row (CLOB binds are not batchable)."""
        sql = (
            f'INSERT INTO {self.table} (ID, COLLECTION_NAME, EMBEDDING, TEXT, VMETADATA) '
            f'VALUES (?, ?, VECTOR(?, {self.length}, FLOAT32), ?, ?)'
        )
        for row in rows:
            conn.exec_driver_sql(sql, row)

    def insert(self, collection_name: str, items: List[VectorItem]) -> None:
        """Insert items; rows whose id already exists are replaced."""
        self.upsert(collection_name, items)

    def upsert(self, collection_name: str, items: List[VectorItem]) -> None:
        """Insert or replace items by id in one transaction."""
        if not items:
            return
        rows = self._rows(items, collection_name)
        with self._conn() as conn:
            ids = [r[0] for r in rows]
            for start in range(0, len(ids), 500):
                batch = ids[start : start + 500]
                conn.exec_driver_sql(
                    f'DELETE FROM {self.table} WHERE ID IN ({",".join("?" * len(batch))})', tuple(batch)
                )
            self._insert_rows(conn, rows)

    def search(
        self,
        collection_name: str,
        vectors: List[List[float]],
        filter: Optional[Dict[str, Any]] = None,
        limit: int = 10,
    ) -> Optional[SearchResult]:
        """Return the ``limit`` nearest chunks per query vector; scores are higher-is-better."""
        if not vectors:
            return None
        fsql, fparams = self._filter_sql(filter or {})
        where = 'COLLECTION_NAME = ?' + (f' AND {fsql}' if fsql else '')
        metric = self._metric()
        sql = (
            f'SELECT ID, TEXT, VMETADATA, '
            f'VECTOR_DISTANCE(EMBEDDING, VECTOR(?, {self.length}, FLOAT32), {metric}) AS DIST '
            f'FROM {self.table} WHERE {where} ORDER BY DIST ASC FETCH FIRST {max(1, int(limit))} ROWS ONLY'
        )
        ids, dists, docs, metas = [], [], [], []
        try:
            with self._conn() as conn:
                for vec in vectors:
                    rows = conn.exec_driver_sql(
                        sql, (_vector_literal(vec, self.length), collection_name, *fparams)
                    ).fetchall()
                    ids.append([str(r[0]) for r in rows])
                    docs.append([r[1] or '' for r in rows])
                    metas.append([_safe_json(r[2]) for r in rows])
                    dists.append([self._score(float(r[3])) for r in rows])
        except Exception as e:
            log.exception('[DB2_VECTOR] search() failed: %s', e)
            return None
        return SearchResult(ids=ids, distances=dists, documents=docs, metadatas=metas)

    def _result(self, rows: List[Any]) -> Optional[GetResult]:
        """Wrap rows (ID, TEXT, VMETADATA) as a GetResult or None when empty."""
        if not rows:
            return None
        return GetResult(
            ids=[[str(r[0]) for r in rows]],
            documents=[[r[1] or '' for r in rows]],
            metadatas=[[_safe_json(r[2]) for r in rows]],
        )

    def query(self, collection_name: str, filter: Dict[str, Any], limit: Optional[int] = None) -> Optional[GetResult]:
        """Return chunks of a collection matching a metadata filter."""
        fsql, fparams = self._filter_sql(filter or {})
        sql = f'SELECT ID, TEXT, VMETADATA FROM {self.table} WHERE COLLECTION_NAME = ?'
        if fsql:
            sql += f' AND {fsql}'
        if limit is not None:
            sql += f' FETCH FIRST {max(1, int(limit))} ROWS ONLY'
        with self._conn() as conn:
            return self._result(conn.exec_driver_sql(sql, (collection_name, *fparams)).fetchall())

    def get(self, collection_name: str, limit: Optional[int] = None) -> Optional[GetResult]:
        """Return all (or the first ``limit``) chunks of a collection."""
        return self.query(collection_name, {}, limit)

    def delete(
        self,
        collection_name: str,
        ids: Optional[List[str]] = None,
        filter: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Delete chunks of a collection by id list and/or metadata filter (AND-combined)."""
        where = ['COLLECTION_NAME = ?']
        params: List[Any] = [collection_name]
        if ids:
            where.append(f'ID IN ({",".join("?" * len(ids))})')
            params.extend(str(i) for i in ids)
        if filter:
            fsql, fparams = self._filter_sql(filter)
            if fsql:
                where.append(fsql)
                params.extend(fparams)
        with self._conn() as conn:
            conn.exec_driver_sql(f'DELETE FROM {self.table} WHERE ' + ' AND '.join(where), tuple(params))

    def reset(self) -> None:
        """Remove all chunks of all collections."""
        with self._conn() as conn:
            conn.exec_driver_sql(f'DELETE FROM {self.table}')

    def has_collection(self, collection_name: str) -> bool:
        """Return True if the collection has at least one chunk."""
        try:
            with self._conn() as conn:
                return (
                    conn.exec_driver_sql(
                        f'SELECT 1 FROM {self.table} WHERE COLLECTION_NAME = ? FETCH FIRST 1 ROWS ONLY',
                        (collection_name,),
                    ).fetchone()
                    is not None
                )
        except Exception:
            return False

    def delete_collection(self, collection_name: str) -> None:
        """Delete every chunk of a collection."""
        self.delete(collection_name)

    def close(self) -> None:
        """Dispose the connection pool."""
        self.engine.dispose()
