"""Schema bootstrap for IBM Db2.

The ~80 Alembic revisions contain PostgreSQL/SQLite-specific SQL, so on Db2 a fresh
database is created straight from the SQLAlchemy models and stamped at Alembic ``head``.
Later upstream revisions then apply normally via ``alembic upgrade head``.
"""

from __future__ import annotations

import importlib
import logging
import pkgutil

from sqlalchemy import inspect
from sqlalchemy.engine import Engine

log = logging.getLogger(__name__)


def import_all_models() -> None:
    """Import every ``open_webui.models`` module so all tables are on ``Base.metadata``."""
    import open_webui.models as models_pkg

    for module in pkgutil.iter_modules(models_pkg.__path__):
        importlib.import_module(f'open_webui.models.{module.name}')


def bootstrap_db2_schema(engine: Engine, alembic_cfg) -> bool:
    """Create all tables and stamp Alembic head on an empty Db2 database.

    Returns True if the schema was created, False if ``alembic_version`` already exists.
    """
    from alembic import command

    from open_webui.internal.db import Base

    with engine.connect() as connection:
        if inspect(connection).has_table('alembic_version', schema=Base.metadata.schema):
            return False

    from open_webui.internal.db2_dialect import drop_partial_indexes

    import_all_models()
    drop_partial_indexes(Base.metadata)
    log.info('Db2: creating schema from models and stamping Alembic head')
    Base.metadata.create_all(engine)
    command.stamp(alembic_cfg, 'head')
    return True
