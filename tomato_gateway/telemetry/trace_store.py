from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from ..core.models_db import TraceRecord
from .trace_schema import TraceEvent


def store_trace_event(db: Session, value: dict) -> bool:
    """Validate and idempotently persist one event; return False for duplicates."""
    event = TraceEvent.model_validate(value)
    data = event.model_dump()
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        insert = postgres_insert
    elif dialect == "sqlite":
        insert = sqlite_insert
    else:
        raise RuntimeError(f"Trace upserts are unsupported for database dialect {dialect}.")

    statement = insert(TraceRecord).values(**data)
    statement = statement.on_conflict_do_nothing(index_elements=[TraceRecord.event_id])
    result = db.execute(statement)
    db.commit()
    return result.rowcount == 1
