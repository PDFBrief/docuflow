"""Create the project database and apply migrations. Never drop/reset data."""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import psycopg
from psycopg import sql
from alembic import command
from alembic.config import Config
from app.core.config import get_database_url


def initialize(with_vectors=False):
    url = get_database_url()
    if not url.database or url.database in ("postgres", "template0", "template1"):
        raise RuntimeError(
            "Use a dedicated project database, not postgres/template databases."
        )
    params = dict(
        host=url.host or "localhost",
        port=url.port or 5432,
        user=url.username,
        password=url.password,
        connect_timeout=5,
    )
    with psycopg.connect(**params, dbname="postgres", autocommit=True) as connection:
        connection.execute(
            "SELECT pg_advisory_lock(hashtext(%s))", ("docuflow:database:create",)
        )
        if not connection.execute(
            "SELECT 1 FROM pg_database WHERE datname=%s", (url.database,)
        ).fetchone():
            connection.execute(
                sql.SQL("CREATE DATABASE {} ENCODING 'UTF8' TEMPLATE template0").format(
                    sql.Identifier(url.database)
                )
            )
            print("Created database:", url.database)
    with psycopg.connect(**params, dbname=url.database) as connection:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname='public'"
            )
        }
        if tables and "alembic_version" not in tables:
            raise RuntimeError(
                "Existing unversioned tables found. Stopped without overwriting."
            )
        vector_available = bool(
            connection.execute(
                "SELECT 1 FROM pg_available_extensions WHERE name='vector'"
            ).fetchone()
        )
    if with_vectors and not vector_available:
        raise RuntimeError(
            "Server-side pgvector is not installed. Install the matching PostgreSQL extension first."
        )
    cfg = Config(str(ROOT / "alembic.ini"))
    command.upgrade(
        cfg, "head" if with_vectors or vector_available else "0003_agent_chat"
    )
    with psycopg.connect(**params, dbname=url.database) as connection:
        count = connection.execute(
            "SELECT count(*) FROM pg_tables WHERE schemaname='public' AND tablename <> 'alembic_version'"
        ).fetchone()[0]
        revision = connection.execute(
            "SELECT version_num FROM alembic_version"
        ).fetchone()[0]
        enabled = bool(
            connection.execute(
                "SELECT 1 FROM pg_extension WHERE extname='vector'"
            ).fetchone()
        )
    print("Database:", url.database, "| Tables:", count, "| Revision:", revision)
    print(
        "pgvector:", "enabled" if enabled else "pending server extension installation"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--with-vectors", action="store_true")
    args = parser.parse_args()
    try:
        initialize(args.with_vectors)
    except (psycopg.Error, RuntimeError) as error:
        print("Database initialization failed:", type(error).__name__)
        if isinstance(error, RuntimeError):
            print(str(error))
        sys.exit(1)
