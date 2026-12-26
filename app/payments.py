"""Verify the raw signed webhook, reject stale/replayed events, apply payment once."""
import hashlib
import hmac
import time
from pydantic import ValidationError
from .errors import ApiError
from .orders import add_event, find_order
from .schemas import PaymentEvent

MAX_CLOCK_SKEW = 300


def verify_signature(secret, timestamp_and_signature, raw_body, now=None):
    now = time.time() if now is None else now
    try:
        parts = {}
        for part in timestamp_and_signature.split(","):
            key, value = part.strip().split("=", 1)
            if key in parts:
                raise ValueError("duplicate")
            parts[key] = value
        stamp = parts["t"]
        timestamp = int(stamp)
        signature = parts["v1"]
        if abs(now - timestamp) > MAX_CLOCK_SKEW:
            raise ValueError("stale")
        if len(signature) != 64:
            raise ValueError("invalid hmac length")
        message = stamp.encode() + b"." + raw_body
        expected = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature.lower(), expected):
            raise ValueError("bad hmac")
    except (AttributeError, KeyError, ValueError, TypeError):
        raise ApiError(401, "INVALID_SIGNATURE", "Invalid or stale webhook signature.") from None


def process_webhook(db, settings, signature, raw_body):
    verify_signature(settings.webhook_secret, signature, raw_body)
    try:
        event = PaymentEvent.model_validate_json(raw_body)
    except ValidationError:
        raise ApiError(422, "INVALID_PAYMENT_EVENT", "Invalid payment event.") from None
    with db.transaction() as conn:
        now = time.time()
        existing = conn.execute("SELECT event_id FROM payments WHERE event_id=?", (event.id,)).fetchone()
        if existing:
            raise ApiError(409, "PAYMENT_REPLAY", "Payment event already processed; no changes made.")
        order = find_order(conn, event.data.order_id)
        if order["paid"]:
            raise ApiError(409, "ORDER_ALREADY_PAID", "Payment was already recorded for this order.")
        if order["status"] != "PLACED":
            raise ApiError(409, "ORDER_NOT_PAYABLE", "Only placed orders can be paid.")
        amount = int(event.data.amount * 100)
        if amount != order["total_cents"]:
            raise ApiError(409, "AMOUNT_MISMATCH", "Payment amount does not match order total.")
        conn.execute("INSERT INTO payments VALUES(?,?,?,?,?)", (event.id, order["id"], amount, now, event.type))
        conn.execute("UPDATE orders SET paid=1,updated_at=? WHERE id=?", (now, order["id"]))
        add_event(conn, order["id"], "payment_succeeded", {"event_id": event.id}, now)
        return {"received": True, "order_id": order["id"], "payment_status": "SUCCEEDED"}
