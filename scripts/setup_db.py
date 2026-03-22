#!/usr/bin/env python3
"""
scripts/setup_db.py
===================
One-command database setup for local PostgreSQL (pgAdmin install).

What it does in order:
  1.  Connects as postgres superuser
  2.  Creates traffic_user (if missing)
  3.  Creates traffic_db (if missing)
  4.  Grants all privileges
  5.  Enables pgcrypto (UUID support)
  6.  Tries to enable TimescaleDB (non-fatal if not installed)
  7.  Creates all 8 tables + indexes
  8.  Converts to hypertables if TimescaleDB is present
  9.  Seeds two demo junctions (skip with --no-seed)
  10. Grants permissions to app user
  11. Verifies all 8 tables exist
  12. Prints run commands

Usage:
  python scripts/setup_db.py
  python scripts/setup_db.py --pg-password yourpass
  python scripts/setup_db.py --no-seed
  python scripts/setup_db.py --reset
  python scripts/setup_db.py --verify-only
"""

import sys, os, argparse, re, getpass

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(ROOT, ".env"))
except ImportError:
    pass

try:
    import psycopg2
    from psycopg2 import sql as pgsql
    from psycopg2.extensions import ISOLATION_LEVEL_AUTOCOMMIT
except ImportError:
    print("\n  psycopg2-binary is not installed.")
    print("  Fix:  pip install psycopg2-binary\n")
    sys.exit(1)

# ── Defaults from .env ────────────────────────────────────
_sync_url = os.getenv("DATABASE_SYNC_URL",
    "postgresql://traffic_user:traffic_pass@localhost:5432/traffic_db")
_m = re.match(r"postgresql://([^:]+):([^@]+)@([^:/]+):?(\d*)/(.+)", _sync_url)
if _m:
    _APP_USER = _m.group(1); _APP_PASS = _m.group(2)
    _DB_HOST  = _m.group(3); _DB_PORT  = int(_m.group(4) or 5432); _DB_NAME = _m.group(5)
else:
    _APP_USER, _APP_PASS = "traffic_user", "traffic_pass"
    _DB_HOST, _DB_PORT, _DB_NAME = "localhost", 5432, "traffic_db"

REQUIRED_TABLES = [
    "junctions","road_config","cameras","vehicle_counts",
    "signal_decisions","speed_decisions","incidents","emergency_events",
]

# ══════════════════════════════════════════════════════════
# SQL — all inlined, no file paths needed
# ══════════════════════════════════════════════════════════

SQL_PGCRYPTO    = 'CREATE EXTENSION IF NOT EXISTS "pgcrypto"'
SQL_TIMESCALEDB = "CREATE EXTENSION IF NOT EXISTS timescaledb CASCADE"

SQL_ENUMS = [
    "CREATE TYPE scenario_type          AS ENUM ('junction','unilane')",
    "CREATE TYPE site_status            AS ENUM ('active','inactive','maintenance')",
    "CREATE TYPE signal_phase           AS ENUM ('green','yellow','red')",
    ("CREATE TYPE trigger_reason AS ENUM ("
     "'scheduled','vehicle_count','bottleneck','encroachment',"
     "'emergency','accident','manual_override','weather','flow_speed')"),
    ("CREATE TYPE incident_type AS ENUM ("
     "'accident','encroachment','wrong_way',"
     "'abandoned_vehicle','road_debris','fire','other')"),
    "CREATE TYPE severity_level         AS ENUM ('low','medium','high','critical')",
    "CREATE TYPE lane_direction         AS ENUM ('north','south','east','west','inbound','outbound')",
    "CREATE TYPE emergency_vehicle_type AS ENUM ('ambulance','fire_truck','police','other')",
    "CREATE TYPE surface_type           AS ENUM ('asphalt','concrete','gravel','unpaved')",
]

SQL_TABLES = [
    """CREATE TABLE IF NOT EXISTS junctions (
        id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        name          TEXT NOT NULL,
        scenario_type TEXT NOT NULL CHECK (scenario_type IN ('junction','unilane')),
        status        TEXT NOT NULL DEFAULT 'active'
                          CHECK (status IN ('active','inactive','maintenance')),
        lat           DOUBLE PRECISION,
        lng           DOUBLE PRECISION,
        city          TEXT,
        description   TEXT,
        created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""",

    """CREATE TABLE IF NOT EXISTS road_config (
        id                     UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        junction_id            UUID NOT NULL REFERENCES junctions(id) ON DELETE CASCADE,
        road_width_m           NUMERIC(5,2) NOT NULL,
        lanes                  SMALLINT NOT NULL DEFAULT 2,
        surface_type           TEXT NOT NULL DEFAULT 'asphalt',
        official_speed_cap_kmh SMALLINT NOT NULL DEFAULT 60,
        pcu_weight_2w          NUMERIC(3,2) NOT NULL DEFAULT 0.50,
        pcu_weight_3w          NUMERIC(3,2) NOT NULL DEFAULT 0.75,
        pcu_weight_4w          NUMERIC(3,2) NOT NULL DEFAULT 1.00,
        pcu_weight_hv          NUMERIC(3,2) NOT NULL DEFAULT 2.50,
        extra                  JSONB,
        effective_from         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE (junction_id, effective_from)
    )""",

    """CREATE TABLE IF NOT EXISTS cameras (
        id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        junction_id    UUID NOT NULL REFERENCES junctions(id) ON DELETE CASCADE,
        rtsp_url       TEXT NOT NULL,
        lane_direction TEXT NOT NULL,
        position_label TEXT,
        resolution     TEXT DEFAULT '1920x1080',
        fps            SMALLINT DEFAULT 25,
        active         BOOLEAN NOT NULL DEFAULT TRUE,
        installed_at   TIMESTAMPTZ,
        notes          TEXT,
        created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""",

    """CREATE TABLE IF NOT EXISTS vehicle_counts (
        id               BIGSERIAL,
        junction_id      UUID NOT NULL REFERENCES junctions(id) ON DELETE CASCADE,
        camera_id        UUID NOT NULL REFERENCES cameras(id) ON DELETE CASCADE,
        bucket           TIMESTAMPTZ NOT NULL,
        count_2w         SMALLINT NOT NULL DEFAULT 0,
        count_3w         SMALLINT NOT NULL DEFAULT 0,
        count_4w         SMALLINT NOT NULL DEFAULT 0,
        count_hv         SMALLINT NOT NULL DEFAULT 0,
        flow_speed_kmh   NUMERIC(5,2),
        pcu_total        NUMERIC(7,2),
        congestion_score NUMERIC(4,3),
        PRIMARY KEY (id, bucket)
    )""",

    """CREATE TABLE IF NOT EXISTS signal_decisions (
        id                 BIGSERIAL,
        junction_id        UUID NOT NULL REFERENCES junctions(id) ON DELETE CASCADE,
        decided_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        phase              TEXT NOT NULL CHECK (phase IN ('green','yellow','red')),
        green_duration_s   SMALLINT,
        trigger_reason     TEXT NOT NULL,
        emergency_override BOOLEAN NOT NULL DEFAULT FALSE,
        manual_operator_id TEXT,
        factor_snapshot    JSONB NOT NULL DEFAULT '{}',
        PRIMARY KEY (id, decided_at)
    )""",

    """CREATE TABLE IF NOT EXISTS speed_decisions (
        id              BIGSERIAL,
        junction_id     UUID NOT NULL REFERENCES junctions(id) ON DELETE CASCADE,
        decided_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        recommended_kmh SMALLINT NOT NULL,
        applied_kmh     SMALLINT NOT NULL,
        trigger_reason  TEXT NOT NULL,
        factor_snapshot JSONB NOT NULL DEFAULT '{}',
        PRIMARY KEY (id, decided_at)
    )""",

    """CREATE TABLE IF NOT EXISTS incidents (
        id            BIGSERIAL,
        junction_id   UUID NOT NULL REFERENCES junctions(id) ON DELETE CASCADE,
        camera_id     UUID REFERENCES cameras(id) ON DELETE SET NULL,
        detected_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        incident_type TEXT NOT NULL,
        severity      TEXT NOT NULL DEFAULT 'medium',
        resolved      BOOLEAN NOT NULL DEFAULT FALSE,
        resolved_at   TIMESTAMPTZ,
        resolved_by   TEXT,
        description   TEXT,
        frame_ref     TEXT,
        meta          JSONB,
        PRIMARY KEY (id, detected_at)
    )""",

    """CREATE TABLE IF NOT EXISTS emergency_events (
        id                 BIGSERIAL,
        junction_id        UUID NOT NULL REFERENCES junctions(id) ON DELETE CASCADE,
        camera_id          UUID REFERENCES cameras(id) ON DELETE SET NULL,
        detected_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        vehicle_type       TEXT NOT NULL,
        direction          TEXT NOT NULL,
        preempt_duration_s SMALLINT NOT NULL DEFAULT 60,
        cleared_at         TIMESTAMPTZ,
        notes              TEXT,
        PRIMARY KEY (id, detected_at)
    )""",
]

SQL_INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_cameras_junction    ON cameras (junction_id) WHERE active = TRUE",
    "CREATE INDEX IF NOT EXISTS idx_vc_cam    ON vehicle_counts (camera_id, bucket DESC)",
    "CREATE INDEX IF NOT EXISTS idx_vc_junc   ON vehicle_counts (junction_id, bucket DESC)",
    "CREATE INDEX IF NOT EXISTS idx_sig_junc  ON signal_decisions (junction_id, decided_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_spd_junc  ON speed_decisions (junction_id, decided_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_inc_junc  ON incidents (junction_id, detected_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_inc_open  ON incidents (junction_id, detected_at DESC) WHERE resolved = FALSE",
    "CREATE INDEX IF NOT EXISTS idx_emg_open  ON emergency_events (junction_id, detected_at DESC) WHERE cleared_at IS NULL",
    "CREATE INDEX IF NOT EXISTS idx_rc_junc   ON road_config (junction_id, effective_from DESC)",
]

SQL_HYPERTABLES = [
    "SELECT create_hypertable('vehicle_counts',   'bucket',      chunk_time_interval => INTERVAL '1 day',  if_not_exists => TRUE)",
    "SELECT create_hypertable('signal_decisions', 'decided_at',  chunk_time_interval => INTERVAL '1 day',  if_not_exists => TRUE)",
    "SELECT create_hypertable('speed_decisions',  'decided_at',  chunk_time_interval => INTERVAL '1 day',  if_not_exists => TRUE)",
    "SELECT create_hypertable('incidents',        'detected_at', chunk_time_interval => INTERVAL '7 days', if_not_exists => TRUE)",
    "SELECT create_hypertable('emergency_events', 'detected_at', chunk_time_interval => INTERVAL '7 days', if_not_exists => TRUE)",
]

SQL_COMPRESS = """ALTER TABLE vehicle_counts SET (
    timescaledb.compress,
    timescaledb.compress_segmentby = 'junction_id, camera_id',
    timescaledb.compress_orderby   = 'bucket DESC'
)"""

SQL_COMPRESS_POLICY = """SELECT add_compression_policy(
    'vehicle_counts', INTERVAL '7 days', if_not_exists => TRUE
)"""

SQL_CONT_AGG = """CREATE MATERIALIZED VIEW IF NOT EXISTS vehicle_counts_1min
WITH (timescaledb.continuous) AS
SELECT
    junction_id,
    time_bucket('1 minute', bucket) AS minute,
    SUM(count_2w)        AS total_2w,
    SUM(count_3w)        AS total_3w,
    SUM(count_4w)        AS total_4w,
    SUM(count_hv)        AS total_hv,
    SUM(pcu_total)       AS total_pcu,
    AVG(flow_speed_kmh)  AS avg_speed_kmh,
    MAX(congestion_score) AS max_congestion
FROM vehicle_counts
GROUP BY junction_id, time_bucket('1 minute', bucket)
WITH NO DATA"""

SQL_AGG_POLICY = """SELECT add_continuous_aggregate_policy('vehicle_counts_1min',
    start_offset => INTERVAL '10 minutes',
    end_offset   => INTERVAL '30 seconds',
    schedule_interval => INTERVAL '30 seconds',
    if_not_exists => TRUE
)"""

SQL_SEED = [
    """INSERT INTO junctions (id,name,scenario_type,status,lat,lng,city,description)
       VALUES ('a0000000-0000-0000-0000-000000000001',
               'MG Road x Brigade Road','junction','active',
               12.9751,77.6099,'Bengaluru',
               'High-density urban intersection, 4-way signal')
       ON CONFLICT (id) DO NOTHING""",

    """INSERT INTO road_config
       (junction_id,road_width_m,lanes,surface_type,official_speed_cap_kmh,
        pcu_weight_2w,pcu_weight_3w,pcu_weight_4w,pcu_weight_hv)
       VALUES ('a0000000-0000-0000-0000-000000000001',
               14.0,4,'asphalt',50, 0.50,0.75,1.00,2.50)
       ON CONFLICT (junction_id,effective_from) DO NOTHING""",

    """INSERT INTO cameras (junction_id,rtsp_url,lane_direction,position_label,active)
       VALUES
         ('a0000000-0000-0000-0000-000000000001','rtsp://cam-host/junctionA/north','north','North pole cam',TRUE),
         ('a0000000-0000-0000-0000-000000000001','rtsp://cam-host/junctionA/south','south','South pole cam',TRUE),
         ('a0000000-0000-0000-0000-000000000001','rtsp://cam-host/junctionA/east', 'east', 'East pole cam', TRUE),
         ('a0000000-0000-0000-0000-000000000001','rtsp://cam-host/junctionA/west', 'west', 'West pole cam', TRUE)
       ON CONFLICT DO NOTHING""",

    """INSERT INTO junctions (id,name,scenario_type,status,lat,lng,city,description)
       VALUES ('b0000000-0000-0000-0000-000000000002',
               'Outer Ring Road Segment 7','unilane','active',
               12.9352,77.6245,'Bengaluru',
               'Single-direction expressway, variable speed limit board')
       ON CONFLICT (id) DO NOTHING""",

    """INSERT INTO road_config
       (junction_id,road_width_m,lanes,surface_type,official_speed_cap_kmh,pcu_weight_hv)
       VALUES ('b0000000-0000-0000-0000-000000000002',
               10.5,2,'asphalt',80,3.00)
       ON CONFLICT (junction_id,effective_from) DO NOTHING""",

    """INSERT INTO cameras (junction_id,rtsp_url,lane_direction,position_label,active)
       VALUES
         ('b0000000-0000-0000-0000-000000000002','rtsp://cam-host/roadB/entry','inbound', 'Entry gantry',TRUE),
         ('b0000000-0000-0000-0000-000000000002','rtsp://cam-host/roadB/mid',  'inbound', 'Mid-segment', TRUE),
         ('b0000000-0000-0000-0000-000000000002','rtsp://cam-host/roadB/exit', 'outbound','Exit gantry', FALSE)
       ON CONFLICT DO NOTHING""",
]

# ══════════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════════

def banner(msg):
    print(f"\n{'─'*62}\n  {msg}\n{'─'*62}")

def _ok(m):   print(f"  [OK]  {m}")
def _info(m): print(f"  [..] {m}")
def _warn(m): print(f"  [!!] {m}")
def _err(m):  print(f"  [XX] {m}")


def pg_connect(host, port, user, password, dbname="postgres"):
    return psycopg2.connect(
        host=host, port=port, user=user,
        password=password, dbname=dbname,
        connect_timeout=10,
    )


def safe_exec(conn, sql):
    """Execute one statement. Returns True on success or known non-fatal error."""
    sql = sql.strip()
    if not sql:
        return True
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
        conn.commit()
        return True
    except psycopg2.Error as e:
        conn.rollback()
        msg = str(e).lower()
        # Known non-fatal conditions
        if any(x in msg for x in [
            "already exists", "already a hypertable",
            "policy already exists", "compression already enabled",
            "duplicate", "unique violation",
        ]):
            return True
        raise


def has_timescaledb(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_extension WHERE extname='timescaledb'")
        return cur.fetchone() is not None


def db_exists(conn, name):
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_database WHERE datname=%s", (name,))
        return bool(cur.fetchone())


def user_exists(conn, name):
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (name,))
        return bool(cur.fetchone())


def list_tables(conn):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema='public' AND table_type='BASE TABLE'"
        )
        return {r[0] for r in cur.fetchall()}


# ══════════════════════════════════════════════════════════
# SETUP STEPS
# ══════════════════════════════════════════════════════════

def step1_user_and_db(pg_conn, app_user, app_pass, db_name):
    banner("Step 1 — Create user and database")
    pg_conn.autocommit = True

    if user_exists(pg_conn, app_user):
        _info(f"User '{app_user}' already exists")
    else:
        with pg_conn.cursor() as cur:
            cur.execute(
                pgsql.SQL("CREATE USER {} WITH PASSWORD %s").format(
                    pgsql.Identifier(app_user)), (app_pass,))
        _ok(f"User '{app_user}' created")

    if db_exists(pg_conn, db_name):
        _info(f"Database '{db_name}' already exists")
    else:
        with pg_conn.cursor() as cur:
            cur.execute(pgsql.SQL("CREATE DATABASE {} OWNER {}").format(
                pgsql.Identifier(db_name), pgsql.Identifier(app_user)))
        _ok(f"Database '{db_name}' created")

    with pg_conn.cursor() as cur:
        cur.execute(pgsql.SQL(
            "GRANT ALL PRIVILEGES ON DATABASE {} TO {}").format(
            pgsql.Identifier(db_name), pgsql.Identifier(app_user)))
    _ok("Privileges granted")


def step2_extensions(app_conn):
    banner("Step 2 — Extensions")
    safe_exec(app_conn, SQL_PGCRYPTO)
    _ok("pgcrypto (UUID support)")

    try:
        safe_exec(app_conn, SQL_TIMESCALEDB)
        _ok("TimescaleDB enabled — hypertables and time-series features active")
        return True
    except psycopg2.Error as e:
        _warn(
            "TimescaleDB not installed — tables will be plain PostgreSQL tables.\n"
            f"         (Error: {str(e).strip()})\n"
            "         Install from: https://docs.timescale.com/self-hosted/latest/install/"
        )
        app_conn.rollback()
        return False


def step3_enums(app_conn):
    banner("Step 3 — Enum types")
    for stmt in SQL_ENUMS:
        safe_exec(app_conn, stmt)
    _ok(f"{len(SQL_ENUMS)} enum types ready")


def step4_tables(app_conn):
    banner("Step 4 — Tables")
    for stmt in SQL_TABLES:
        m = re.search(r"CREATE TABLE IF NOT EXISTS\s+(\w+)", stmt, re.IGNORECASE)
        name = m.group(1) if m else "?"
        safe_exec(app_conn, stmt)
        _ok(f"Table: {name}")


def step5_indexes(app_conn):
    banner("Step 5 — Indexes")
    for stmt in SQL_INDEXES:
        safe_exec(app_conn, stmt)
    _ok(f"{len(SQL_INDEXES)} indexes ready")


def step6_hypertables(app_conn, tsdb):
    banner("Step 6 — TimescaleDB hypertables")
    if not tsdb:
        _info("Skipped — TimescaleDB not installed. Plain tables work fine for POC.")
        return

    for stmt in SQL_HYPERTABLES:
        m = re.search(r"'(\w+)'", stmt)
        name = m.group(1) if m else "?"
        try:
            safe_exec(app_conn, stmt)
            _ok(f"Hypertable: {name}")
        except psycopg2.Error as e:
            _warn(f"Hypertable {name}: {str(e).strip()}")
            app_conn.rollback()

    for sql, label in [
        (SQL_COMPRESS,        "Compression settings"),
        (SQL_COMPRESS_POLICY, "Compression policy"),
        (SQL_CONT_AGG,        "Continuous aggregate view"),
        (SQL_AGG_POLICY,      "Aggregate refresh policy"),
    ]:
        try:
            safe_exec(app_conn, sql)
            _ok(label)
        except psycopg2.Error as e:
            _warn(f"{label} skipped: {str(e).strip()}")
            app_conn.rollback()


def step7_seed(app_conn):
    banner("Step 7 — Seed demo data")
    for stmt in SQL_SEED:
        safe_exec(app_conn, stmt)
    _ok("Junction A: MG Road x Brigade Road  (4 cameras)")
    _ok("Road B:     Outer Ring Road Segment 7 (3 cameras)")


def step8_grant(app_conn, app_user):
    banner("Step 8 — Grant app user permissions")
    for stmt in [
        f'GRANT ALL PRIVILEGES ON ALL TABLES    IN SCHEMA public TO "{app_user}"',
        f'GRANT ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public TO "{app_user}"',
        f'ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES    TO "{app_user}"',
        f'ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON SEQUENCES TO "{app_user}"',
    ]:
        safe_exec(app_conn, stmt)
    _ok(f"Tables + sequences granted to '{app_user}'")


def step9_verify(app_conn):
    banner("Step 9 — Verify schema")
    existing = list_tables(app_conn)
    missing  = []
    for t in REQUIRED_TABLES:
        if t in existing:
            _ok(f"  {t}")
        else:
            _err(f"  {t}  <-- MISSING")
            missing.append(t)
    if missing:
        _err(f"Missing: {', '.join(missing)}")
        return False
    print(f"\n  All {len(REQUIRED_TABLES)} required tables present.")
    return True


def print_done(host, port, db, user, pwd):
    banner("SETUP COMPLETE")
    print(f"""
  Add these lines to your .env file:
    DATABASE_URL      = postgresql+asyncpg://{user}:{pwd}@{host}:{port}/{db}
    DATABASE_SYNC_URL = postgresql://{user}:{pwd}@{host}:{port}/{db}

  Start the server:
    uvicorn main:app --host 0.0.0.0 --port 8000 --reload

  Open API docs:
    http://localhost:8000/docs

  Test without real cameras (open a 2nd terminal):
    python scripts/simulate_camera.py
    python scripts/simulate_camera.py --with-emergency
    python scripts/simulate_camera.py --with-accident
""")


# ══════════════════════════════════════════════════════════
# ENTRY POINT
# ══════════════════════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser(description="Smart Traffic DB Setup")
    parser.add_argument("--pg-password",  default=None,    help="Postgres superuser password")
    parser.add_argument("--pg-user",      default="postgres", help="Postgres superuser (default: postgres)")
    parser.add_argument("--host",         default=_DB_HOST, help=f"Host (default: {_DB_HOST})")
    parser.add_argument("--port",         default=_DB_PORT, type=int, help=f"Port (default: {_DB_PORT})")
    parser.add_argument("--db-name",      default=_DB_NAME, help=f"Database name (default: {_DB_NAME})")
    parser.add_argument("--app-user",     default=_APP_USER, help=f"App DB user (default: {_APP_USER})")
    parser.add_argument("--app-password", default=_APP_PASS, help=f"App DB password (default: {_APP_PASS})")
    parser.add_argument("--no-seed",      action="store_true", help="Skip demo data")
    parser.add_argument("--reset",        action="store_true", help="DROP database and recreate")
    parser.add_argument("--verify-only",  action="store_true", help="Only check tables, no changes")
    args = parser.parse_args()

    host     = args.host
    port     = args.port
    db_name  = args.db_name
    app_user = args.app_user
    app_pass = args.app_password
    pg_user  = args.pg_user

    banner("Smart Traffic System — Database Setup")
    print(f"  Postgres : {host}:{port}  (superuser: {pg_user})")
    print(f"  Database : {db_name}")
    print(f"  App user : {app_user}")

    # ── Get superuser password ────────────────────────────
    pg_password = args.pg_password or os.getenv("PGPASSWORD")
    if not pg_password:
        print(f"\n  Enter password for Postgres superuser '{pg_user}'")
        print(  "  (This is the password you set when installing PostgreSQL/pgAdmin)")
        pg_password = getpass.getpass("  Password: ")

    # ── Connect ───────────────────────────────────────────
    try:
        pg_conn = pg_connect(host, port, pg_user, pg_password)
        _ok("Connected to PostgreSQL as superuser")
    except psycopg2.OperationalError as e:
        _err(f"Cannot connect: {e}")
        print("""
  Troubleshooting:
    1. Make sure PostgreSQL is running (check Windows Services or pgAdmin)
    2. Correct password?  Try: python scripts/setup_db.py --pg-password yourpass
    3. Correct port?      Default is 5432
    4. Windows tip:       superuser is usually 'postgres'
""")
        sys.exit(1)

    # ── Verify-only ───────────────────────────────────────
    if args.verify_only:
        banner("Verify-only mode")
        try:
            app_conn = pg_connect(host, port, pg_user, pg_password, db_name)
            success  = step9_verify(app_conn)
            app_conn.close()
        except psycopg2.OperationalError:
            _err(f"Database '{db_name}' not found. Run setup first.")
            success = False
        pg_conn.close()
        sys.exit(0 if success else 1)

    # ── Reset ─────────────────────────────────────────────
    if args.reset:
        banner("RESET — dropping database")
        confirm = input(f"  Type '{db_name}' to confirm DROP: ").strip()
        if confirm != db_name:
            print("  Aborted.")
            pg_conn.close(); sys.exit(0)
        pg_conn.autocommit = True
        with pg_conn.cursor() as cur:
            cur.execute(f"""
                SELECT pg_terminate_backend(pid) FROM pg_stat_activity
                WHERE datname='{db_name}' AND pid<>pg_backend_pid()
            """)
            cur.execute(f'DROP DATABASE IF EXISTS "{db_name}"')
        _ok(f"Database '{db_name}' dropped")

    # ── Main flow ─────────────────────────────────────────
    step1_user_and_db(pg_conn, app_user, app_pass, db_name)
    pg_conn.close()

    try:
        app_conn = pg_connect(host, port, pg_user, pg_password, db_name)
    except psycopg2.OperationalError as e:
        _err(f"Cannot connect to '{db_name}': {e}")
        sys.exit(1)

    tsdb = step2_extensions(app_conn)
    step3_enums(app_conn)
    step4_tables(app_conn)
    step5_indexes(app_conn)
    step6_hypertables(app_conn, tsdb)

    if not args.no_seed:
        step7_seed(app_conn)

    step8_grant(app_conn, app_user)
    success = step9_verify(app_conn)
    app_conn.close()

    if success:
        print_done(host, port, db_name, app_user, app_pass)
        sys.exit(0)
    else:
        _err("Setup completed with errors — check output above")
        sys.exit(1)


if __name__ == "__main__":
    main()