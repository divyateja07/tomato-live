"""Small SQL persistence layer: WAL, foreign keys, indexed GEO and atomic writes."""
import sqlite3
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS actors (
    id TEXT PRIMARY KEY,
    role TEXT NOT NULL CHECK(role IN ('customer','restaurant','rider','admin')),
    email TEXT UNIQUE,
    password_hash TEXT,
    capacity INTEGER NOT NULL DEFAULT 0 CHECK(capacity >= 0),
    lat REAL, lng REAL
);
CREATE TABLE IF NOT EXISTS rider_locations (
    location_id INTEGER PRIMARY KEY,
    rider_id TEXT NOT NULL UNIQUE REFERENCES actors(id),
    lat REAL NOT NULL CHECK(lat BETWEEN -90 AND 90),
    lng REAL NOT NULL CHECK(lng BETWEEN -180 AND 180),
    last_seen REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_location_seen ON rider_locations(last_seen);
CREATE VIRTUAL TABLE IF NOT EXISTS rider_geo USING rtree(
    location_id, min_lat, max_lat, min_lng, max_lng
);
CREATE TRIGGER IF NOT EXISTS geo_insert AFTER INSERT ON rider_locations BEGIN
    INSERT INTO rider_geo VALUES (new.location_id,new.lat,new.lat,new.lng,new.lng);
END;
CREATE TRIGGER IF NOT EXISTS geo_update AFTER UPDATE OF lat,lng ON rider_locations BEGIN
    UPDATE rider_geo SET min_lat=new.lat,max_lat=new.lat,min_lng=new.lng,max_lng=new.lng
    WHERE location_id=new.location_id;
END;
CREATE TRIGGER IF NOT EXISTS geo_delete AFTER DELETE ON rider_locations BEGIN
    DELETE FROM rider_geo WHERE location_id=old.location_id;
END;
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES actors(id),
    restaurant_id TEXT NOT NULL REFERENCES actors(id),
    rider_id TEXT REFERENCES actors(id),
    status TEXT NOT NULL CHECK(status IN ('PLACED','ACCEPTED','READY','PICKED_UP','DELIVERED','CANCELLED')),
    total_cents INTEGER NOT NULL CHECK(total_cents > 0),
    paid INTEGER NOT NULL DEFAULT 0 CHECK(paid IN (0,1)),
    pickup_lat REAL NOT NULL, pickup_lng REAL NOT NULL,
    dropoff_lat REAL NOT NULL, dropoff_lng REAL NOT NULL,
    items_json TEXT NOT NULL DEFAULT '[]',
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    created_at REAL NOT NULL, updated_at REAL NOT NULL,
    ready_at REAL, assigned_at REAL, picked_up_at REAL, delivered_at REAL,
    UNIQUE(customer_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_orders_rider ON orders(rider_id,status);
CREATE INDEX IF NOT EXISTS idx_orders_customer ON orders(customer_id,created_at DESC);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status,ready_at);
CREATE TABLE IF NOT EXISTS offers (
    id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES orders(id),
    rider_id TEXT NOT NULL REFERENCES actors(id),
    state TEXT NOT NULL CHECK(state IN ('PENDING','ACCEPTED','EXPIRED','CANCELLED')),
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    responded_at REAL
);
-- Last line of defence: only one pending or accepted offer per order.
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_per_order ON offers(order_id) WHERE state='PENDING';
CREATE UNIQUE INDEX IF NOT EXISTS one_accepted_per_order ON offers(order_id) WHERE state='ACCEPTED';
CREATE INDEX IF NOT EXISTS idx_offers_rider ON offers(rider_id,state,expires_at);
CREATE INDEX IF NOT EXISTS idx_offers_order ON offers(order_id,rider_id,created_at);
CREATE TABLE IF NOT EXISTS dispatch_jobs (
    order_id TEXT PRIMARY KEY REFERENCES orders(id),
    due_at REAL NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_jobs_due ON dispatch_jobs(due_at,order_id);
CREATE TABLE IF NOT EXISTS payments (
    event_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES orders(id),
    amount_cents INTEGER NOT NULL,
    received_at REAL NOT NULL,
    event_type TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_payment_per_order ON payments(order_id)
    WHERE event_type='payment.succeeded';
CREATE TABLE IF NOT EXISTS order_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL REFERENCES orders(id),
    kind TEXT NOT NULL,
    created_at REAL NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_order ON order_events(order_id,event_id);
"""


class Database:
    def __init__(self, path: str):
        self.path = path
        if path == ":memory:":
            raise ValueError("Use a file-backed database, including for tests.")

    def connect(self):
        conn = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def initialize(self):
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self.read() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)

    @contextmanager
    def read(self):
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self):
        """Acquire the reserved writer lock BEFORE reading assignment state."""
        with self.read() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
