"""Offline tests for the Db2 SQL compilation layer (no database required)."""

import os

os.environ.setdefault('ENABLE_DB_MIGRATIONS', 'false')

import pytest
from sqlalchemy import JSON, Column, Index, Integer, MetaData, String, Table, Text, select
from sqlalchemy.dialects import registry
from sqlalchemy.orm import declarative_base
from sqlalchemy.schema import CreateTable

from open_webui.internal import db2_dialect
from open_webui.internal.db2_dialect import DB2Dialect_owui

Base = declarative_base(metadata=MetaData())


class Item(Base):
    __tablename__ = 'item'
    id = Column(String(50), primary_key=True)
    name = Column(String, index=True)
    body = Column(Text)
    meta = Column(JSON)
    count = Column(Integer)


@pytest.fixture(scope='module')
def dialect() -> DB2Dialect_owui:
    db2_dialect.register()
    return DB2Dialect_owui()


def sql(stmt, dialect) -> str:
    return str(stmt.compile(dialect=dialect, compile_kwargs={'literal_binds': True}))


def test_dialect_is_registered_as_db2(dialect):
    assert dialect.name == 'db2'
    assert registry.load('db2.ibm_db_owui') is DB2Dialect_owui


def test_ddl_maps_unbounded_types(dialect):
    ddl = str(CreateTable(Item.__table__).compile(dialect=dialect))
    assert 'CLOB(32M)' in ddl  # JSON / Text
    assert 'name VARCHAR(2048)' in ddl  # String without length gets a default
    assert 'id VARCHAR(50)' in ddl  # primary key keeps its length


def test_indexed_text_becomes_varchar(dialect):
    t = Table('k', MetaData(), Column('id', String(10), primary_key=True), Column('tag', Text, index=True))
    assert 'tag VARCHAR(512)' in str(CreateTable(t).compile(dialect=dialect))


def test_json_string_getitem(dialect):
    out = sql(select(Item.id).where(Item.meta['type'].as_string() == 'note'), dialect)
    assert "JSON_VALUE(item.meta, '$.type' RETURNING VARCHAR(32000))" in out


def test_json_nested_path(dialect):
    out = sql(select(Item.meta['a']['b'].as_string()), dialect)
    assert "'$.a.b'" in out


def test_json_large_values_use_clob(dialect):
    out = sql(select(Item.meta['content'].as_string()), dialect)
    assert 'RETURNING CLOB(1M)' in out


def test_json_boolean_is_true_is_null_safe(dialect):
    out = sql(select(Item.id).where(Item.meta['internal'].as_boolean().is_(True)), dialect)
    assert "WHEN 'true' THEN 1" in out
    assert 'COALESCE' in out and 'IS 1' not in out


def test_json_boolean_is_not_true(dialect):
    out = sql(select(Item.id).where(Item.meta['internal'].as_boolean().is_not(True)), dialect)
    assert '<> 1' in out


def test_json_integer_cast(dialect):
    out = sql(select(Item.meta['n'].as_integer()), dialect)
    assert 'CAST(JSON_VALUE' in out and 'AS BIGINT' in out


def test_unsafe_json_key_is_rejected(dialect):
    from sqlalchemy.exc import CompileError

    with pytest.raises(CompileError):
        sql(select(Item.meta["a'b"].as_string()), dialect)


def test_partial_indexes_are_dropped():

    md = MetaData()

    t = Table('t', md, Column('id', String(10), primary_key=True), Column('x', String(10)))
    Index('ix_partial', t.c.x, postgresql_where=t.c.x.isnot(None))
    Index('ix_plain', t.c.id)
    db2_dialect.drop_partial_indexes(md)
    assert {i.name for i in t.indexes} == {'ix_plain'}

def test_for_update_renders_lock_clause(dialect):
    base = select(Item.id).where(Item.id == 'a')
    assert sql(base.with_for_update(), dialect).endswith('WITH RS USE AND KEEP UPDATE LOCKS')
    assert sql(base.with_for_update(read=True), dialect).endswith('WITH RS USE AND KEEP SHARE LOCKS')
    assert 'FOR UPDATE' not in sql(base, dialect)
