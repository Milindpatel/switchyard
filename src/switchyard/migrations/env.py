"""Alembic environment. The gateway runs migrations itself at start-up (see db.migrate), handing
Alembic an open connection, so there is no alembic.ini and no URL in this file."""

from alembic import context

from switchyard.db import Base

connection = context.config.attributes["connection"]
context.configure(connection=connection, target_metadata=Base.metadata, render_as_batch=True)
with context.begin_transaction():
    context.run_migrations()
