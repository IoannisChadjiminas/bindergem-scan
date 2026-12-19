"""Guards and DDL of `python -m app.staging_schema`. The Postgres test needs a disposable loopback *_test DB."""

import os
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from app import staging_schema as ss

CAT = "postgresql://ro.abc:pw@catalogue-host.horizon.psdb.cloud:5432/postgres"
TARGET = "postgresql://migrator.def:pw@other-host.horizon.psdb.cloud:5432/postgres"
NAME = "bindergem-staging-20261219-1030"


def test_accepts_staging_database():
    ss.check_target(TARGET, CAT, NAME)


@pytest.mark.parametrize("name", ["", "bindergem-staging", "bindergem-staging-", "bindergem-production",
                                  "bindergem-catalogue", "other-20261219-1030"])
def test_refuses_other_names(name):
    with pytest.raises(ss.Refused):
        ss.check_target(TARGET, CAT, name)


def test_refuses_catalogue_branch_even_with_another_role():
    with pytest.raises(ss.Refused, match="catalogue"):
        ss.check_target(CAT.replace("ro.abc", "migrator.abc"), CAT, NAME)


def test_shared_regional_host_is_allowed_for_another_branch():
    # PlanetScale Postgres hosts are regional: a different branch on the same host is fine.
    ss.check_target(CAT.replace("ro.abc", "migrator.def"), CAT, NAME)


def test_refuses_target_without_branch_id():
    with pytest.raises(ss.Refused, match="branch id"):
        ss.check_target("postgresql://migrator:pw@x.psdb.cloud:5432/postgres", CAT, NAME)


def test_refuses_non_planetscale_and_bad_urls():
    with pytest.raises(ss.Refused):
        ss.check_target("postgresql://u:p@example.com/postgres", CAT, NAME)
    with pytest.raises(ss.Refused):
        ss.check_target("mysql://u:p@x.psdb.cloud/postgres", CAT, NAME)


def test_main_requires_url_and_refuses_without_name(monkeypatch, capsys):
    monkeypatch.delenv("DATABASE_URL_DIRECT", raising=False)
    assert ss.main(["--database-name", NAME]) == 2
    monkeypatch.setenv("DATABASE_URL_DIRECT", TARGET)
    monkeypatch.setenv("PLANETSCALE_DATABASE_URL", CAT)
    monkeypatch.delenv("STAGING_DATABASE_NAME", raising=False)
    assert ss.main([]) == 2
    assert "REFUSED" in capsys.readouterr().err
    assert "pw" not in capsys.readouterr().err


def test_statements_cover_every_table():
    text = "\n".join(ss.statements())
    for table in ss.TABLES:
        assert table in text
    assert "synced_at" in text


def test_postgres_apply_is_idempotent():
    url = os.environ.get("SCAN_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set SCAN_TEST_DATABASE_URL to a disposable loopback *_test DB")
    parts = urlsplit(url)
    if parts.hostname not in {"127.0.0.1", "localhost", "::1"} or not parts.path.endswith("_test"):
        raise RuntimeError("Refusing a non-local or non-test database")
    import psycopg
    from psycopg import sql
    from psycopg.rows import dict_row

    schema = "bindergem_scan_test_" + uuid4().hex
    admin = psycopg.connect(url, autocommit=True, row_factory=dict_row)
    admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    try:
        conn = psycopg.connect(url, options=f"-c search_path={schema}", row_factory=dict_row)
        assert ss.apply(conn) == list(ss.TABLES)
        assert ss.apply(conn) == list(ss.TABLES)
        col = conn.execute(
            "SELECT 1 AS ok FROM information_schema.columns WHERE table_schema = %s "
            "AND table_name = 'portfolio_products' AND column_name = 'synced_at'", (schema,)
        ).fetchone()
        assert col
        conn.execute("CREATE TABLE cardmarket_expansion_products (x int)")
        conn.commit()
        with pytest.raises(ss.Refused):
            ss.apply(conn)
        conn.close()
    finally:
        admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def test_runtime_fails_clearly_when_schema_missing_and_role_cannot_create():
    from app.portfolio_db import PortfolioSchemaMissing, ensure_portfolio_schema

    class Conn:
        rolled_back = False

        def execute(self, sql, *args):
            if "unnest" in sql:
                return self
            raise RuntimeError("permission denied for schema public")

        def fetchone(self):
            return {"ready": False}

        def rollback(self):
            self.rolled_back = True

    conn = Conn()
    with pytest.raises(PortfolioSchemaMissing, match="app.staging_schema"):
        ensure_portfolio_schema(conn)
    assert conn.rolled_back
