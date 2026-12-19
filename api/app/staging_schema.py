"""Create the scan service's own tables in a throwaway staging portfolio database.

    python -m app.staging_schema --database-name bindergem-staging-20261219-1030

Run by staging-ctl with the migration role in DATABASE_URL_DIRECT, after the
fresh PlanetScale database exists. Idempotent. The definitions are the code's
own (portfolio_db, price_history); nothing is duplicated here.

PlanetScale names the database inside every cluster `postgres`, so the
PlanetScale database name is not in the URL. The caller passes it (--database-name
or STAGING_DATABASE_NAME); it must start with `bindergem-staging-`. The target is
also refused when its host is the catalogue's (PLANETSCALE_DATABASE_URL), or when it
holds catalogue tables.

Optional STAGING_PORTFOLIO_ROLE names a runtime role to grant table access to.
The staging scan role inherits pg_read_all_data/pg_write_all_data, so it is normally
not needed.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from urllib.parse import unquote, urlsplit

REQUIRED_PREFIX = "bindergem-staging-"
DENIED_NAMES = {"bindergem-production", "bindergem-catalogue", "bindergem-staging"}
CATALOGUE_MARKER_TABLES = ("cardmarket_expansion_products",)
TABLES = ("portfolio_products", "price_guide_import_days", "price_history_daily", "price_sales_daily")
_ROLE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.\-]{0,62}$")


class Refused(RuntimeError):
    pass


def _target(url: str) -> tuple[str, int | None, str]:
    parts = urlsplit(url.strip())
    if parts.scheme not in {"postgres", "postgresql"} or not parts.hostname:
        raise Refused("DATABASE_URL_DIRECT must be a postgres URL")
    return parts.hostname.lower(), parts.port, unquote(parts.path.lstrip("/"))


def _branch_id(url: str) -> str:
    """PlanetScale Postgres usernames are `<role>.<branch id>`; hosts are regional and shared."""
    user = unquote(urlsplit(url.strip()).username or "")
    return user.rsplit(".", 1)[1].lower() if "." in user else ""


def check_target(url: str, catalogue_url: str, database_name: str) -> None:
    """Raise Refused unless this is a staging database and not the catalogue."""
    name = (database_name or "").strip()
    if not name.startswith(REQUIRED_PREFIX) or name in DENIED_NAMES or len(name) == len(REQUIRED_PREFIX):
        raise Refused(f"database name must start with {REQUIRED_PREFIX!r} (got {name!r})")
    host, _, _path = _target(url)
    if not host.endswith(".psdb.cloud"):
        raise Refused("target is not a PlanetScale host")
    if catalogue_url.strip():
        try:
            cat_host, _, _cat_path = _target(catalogue_url)
        except Refused:
            raise Refused("PLANETSCALE_DATABASE_URL is not a postgres URL; cannot rule out the catalogue") from None
        # PlanetScale names every database `postgres`, and hosts are regional (shared by
        # many databases). The branch id in the username identifies the database.
        target_branch, cat_branch = _branch_id(url), _branch_id(catalogue_url)
        if not target_branch:
            raise Refused("cannot read the PlanetScale branch id from DATABASE_URL_DIRECT's username")
        if target_branch == cat_branch or (not cat_branch and host == cat_host):
            raise Refused("target is the catalogue database; refusing")


def statements() -> list[str]:
    from app.portfolio_db import _SCHEMA, SYNCED_AT_SCHEMA
    from app.price_history import SCHEMA

    ddl = [part.strip() for part in _SCHEMA.split(";") if part.strip()]
    return ddl + list(SYNCED_AT_SCHEMA) + [part.strip() for part in SCHEMA]


def apply(conn, grant_role: str = "") -> list[str]:
    """Create everything in one transaction, then confirm it exists."""
    found = conn.execute(
        "SELECT relname FROM pg_class WHERE relkind = 'r' AND relnamespace = current_schema()::regnamespace "
        "AND relname = ANY(%s)",
        (list(CATALOGUE_MARKER_TABLES),),
    ).fetchall()
    if found:
        raise Refused("target holds catalogue tables; refusing")
    for ddl in statements():
        conn.execute(ddl)
    if grant_role:
        if not _ROLE.fullmatch(grant_role):
            raise Refused("STAGING_PORTFOLIO_ROLE is not a plain role name")
        from psycopg import sql

        for table in TABLES:
            conn.execute(
                sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON {} TO {}").format(
                    sql.Identifier(table), sql.Identifier(grant_role)
                )
            )
    missing = [
        table
        for table in TABLES
        if conn.execute("SELECT to_regclass(%s) AS r", (table,)).fetchone()["r"] is None
    ]
    if missing:
        raise RuntimeError("tables missing after create: " + ", ".join(missing))
    conn.commit()
    return list(TABLES)


def connect_direct(url: str):
    import certifi
    import psycopg
    from psycopg.rows import dict_row

    return psycopg.connect(
        url.strip(),
        sslmode="verify-full",
        sslrootcert=certifi.where(),
        connect_timeout=20,
        autocommit=False,
        application_name="bindergem-scan-staging-schema",
        row_factory=dict_row,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--database-name", default=os.environ.get("STAGING_DATABASE_NAME", ""))
    args = parser.parse_args(argv)
    url = os.environ.get("DATABASE_URL_DIRECT", "").strip()
    if not url:
        print("staging_schema: DATABASE_URL_DIRECT (the migration role) is required", file=sys.stderr)
        return 2
    try:
        check_target(url, os.environ.get("PLANETSCALE_DATABASE_URL", ""), args.database_name)
    except Refused as exc:
        print(f"staging_schema: REFUSED: {exc}", file=sys.stderr)
        return 2
    conn = connect_direct(url)
    try:
        if not conn.pgconn.ssl_in_use:
            print("staging_schema: TLS is required", file=sys.stderr)
            return 2
        try:
            tables = apply(conn, os.environ.get("STAGING_PORTFOLIO_ROLE", "").strip())
        except Refused as exc:
            conn.rollback()
            print(f"staging_schema: REFUSED: {exc}", file=sys.stderr)
            return 2
    finally:
        conn.close()
    print("staging_schema: ready: " + ", ".join(tables))
    return 0


if __name__ == "__main__":
    sys.exit(main())
