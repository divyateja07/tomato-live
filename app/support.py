"""Grounded support: an optional model selects read-only tools, server renders facts."""
import json
import logging
import time
import httpx
from .auth import require_role
from .errors import ApiError
from .orders import get_order, tracking_context

log = logging.getLogger(__name__)


def classify_delay_reason(order, tracking, now=None):
    """Ops taxonomy. Reasons describe known data, never infer traffic or kitchen faults."""
    now = time.time() if now is None else now
    status = order["status"]
    if status == "CANCELLED":
        return {"code": "CANCELLED", "is_delayed": False, "detail": "The order was cancelled."}
    if status == "DELIVERED":
        return {"code": "DELIVERED", "is_delayed": False, "detail": "Delivery is complete."}
    if not order["paid"]:
        return {"code": "WAITING_PAYMENT", "is_delayed": now-order["created_at"] >= 120,
                "detail": "Payment has not succeeded."}
    if status == "PLACED":
        return {"code": "WAITING_RESTAURANT_ACCEPTANCE", "is_delayed": now-order["created_at"] >= 180,
                "detail": "Payment succeeded; the restaurant has not accepted the order yet."}
    if status == "ACCEPTED":
        return {"code": "RESTAURANT_PREPARATION", "is_delayed": now-order["updated_at"] >= 900,
                "detail": "The restaurant has accepted the order but has not marked it ready."}
    if not order["rider_id"]:
        return {"code": "WAITING_FOR_RIDER", "is_delayed": now-(order["ready_at"] or now) >= 30,
                "detail": "The food is ready and no rider has accepted an offer yet."}
    if not tracking["rider_online"]:
        return {"code": "RIDER_OFFLINE", "is_delayed": True,
                "detail": "The assigned rider has not sent a recent location; current ETA is unavailable."}
    if status == "READY":
        return {"code": "RIDER_TO_PICKUP", "is_delayed": now-(order["assigned_at"] or now) >= 600,
                "detail": "A rider is assigned, but the order has not been marked picked up."}
    return {"code": "IN_TRANSIT", "is_delayed": now-(order["picked_up_at"] or now) >= 1800,
            "detail": "The rider has picked up the order and delivery is in progress."}


TOOL_DESCRIPTIONS = [
    {"type": "function", "function": {"name": "get_order_status",
     "description": "Read the authorized order's actual status, assigned rider and live ETA.",
     "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}},
    {"type": "function", "function": {"name": "classify_delay_reason",
     "description": "Classify the authorized order's delay reason using recorded facts.",
     "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}},
]


def select_tool(question, settings):
    """Optional OpenAI-compatible model is a planner only; it never writes the answer."""
    local = "classify_delay_reason" if any(word in question.lower() for word in
                                          ("why", "late", "delay", "taking", "slow", "stuck")) else "get_order_status"
    if not (settings.support_model_url and settings.support_model_token and settings.support_model):
        return local, "local_intent"
    try:
        response = httpx.post(
            settings.support_model_url,
            headers={"Authorization": f"Bearer {settings.support_model_token}"},
            json={"model": settings.support_model, "messages": [
                {"role": "system", "content": "Select a provided read-only tool to answer the user's support question. Never invent facts or select an order ID."},
                {"role": "user", "content": question},
            ], "tools": TOOL_DESCRIPTIONS, "tool_choice": "required"}, timeout=4.0,
        )
        response.raise_for_status()
        call = response.json()["choices"][0]["message"]["tool_calls"][0]["function"]
        if call["name"] in {"get_order_status", "classify_delay_reason"} and json.loads(call["arguments"] or "{}") == {}:
            return call["name"], "model_tool_call"
    except (httpx.HTTPError, KeyError, ValueError, IndexError, TypeError):
        log.warning("Support planner unavailable; using local intent router.")
    return local, "local_intent_fallback"


def resolve_order_id(db, actor, requested):
    if requested:
        return requested
    if actor.role != "customer":
        raise ApiError(422, "ORDER_ID_REQUIRED", "Supply order_id.")
    with db.read() as conn:
        row = conn.execute("SELECT id FROM orders WHERE customer_id=? ORDER BY created_at DESC LIMIT 1",
                           (actor.id,)).fetchone()
    if not row:
        raise ApiError(404, "ORDER_NOT_FOUND", "You have no orders.")
    return row["id"]


def ask_support(db, settings, actor, question):
    require_role(actor, "customer", "restaurant", "admin", "rider")
    order_id = resolve_order_id(db, actor, question.order_id)
    # Authorization is performed before the planner and again during data lookup.
    get_order(db, actor, order_id)
    selected, mode = select_tool(question.question, settings)

    tool_names = []

    def get_order_status():
        tool_names.append("get_order_status")
        return tracking_context(db, actor, order_id, settings)

    def get_delay(context=None):
        tool_names.append("classify_delay_reason")
        order, tracking = context if context is not None else get_order_status()
        return classify_delay_reason(order, tracking), tracking

    tools = {"get_order_status": get_order_status, "classify_delay_reason": get_delay}
    # Always execute both data tools against one consistent order/location snapshot.
    result = tools[selected]()
    if selected == "classify_delay_reason":
        delay, tracking = result
    else:
        delay, tracking = tools["classify_delay_reason"](result)
    status = tracking["status"]
    eta = tracking["eta_seconds"]
    if status == "DELIVERED":
        eta_text = "The order has already been delivered."
    elif status == "CANCELLED":
        eta_text = "There is no delivery ETA for a cancelled order."
    elif eta is not None:
        eta_text = f"Estimated time remaining: about {max(1, round(eta / 60))} minute(s)."
    else:
        eta_text = "A reliable ETA is not available yet."
    if selected == "classify_delay_reason":
        prefix = "The recorded reason is: " if delay["is_delayed"] else "Here is what the current stage shows (no delay confirmed): "
    else:
        prefix = ""
    answer = f"Order {order_id} is {status}. {prefix}{delay['detail']} {eta_text}"
    return {"answer": answer, "order_id": order_id, "status": status, "eta_seconds": eta,
            "delay_reason": delay["code"], "delay": delay, "tool_calls": tool_names,
            "grounded": True, "planner": mode, "data": tracking}


def ops_delay_report(db, settings, actor, limit):
    require_role(actor, "admin")
    with db.read() as conn:
        ids = [r["id"] for r in conn.execute(
            "SELECT id FROM orders WHERE status NOT IN ('DELIVERED','CANCELLED') ORDER BY created_at DESC LIMIT ?", (limit,)
        )]
    counts, orders = {}, []
    for order_id in ids:
        order, tracking = tracking_context(db, actor, order_id, settings)
        reason = classify_delay_reason(order, tracking)
        counts[reason["code"]] = counts.get(reason["code"], 0) + 1
        orders.append({"order_id": order_id, "status": order["status"], **reason})
    return {"counts": counts, "orders": orders, "sample_size": len(orders)}
