"""Provision isolated SQL-reader credentials and safe views; never print credentials."""

import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import psycopg
from psycopg import sql
from dotenv import dotenv_values
from sqlalchemy.engine import make_url
from app.core.config import get_database_url
from app.services.admin_tables import HIDDEN_COLUMNS


def setup():
    config = ROOT / ".env.admin-sql"
    base = get_database_url()
    existing = (
        dotenv_values(config).get("ADMIN_SQL_DATABASE_URL") if config.exists() else None
    )
    reader = (
        make_url(existing)
        if existing
        else base.set(
            username="docuflow_reader_" + secrets.token_hex(6),
            password=secrets.token_urlsafe(32),
        )
    )
    role = reader.username
    if not role.startswith("docuflow_reader_") or role == base.username:
        raise RuntimeError("Invalid dedicated reader account")
    with psycopg.connect(
        base.set(drivername="postgresql").render_as_string(hide_password=False)
    ) as conn:
        present = conn.execute(
            "SELECT 1 FROM pg_roles WHERE rolname=%s", (role,)
        ).fetchone()
        if present and not existing:
            raise RuntimeError("Reader account already exists")
        if not present:
            conn.execute(
                sql.SQL(
                    "CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 4"
                ).format(sql.Identifier(role), sql.Literal(reader.password))
            )
        # Never grant membership in the application/owner role.
        conn.execute(
            sql.SQL("ALTER ROLE {} SET default_transaction_read_only = on").format(
                sql.Identifier(role)
            )
        )
        conn.execute(
            sql.SQL("ALTER ROLE {} SET statement_timeout = '5s'").format(
                sql.Identifier(role)
            )
        )
        conn.execute(
            sql.SQL("ALTER ROLE {} SET search_path = admin_query, pg_catalog").format(
                sql.Identifier(role)
            )
        )
        conn.execute(
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(base.database), sql.Identifier(role)
            )
        )
        conn.execute("CREATE SCHEMA IF NOT EXISTS admin_query")
        conn.execute("REVOKE ALL ON SCHEMA admin_query FROM PUBLIC")
        conn.execute(
            sql.SQL("GRANT USAGE ON SCHEMA admin_query TO {}").format(
                sql.Identifier(role)
            )
        )
        tables = conn.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema='public' AND table_type='BASE TABLE' ORDER BY table_name"
        ).fetchall()
        for (table,) in tables:
            columns = [
                r[0]
                for r in conn.execute(
                    "SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name=%s ORDER BY ordinal_position",
                    (table,),
                ).fetchall()
                if r[0].lower() not in HIDDEN_COLUMNS
            ]
            if not columns:
                continue
            conn.execute(
                sql.SQL(
                    "CREATE OR REPLACE VIEW admin_query.{} WITH (security_barrier=true) AS SELECT {} FROM public.{}"
                ).format(
                    sql.Identifier(table),
                    sql.SQL(", ").join(map(sql.Identifier, columns)),
                    sql.Identifier(table),
                )
            )
            conn.execute(
                sql.SQL("REVOKE ALL ON admin_query.{} FROM PUBLIC").format(
                    sql.Identifier(table)
                )
            )
            conn.execute(
                sql.SQL("GRANT SELECT ON admin_query.{} TO {}").format(
                    sql.Identifier(table), sql.Identifier(role)
                )
            )
        # A PUBLIC grant on base tables could bypass the safe views. Stop rather
        # than changing unrelated application permissions.
        exposed = conn.execute(
            "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relkind IN ('r','p','v','m') AND has_table_privilege(%s,c.oid,'SELECT')",
            (role,),
        ).fetchall()
        if exposed:
            raise RuntimeError(
                "Reader has unexpected base-table access; review DB grants"
            )
    if not existing:
        with config.open("x", encoding="utf-8") as output:
            output.write(
                "ADMIN_SQL_DATABASE_URL="
                + reader.set(drivername="postgresql").render_as_string(
                    hide_password=False
                )
                + "\n"
            )
    print("Admin SQL reader configured; safe views:", len(tables))


if __name__ == "__main__":
    setup()
