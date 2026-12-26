"""Order lifecycle, deduplication, ownership, and durable dispatch enqueue."""
import hashlib
import json
import time
import uuid
from .auth import require_role
from .errors import ApiError
from .geo import distance_km

ACTIVE_STATUSES = ("READY", "PICKED_UP")
TERMINAL_STATUSES = ("DELIVERED", "CANCELLED")


def new_id():
    return str(uuid.uuid4())


def add_event(conn, order_id, kind, payload, now):
    conn.execute(
        "INSERT INTO order_events(order_id,kind,created_at,payload) VALUES(?,?,?,?)",
        (order_id, kind, now, json.dumps(payload, separators=(",", ":"))),
    )


def find_order(conn, order_id):
    row = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    if not row:
        raise ApiError(404, "ORDER_NOT_FOUND", "Order does not exist.")
    return row


def check_order_access(order, actor):
    allowed = (
        actor.role == "admin"
        or (actor.role == "customer" and order["customer_id"] == actor.id)
        or (actor.role == "restaurant" and order["restaurant_id"] == actor.id)
        or (actor.role == "rider" and order["rider_id"] == actor.id)
    )
    if not allowed:
        raise ApiError(403, "FORBIDDEN", "You cannot access this order.")


def order_json(row):
    return {
        "id": row["id"], "status": row["status"], "total": row["total_cents"] / 100,
        "customer_id": row["customer_id"], "restaurant_id": row["restaurant_id"],
        "rider_id": row["rider_id"], "payment_status": "SUCCEEDED" if row["paid"] else "PENDING",
        "paid": bool(row["paid"]),
        "pickup": {"lat": row["pickup_lat"], "lng": row["pickup_lng"]},
        "dropoff": {"lat": row["dropoff_lat"], "lng": row["dropoff_lng"]},
        "items": json.loads(row["items_json"]),
        "created_at": row["created_at"], "updated_at": row["updated_at"],
        "ready_at": row["ready_at"], "assigned_at": row["assigned_at"],
        "picked_up_at": row["picked_up_at"], "delivered_at": row["delivered_at"],
    }


def create_order(db, actor, body, key):
    require_role(actor, "customer", "admin")
    if not key or not key.strip() or len(key) > 200:
        raise ApiError(422, "INVALID_IDEMPOTENCY_KEY", "Idempotency-Key must contain 1–200 characters.")
    customer_id = body.customer_id or actor.id
    if actor.role == "customer" and customer_id != actor.id:
        raise ApiError(403, "FORBIDDEN", "Customers can only create their own orders.")
    data = body.model_dump(mode="json")
    data["customer_id"] = customer_id
    data["total"] = int(body.total * 100)
    digest = hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    with db.transaction() as conn:
        prior = conn.execute("SELECT * FROM orders WHERE customer_id=? AND idempotency_key=?",
                             (customer_id, key)).fetchone()
        if prior:
            if prior["request_hash"] != digest:
                raise ApiError(409, "IDEMPOTENCY_CONFLICT", "This key was already used with a different request.")
            return order_json(prior), True
        customer = conn.execute("SELECT * FROM actors WHERE id=? AND role='customer'", (customer_id,)).fetchone()
        restaurant = conn.execute("SELECT * FROM actors WHERE id=? AND role='restaurant'", (body.restaurant_id,)).fetchone()
        if not customer or not restaurant:
            raise ApiError(404, "ACTOR_NOT_FOUND", "Customer or restaurant does not exist.")
        pickup = (body.pickup.lat, body.pickup.lng) if body.pickup else (restaurant["lat"], restaurant["lng"])
        dropoff = (body.dropoff.lat, body.dropoff.lng) if body.dropoff else (customer["lat"], customer["lng"])
        if None in (*pickup, *dropoff):
            raise ApiError(422, "MISSING_COORDINATES", "Supply pickup and dropoff coordinates.")
        order_id, now = new_id(), time.time()
        conn.execute("""
            INSERT INTO orders(id,customer_id,restaurant_id,status,total_cents,pickup_lat,pickup_lng,
                dropoff_lat,dropoff_lng,items_json,idempotency_key,request_hash,created_at,updated_at)
            VALUES(?,?,?,'PLACED',?,?,?,?,?,?,?,?,?,?)
        """, (order_id, customer_id, body.restaurant_id, int(body.total * 100), *pickup, *dropoff,
              json.dumps(body.items), key, digest, now, now))
        add_event(conn, order_id, "status", {"status": "PLACED"}, now)
        return order_json(find_order(conn, order_id)), False


def get_order(db, actor, order_id):
    with db.read() as conn:
        order = find_order(conn, order_id)
        check_order_access(order, actor)
        return order_json(order)


def update_status(db, actor, order_id, target):
    with db.transaction() as conn:
        order = find_order(conn, order_id)
        check_order_access(order, actor)
        old = order["status"]
        if target in {"ACCEPTED", "READY"}:
            require_role(actor, "restaurant", "admin")
        elif target in {"PICKED_UP", "DELIVERED"}:
            require_role(actor, "rider", "admin")
        elif target == "CANCELLED":
            require_role(actor, "customer", "restaurant", "admin")
        elif target == "PLACED":
            raise ApiError(409, "ILLEGAL_TRANSITION", "PLACED is set only by order creation.")
        if old == target:
            return order_json(order)  # Network retry of an already-applied update.
        if old in TERMINAL_STATUSES:
            raise ApiError(409, "ILLEGAL_TRANSITION", f"{old} is terminal.")
        if target == "CANCELLED":
            require_role(actor, "customer", "restaurant", "admin")
            allowed = {"PLACED", "ACCEPTED"} if actor.role == "customer" else {"PLACED", "ACCEPTED", "READY"}
            if old not in allowed:
                raise ApiError(409, "CANCELLATION_NOT_ALLOWED", "This order can no longer be cancelled by your role.")
        else:
            transitions = {"PLACED": "ACCEPTED", "ACCEPTED": "READY", "READY": "PICKED_UP", "PICKED_UP": "DELIVERED"}
            if transitions.get(old) != target:
                raise ApiError(409, "ILLEGAL_TRANSITION", f"Cannot transition from {old} to {target}.")
            if target in {"ACCEPTED", "READY"}:
                require_role(actor, "restaurant", "admin")
                if not order["paid"]:
                    raise ApiError(409, "PAYMENT_REQUIRED", "Payment must succeed before restaurant acceptance.")
            else:
                require_role(actor, "rider", "admin")
                if not order["rider_id"]:
                    raise ApiError(409, "RIDER_NOT_ASSIGNED", "A rider must accept an offer before pickup.")
        now = time.time()
        timestamp_column = {"READY": "ready_at", "PICKED_UP": "picked_up_at", "DELIVERED": "delivered_at"}.get(target)
        if timestamp_column:
            # Column name is from a constant allowlist, never user input.
            conn.execute(f"UPDATE orders SET status=?,updated_at=?,{timestamp_column}=? WHERE id=?",
                         (target, now, now, order_id))
        else:
            conn.execute("UPDATE orders SET status=?,updated_at=? WHERE id=?", (target, now, order_id))
        if target == "READY":
            # Outbox/queue row and READY transition commit together. No dispatch in HTTP.
            conn.execute("INSERT INTO dispatch_jobs(order_id,due_at) VALUES(?,?)", (order_id, now))
        elif target == "CANCELLED":
            conn.execute("UPDATE offers SET state='CANCELLED',responded_at=? WHERE order_id=? AND state='PENDING'",
                         (now, order_id))
            conn.execute("DELETE FROM dispatch_jobs WHERE order_id=?", (order_id,))
        add_event(conn, order_id, "status", {"status": target}, now)
        return order_json(find_order(conn, order_id))


def tracking_context(db, actor, order_id, settings):
    now = time.time()
    with db.read() as conn:
        conn.execute("BEGIN")  # consistent snapshot of order + latest position
        order = find_order(conn, order_id)
        check_order_access(order, actor)
        loc = (conn.execute("SELECT * FROM rider_locations WHERE rider_id=?", (order["rider_id"],)).fetchone()
               if order["status"] not in TERMINAL_STATUSES else None)
        last_event = conn.execute("SELECT MAX(event_id) FROM order_events WHERE order_id=?", (order_id,)).fetchone()[0]
        data = order_json(order)
    online = bool(loc and loc["last_seen"] > now - settings.offline_seconds)
    location = ({"lat": loc["lat"], "lng": loc["lng"], "last_seen": loc["last_seen"], "online": online}
                if loc else None)
    eta_seconds = None
    if data["status"] == "DELIVERED":
        eta_seconds = 0
    elif online and data["status"] in ACTIVE_STATUSES:
        pickup, dropoff = data["pickup"], data["dropoff"]
        if data["status"] == "READY":
            km = distance_km(loc["lat"], loc["lng"], pickup["lat"], pickup["lng"])
            km += distance_km(pickup["lat"], pickup["lng"], dropoff["lat"], dropoff["lng"])
            eta_seconds = round(km * 1.25 / 22 * 3600 + 90)
        else:
            km = distance_km(loc["lat"], loc["lng"], dropoff["lat"], dropoff["lng"])
            eta_seconds = round(km * 1.25 / 22 * 3600)
        eta_seconds = max(0, eta_seconds)
    return data, {
        "type": "tracking", "order_id": data["id"], "id": data["id"], "status": data["status"],
        "payment_status": data["payment_status"], "rider_id": data["rider_id"],
        "rider_location": location, "location": location, "rider_online": online,
        "eta_seconds": eta_seconds, "eta_minutes": round(eta_seconds / 60, 1) if eta_seconds is not None else None,
        "eta": eta_seconds, "eta_method": "straight-line distance × 1.25 / 22 km/h; 90s pickup buffer",
        "updated_at": data["updated_at"], "event_id": last_event,
        "timestamp": now,
    }


def tracking_snapshot(db, actor, order_id, settings):
    return tracking_context(db, actor, order_id, settings)[1]
