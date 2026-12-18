-- Scanner tables in bindergem-production only.
-- Use a pre-existing dedicated user-defined runtime role without broad data roles.
-- Connect with a private libpq service definition, not a URL in shell arguments.
-- PGSERVICE=bindergem-scan-production-admin psql -v ON_ERROR_STOP=1 -v bindergem_scan_role=<name> -f docs/sql/bindergem-scan-production.sql
-- <name> is the Postgres role: the pscale username without its `.eymnv69wyi8n` routing suffix.
-- Applied 2026-12-18 (role bindergem-scan-runtime). Tables created by a temporary admin role
-- must go to `postgres` when it is removed: pscale role delete ... --successor postgres.
\set ON_ERROR_STOP on
\if :{?bindergem_scan_role}
\else
  \echo 'Missing bindergem_scan_role variable; no changes applied.'
  \quit 2
\endif
BEGIN;
DO $$ BEGIN
  -- Every PlanetScale database is named `postgres` inside; its branch ID (from
  -- `pscale branch show bindergem-production main`) is in cluster_name.
  IF position('-eymnv69wyi8n/' in current_setting('cluster_name') || '/') = 0 THEN
    RAISE EXCEPTION 'Wrong database for BinderGem Scan production schema';
  END IF;
END $$;
SELECT set_config('bindergem_scan.production_role', :'bindergem_scan_role', true);
DO $$
DECLARE target_role record; relation record;
BEGIN
  SELECT oid, rolsuper, rolbypassrls INTO target_role FROM pg_roles
    WHERE rolname = current_setting('bindergem_scan.production_role');
  IF NOT FOUND THEN RAISE EXCEPTION 'Create the dedicated BinderGem Scan runtime role first'; END IF;
  IF target_role.rolsuper OR target_role.rolbypassrls
     OR pg_has_role(target_role.oid, 'pg_read_all_data', 'MEMBER')
     OR pg_has_role(target_role.oid, 'pg_write_all_data', 'MEMBER')
     OR has_schema_privilege(target_role.oid, 'public', 'CREATE') THEN
    RAISE EXCEPTION 'Runtime role has broad privileges; provision a restricted role';
  END IF;
  FOR relation IN SELECT c.oid FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
    WHERE n.nspname='public' AND c.relname IN ('user', 'session', 'account', 'verification')
  LOOP
    IF has_table_privilege(target_role.oid, relation.oid, 'SELECT,INSERT,UPDATE,DELETE') THEN
      RAISE EXCEPTION 'Runtime role can access auth tables; provision a restricted role';
    END IF;
  END LOOP;
END $$;
SET LOCAL search_path TO public;

CREATE TABLE IF NOT EXISTS portfolio_products (
    session_id text NOT NULL,
    sample_key text NOT NULL,
    opened_at timestamptz NOT NULL,
    PRIMARY KEY (session_id, sample_key)
);
CREATE INDEX IF NOT EXISTS portfolio_products_opened_idx
    ON portfolio_products (opened_at);

ALTER TABLE portfolio_products ADD COLUMN IF NOT EXISTS synced_at timestamptz NOT NULL DEFAULT now();
CREATE INDEX IF NOT EXISTS portfolio_products_synced_idx ON portfolio_products (synced_at);
CREATE TABLE IF NOT EXISTS price_guide_import_days (
        day TEXT PRIMARY KEY
    );
CREATE TABLE IF NOT EXISTS price_history_daily (
        id_product INTEGER NOT NULL,
        day TEXT NOT NULL,
        avg DOUBLE PRECISION, low DOUBLE PRECISION, trend DOUBLE PRECISION,
        avg1 DOUBLE PRECISION, avg7 DOUBLE PRECISION, avg30 DOUBLE PRECISION,
        avg_holo DOUBLE PRECISION, low_holo DOUBLE PRECISION, trend_holo DOUBLE PRECISION,
        avg1_holo DOUBLE PRECISION, avg7_holo DOUBLE PRECISION, avg30_holo DOUBLE PRECISION,
        PRIMARY KEY (id_product, day)
    );
CREATE INDEX IF NOT EXISTS price_history_day ON price_history_daily(day, id_product);
CREATE TABLE IF NOT EXISTS price_sales_daily (
        product_url TEXT NOT NULL,
        day TEXT NOT NULL,
        price DOUBLE PRECISION NOT NULL,
        PRIMARY KEY (product_url, day)
    );
GRANT USAGE ON SCHEMA public TO :"bindergem_scan_role";
GRANT SELECT, INSERT, DELETE ON public.portfolio_products TO :"bindergem_scan_role";
GRANT SELECT, INSERT, UPDATE ON
    public.price_guide_import_days,
    public.price_history_daily, public.price_sales_daily TO :"bindergem_scan_role";
COMMIT;
-- No grants to auth/user tables, no CREATE grant, and no password is stored here.
-- Do not give this role pg_read_all_data, pg_write_all_data, or migration privileges.
