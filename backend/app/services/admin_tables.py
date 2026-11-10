"""Read-only public-schema table previews with bounded cell sizes."""

from fastapi import HTTPException
from sqlalchemy import inspect, text

HIDDEN_COLUMNS = {
    "password",
    "password_hash",
    "token",
    "token_hash",
    "access_token",
    "refresh_token",
    "api_key",
    "secret",
}
CELL_LIMIT = 1000
SORTABLE_TYPES = {
    "int2",
    "int4",
    "int8",
    "float4",
    "float8",
    "numeric",
    "money",
    "text",
    "varchar",
    "bpchar",
    "name",
    "uuid",
    "bool",
    "date",
    "timestamp",
    "timestamptz",
    "time",
    "timetz",
    "interval",
    "inet",
    "cidr",
    "macaddr",
    "macaddr8",
    "oid",
    "pg_lsn",
}


def is_sortable(column):
    return (
        column["name"].lower() not in HIDDEN_COLUMNS
        and column["data_type"] in SORTABLE_TYPES
    )


def list_tables(db):
    return db.execute(text("""
        SELECT table_name AS name
        FROM information_schema.tables
        WHERE table_schema = 'public' AND table_type = 'BASE TABLE'
        ORDER BY table_name
    """)).mappings().all()


def read_table(db, table_name, page, page_size, q="", sort_by="", sort_dir="asc"):
    # Only names discovered from the public schema may be queried. Identifiers
    # are always dialect-quoted; pagination values remain bound parameters.
    if table_name not in {row["name"] for row in list_tables(db)}:
        raise HTTPException(404, "테이블을 찾을 수 없습니다.")
    columns = (
        db.execute(
            text("""
        SELECT column_name AS name, udt_name AS data_type,
               is_nullable = 'YES' AS nullable
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = :table_name
        ORDER BY ordinal_position
    """),
            {"table_name": table_name},
        )
        .mappings()
        .all()
    )
    quote = db.get_bind().dialect.identifier_preparer.quote_identifier
    table = f'{quote("public")}.{quote(table_name)}'
    selected = []
    searchable = []
    for column in columns:
        name = column["name"]
        if name.lower() in HIDDEN_COLUMNS:
            selected.append(f"'[숨김]' AS {quote(name)}")
        else:
            selected.append(
                f"left(CAST({quote(name)} AS text), {CELL_LIMIT}) AS {quote(name)}"
            )
            searchable.append(
                f"strpos(lower(CAST({quote(name)} AS text)), lower(:q)) > 0"
            )
    primary_key = inspect(db.connection()).get_pk_constraint(
        table_name, schema="public"
    )["constrained_columns"]
    # PostgreSQL physical row location provides ordering for tables without a PK.
    if sort_dir not in ("asc", "desc"):
        raise HTTPException(400, "올바르지 않은 정렬 방향입니다.")
    if sort_by and not any(
        column["name"] == sort_by and is_sortable(column) for column in columns
    ):
        raise HTTPException(400, "정렬할 수 없는 컬럼입니다.")
    # Qualify the original column: preview aliases are text, which would sort
    # numbers lexically. A primary-key tie-breaker keeps pagination stable.
    order_parts = (
        [f"source.{quote(sort_by)} {sort_dir.upper()} NULLS LAST"] if sort_by else []
    )
    order_parts.extend(
        f"source.{quote(name)} ASC" for name in primary_key if name != sort_by
    )
    if not primary_key:
        order_parts.append("source.ctid ASC")
    order = ", ".join(order_parts)
    q = q.strip()
    where = (
        (" WHERE (" + " OR ".join(searchable) + ")" if searchable else " WHERE false")
        if q
        else ""
    )
    params = {"q": q} if q else {}
    total = db.scalar(text(f"SELECT count(*) FROM {table}{where}"), params)
    rows = (
        db.execute(
            text(
                f"SELECT {', '.join(selected)} FROM {table} AS source{where} ORDER BY {order} LIMIT :limit OFFSET :offset"
            ),
            {**params, "limit": page_size, "offset": (page - 1) * page_size},
        )
        .mappings()
        .all()
    )
    return {
        "name": table_name,
        "columns": [
            {
                **column,
                "hidden": column["name"].lower() in HIDDEN_COLUMNS,
                "sortable": is_sortable(column),
            }
            for column in columns
        ],
        "items": rows,
        "total": total,
        "page": page,
        "page_size": page_size,
        "cell_limit": CELL_LIMIT,
    }
