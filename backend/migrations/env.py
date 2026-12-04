from alembic import context
from sqlalchemy import create_engine

from das.config import get_settings
from das.models import Base

target_metadata = Base.metadata


def include_object(obj, name, type_, reflected, compare_to):
    # DBOS keeps its own tables in the "dbos" schema; never touch them
    return not (type_ == "table" and getattr(obj, "schema", None) == "dbos")


def run():
    engine = create_engine(get_settings().database_url)
    with engine.connect() as conn:
        context.configure(connection=conn, target_metadata=target_metadata, include_object=include_object, compare_type=True)
        with context.begin_transaction():
            context.run_migrations()


run()
