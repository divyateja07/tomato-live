"""Durable asynchronous dispatch queue and concurrency-safe offer acceptance."""
import logging
import threading
import time
from .auth import require_role
from .errors import ApiError
from .geo import available_nearby
from .orders import add_event, find_order, new_id, order_json

log = logging.getLogger(__name__)


def check_rider(actor, rider_id):
    require_role(actor, "rider", "admin")
    if actor.role == "rider" and actor.id != rider_id:
        raise ApiError(403, "FORBIDDEN", "You can only act as your own rider.")


def rider_load(conn, rider_id):
    return conn.execute(
        "SELECT COUNT(*) FROM orders WHERE rider_id=? AND status IN ('READY','PICKED_UP')", (rider_id,)
    ).fetchone()[0]


def dispatch_one(db, settings):
    """One short transaction. Multiple worker threads/processes may call this safely."""
    # Cheap read avoids taking the writer lock when the queue is empty.
    with db.read() as conn:
        if not conn.execute("SELECT 1 FROM dispatch_jobs WHERE due_at<=? LIMIT 1", (time.time(),)).fetchone():
            return False
    with db.transaction() as conn:
        now = time.time()
        job = conn.execute("SELECT * FROM dispatch_jobs WHERE due_at<=? ORDER BY due_at,order_id LIMIT 1",
                           (now,)).fetchone()
        if not job:
            return False
        order_id = job["order_id"]
        order = find_order(conn, order_id)
        if order["status"] != "READY" or order["rider_id"]:
            conn.execute("DELETE FROM dispatch_jobs WHERE order_id=?", (order_id,))
            return True
        pending = conn.execute("SELECT * FROM offers WHERE order_id=? AND state='PENDING'", (order_id,)).fetchone()
        if pending:
            if pending["expires_at"] > now:
                conn.execute("UPDATE dispatch_jobs SET due_at=? WHERE order_id=?", (pending["expires_at"], order_id))
                return True
            conn.execute("UPDATE offers SET state='EXPIRED',responded_at=? WHERE id=?", (now, pending["id"]))
            add_event(conn, order_id, "offer_expired", {"offer_id": pending["id"]}, now)
        riders = available_nearby(conn, order["pickup_lat"], order["pickup_lng"],
                                  settings.dispatch_radius_km, now, settings.offline_seconds, order_id)
        if not riders:
            conn.execute("UPDATE dispatch_jobs SET due_at=?,attempts=attempts+1 WHERE order_id=?",
                         (now + settings.retry_seconds, order_id))
            return True
        rider, distance = riders[0]
        offer_id, expires = new_id(), now + settings.offer_seconds
        conn.execute("INSERT INTO offers(id,order_id,rider_id,state,created_at,expires_at) VALUES(?,?,?,'PENDING',?,?)",
                     (offer_id, order_id, rider["rider_id"], now, expires))
        conn.execute("UPDATE dispatch_jobs SET due_at=?,attempts=attempts+1 WHERE order_id=?", (expires, order_id))
        add_event(conn, order_id, "offer_created", {"offer_id": offer_id, "rider_id": rider["rider_id"],
                  "distance_km": round(distance, 3), "expires_at": expires}, now)
        return True


def list_offers(db, actor, rider_id):
    check_rider(actor, rider_id)
    with db.read() as conn:
        rows = conn.execute(
            "SELECT id,order_id,expires_at FROM offers WHERE rider_id=? AND state='PENDING' AND expires_at>? ORDER BY created_at,id",
            (rider_id, time.time()),
        ).fetchall()
    return {"offers": [{"offer_id": r["id"], "order_id": r["order_id"]} for r in rows]}


def accept_offer(db, settings, actor, rider_id, offer_id):
    check_rider(actor, rider_id)
    with db.transaction() as conn:
        now = time.time()  # sample after writer lock is acquired, not at request arrival
        offer = conn.execute("SELECT * FROM offers WHERE id=? AND rider_id=?", (offer_id, rider_id)).fetchone()
        if not offer:
            raise ApiError(404, "OFFER_NOT_FOUND", "Offer does not belong to this rider.")
        order = find_order(conn, offer["order_id"])
        if offer["state"] == "ACCEPTED" and order["rider_id"] == rider_id and order["status"] != "CANCELLED":
            return order_json(order)
        if offer["state"] != "PENDING" or offer["expires_at"] <= now:
            raise ApiError(409, "OFFER_EXPIRED", "Offer expired or is no longer available.")
        if order["status"] != "READY" or order["rider_id"]:
            raise ApiError(409, "ORDER_UNAVAILABLE", "Order is no longer available.")
        rider = conn.execute("SELECT capacity FROM actors WHERE id=? AND role='rider'", (rider_id,)).fetchone()
        loc = conn.execute("SELECT last_seen FROM rider_locations WHERE rider_id=?", (rider_id,)).fetchone()
        if not loc or loc["last_seen"] <= now - settings.offline_seconds:
            raise ApiError(409, "RIDER_OFFLINE", "Send a fresh location before accepting.")
        if not rider or rider_load(conn, rider_id) >= rider["capacity"]:
            raise ApiError(409, "CAPACITY_EXCEEDED", "Rider is already at capacity.")
        # Atomic guarded assignment: one order, one rider. Writer lock serializes
        # the capacity check against other accepts, worker offers and cancellation.
        result = conn.execute("UPDATE orders SET rider_id=?,assigned_at=?,updated_at=? WHERE id=? AND status='READY' AND rider_id IS NULL",
                              (rider_id, now, now, order["id"]))
        if result.rowcount != 1:
            raise ApiError(409, "ORDER_UNAVAILABLE", "Order was already assigned.")
        conn.execute("UPDATE offers SET state='ACCEPTED',responded_at=? WHERE id=?", (now, offer_id))
        conn.execute("DELETE FROM dispatch_jobs WHERE order_id=?", (order["id"],))
        add_event(conn, order["id"], "rider_assigned", {"rider_id": rider_id, "offer_id": offer_id}, now)
        return order_json(find_order(conn, order["id"]))


class DispatchWorker:
    """Wakeable background thread, not a FastAPI BackgroundTask/request callback."""
    def __init__(self, db, settings):
        self.db, self.settings = db, settings
        self.stop_event, self.wake_event = threading.Event(), threading.Event()
        self.thread = threading.Thread(target=self.run, name="dispatch-worker", daemon=True)

    def start(self):
        self.thread.start()

    def wake(self):
        self.wake_event.set()

    def stop(self):
        self.stop_event.set()
        self.wake()
        self.thread.join(timeout=20)

    def run(self):
        while not self.stop_event.is_set():
            try:
                for _ in range(128):
                    if self.stop_event.is_set() or not dispatch_one(self.db, self.settings):
                        break
            except Exception:
                log.exception("Dispatch transaction failed; persistent job will be retried.")
            self.wake_event.wait(self.settings.worker_poll_seconds)
            self.wake_event.clear()
