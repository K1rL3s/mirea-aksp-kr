import os

from alembic import context
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

database_url = (
    context.config.attributes.get("database_url") or os.environ["DATABASE_URL"]
)
engine = create_engine(database_url, poolclass=NullPool)
with engine.connect() as connection:
    context.configure(connection=connection)
    with context.begin_transaction():
        context.run_migrations()
