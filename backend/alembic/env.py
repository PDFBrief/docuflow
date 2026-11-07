from alembic import context
from sqlalchemy import create_engine, pool
from app.database import Base
from app.core.config import get_database_url
import app.models


def metadata_for(connection):
    if connection.exec_driver_sql(
        "SELECT 1 FROM pg_extension WHERE extname='vector'"
    ).scalar():
        from app.models.vectors import vector_metadata
        import app.models.document_page_embeddings  # Register optional page vectors.
        import app.models.document_paragraphs

        return [Base.metadata, vector_metadata]
    return Base.metadata


def offline():
    context.configure(
        url=get_database_url().render_as_string(hide_password=False),
        target_metadata=Base.metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def online():
    engine = create_engine(
        get_database_url(), poolclass=pool.NullPool, hide_parameters=True
    )
    with engine.connect() as connection:
        target = metadata_for(connection)
        connection.rollback()
        context.configure(
            connection=connection,
            target_metadata=target,
            compare_type=True,
            compare_server_default=True,
        )
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    offline()
else:
    online()
