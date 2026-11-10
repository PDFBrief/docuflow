import json
import os
import time
from pathlib import Path

import psycopg
from psycopg import sql
from dotenv import dotenv_values
from fastapi import HTTPException

MAX_ROWS = 500
CELL_LIMIT = 2000
MAX_CHARS = 1_000_000


def reader_url():
    value = os.getenv("ADMIN_SQL_DATABASE_URL") or dotenv_values(
        Path(__file__).resolve().parents[2] / ".env.admin-sql"
    ).get("ADMIN_SQL_DATABASE_URL")
    if not value:
        raise HTTPException(
            503, "SQL 조회 계정 설정이 필요합니다. setup_admin_sql.py를 실행해 주세요."
        )
    return value


def run_query(query):
    query = query.strip().removesuffix(";").strip()
    if not query:
        raise HTTPException(400, "SQL을 입력해 주세요.")
    started = time.monotonic()
    try:
        with psycopg.connect(reader_url(), connect_timeout=5) as conn:
            # Separate login credentials, not SET ROLE on an owner connection.
            role = conn.execute(
                "SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls FROM pg_roles WHERE rolname=current_user"
            ).fetchone()
            if (
                not role
                or any(role)
                or conn.execute(
                    "SELECT count(*) FROM pg_auth_members WHERE member=(SELECT oid FROM pg_roles WHERE rolname=current_user)"
                ).fetchone()[0]
            ):
                raise HTTPException(503, "SQL 조회 계정 권한을 확인해 주세요.")
            if conn.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relkind IN ('r','p','v','m') AND has_table_privilege(current_user,c.oid,'SELECT'))"
            ).fetchone()[0]:
                raise HTTPException(
                    503,
                    "SQL 조회 계정에 원본 테이블 접근 권한이 있습니다. 권한 설정을 확인해 주세요.",
                )
            conn.rollback()
            conn.read_only = True
            conn.execute("SET LOCAL statement_timeout = '5s'")
            conn.execute("SET LOCAL lock_timeout = '1s'")
            conn.execute("SET LOCAL search_path = admin_query, pg_catalog")
            # Extended protocol rejects stacked commands. Wrapping accepts only
            # a query expression; read-only DB permissions remain authoritative.
            with conn.cursor() as cursor:
                cursor.execute(
                    sql.SQL("SELECT * FROM (\n{}\n) AS admin_result LIMIT 0").format(
                        sql.SQL(query)
                    ),
                    prepare=True,
                )
                columns = [column.name for column in cursor.description]
                if not columns or len(columns) > 64:
                    raise HTTPException(400, "한 번에 1~64개 컬럼을 조회해 주세요.")
                aliases = [sql.Identifier(f"c{i}") for i in range(len(columns))]
                values = sql.SQL(", ").join(
                    sql.SQL("left(CAST({} AS text), {})").format(
                        column, sql.Literal(CELL_LIMIT + 1)
                    )
                    for column in aliases
                )
                wrapped = sql.SQL(
                    "SELECT {} FROM (\n{}\n) AS admin_result ({}) LIMIT {}"
                ).format(
                    values,
                    sql.SQL(query),
                    sql.SQL(", ").join(aliases),
                    sql.Literal(MAX_ROWS + 1),
                )
                cursor.execute(wrapped, prepare=True)
                raw = cursor.fetchmany(MAX_ROWS + 1)
            conn.rollback()
        clipped = False
        chars = 0
        rows = []
        for row in raw[:MAX_ROWS]:
            cells = []
            for value in row:
                if value is None:
                    cells.append(None)
                    continue
                value = (
                    json.dumps(value, ensure_ascii=False, default=str)
                    if isinstance(value, (dict, list))
                    else str(value)
                )
                if len(value) > CELL_LIMIT:
                    clipped = True
                    value = value[:CELL_LIMIT] + "…"
                chars += len(value)
                cells.append(value)
            if chars > MAX_CHARS:
                clipped = True
                break
            rows.append(cells)
        return {
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
            "limited": len(raw) > MAX_ROWS or len(rows) < min(len(raw), MAX_ROWS),
            "clipped": clipped,
            "elapsed_ms": round((time.monotonic() - started) * 1000),
            "max_rows": MAX_ROWS,
        }
    except psycopg.errors.QueryCanceled:
        raise HTTPException(
            408, "조회 시간이 5초를 초과했습니다. 조건이나 조회 범위를 줄여 주세요."
        ) from None
    except (
        psycopg.errors.InsufficientPrivilege,
        psycopg.errors.ReadOnlySqlTransaction,
    ):
        raise HTTPException(
            400,
            "조회 전용 SQL만 실행할 수 있습니다. 인증 정보와 원본 테이블에는 접근할 수 없습니다.",
        ) from None
    except psycopg.OperationalError:
        raise HTTPException(503, "SQL 조회 DB에 연결할 수 없습니다.") from None
    except psycopg.Error as error:
        message = error.diag.message_primary or "SQL을 확인해 주세요."
        raise HTTPException(400, "SQL 오류: " + message[:300]) from None
