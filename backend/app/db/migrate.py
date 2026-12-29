"""Adds columns that the models have but the database does not have yet.

`create_all` only creates missing tables, so new columns on existing tables would be missing.
This runs on every start and is idempotent: it only issues ALTER TABLE ... ADD COLUMN for absent columns.
New columns must be nullable or carry a server_default, so existing rows stay valid.
"""

import logging

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

log = logging.getLogger("elearning.migrate")


def add_missing_columns(engine: Engine, metadata) -> list:
    added = []
    insp = inspect(engine)
    with engine.begin() as conn:
        for table in metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            existing = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name in existing or col.primary_key:
                    continue
                ddl = f"ALTER TABLE {table.name} ADD COLUMN {col.name} {col.type.compile(dialect=engine.dialect)}"
                if col.server_default is not None and getattr(col.server_default, "arg", None) is not None:
                    arg = str(col.server_default.arg).replace("'", "''")
                    ddl += f" DEFAULT '{arg}'"
                conn.execute(text(ddl))
                added.append(f"{table.name}.{col.name}")
    if added:
        log.info("Added missing columns: %s", ", ".join(added))
    return added
