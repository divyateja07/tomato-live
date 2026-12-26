"""HTTP layer and SSE gateway. Business logic is in focused service modules."""
import asyncio
from collections import defaultdict
from contextlib import asynccontextmanager
import json
import hashlib
import logging
import time
from typing import Annotated
from fastapi import Depends, FastAPI, Header, Request, Response, Query
from fastapi.responses import StreamingResponse, JSONResponse
from .auth import Actor, current_actor, issue_token, seed_demo, verify_password
from .config import Settings
from .db import Database
from .dispatch import DispatchWorker, accept_offer, check_rider, list_offers
from .errors import ApiError, envelope, install_error_handlers
from .geo import upsert_location
from .orders import create_order, get_order, new_id, tracking_snapshot, update_status
from .payments import process_webhook
from .schemas import (EvalActors, Login, OrderCreate, RiderPing, StatusUpdate, SupportQuestion,
                      EvalResponse, OffersResponse, OrderResponse, ErrorResponse)
from .support import ask_support, ops_delay_report

logging.basicConfig(level=logging.INFO)
Auth = Annotated[Actor, Depends(current_actor)]


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app):
        s = settings or Settings.from_env()
        db = Database(s.database_path)
        db.initialize()
        seed_demo(db, s)
        worker = DispatchWorker(db, s)
        app.state.settings, app.state.db, app.state.worker = s, db, worker
        worker.start()
        try:
            yield
        finally:
            await asyncio.to_thread(app.state.worker.stop)

    app = FastAPI(
        title="Tomato Live", version="1.0.0", lifespan=lifespan,
        description="Order dispatch, signed payments, rider locations, live tracking, and grounded support.",
        docs_url="/docs", redoc_url="/redoc",
        responses={code: {"model": ErrorResponse} for code in (401, 403, 404, 409, 422, 429, 500)},
    )
    install_error_handlers(app)
    buckets = defaultdict(int)
    current_minute = -1

    @app.middleware("http")
    async def rate_limit(request: Request, call_next):
        nonlocal current_minute
        # A simple per-token fixed window, intentionally generous for the simulator.
        # JWT validation is still mandatory at the relevant endpoint.
        limit = request.app.state.settings.rate_limit_per_minute
        if limit > 0 and request.url.path.startswith("/api/"):
            minute = int(time.time() // 60)
            if minute != current_minute:
                buckets.clear()
                current_minute = minute
            identity = request.headers.get("authorization") or (request.client.host if request.client else "unknown")
            key = hashlib.sha256(identity.encode()).hexdigest()
            if request.url.path == "/api/auth/login":
                key = "login:" + key
            # Cap memory usage even when malformed tokens rotate.
            if len(buckets) >= 20_000 and key not in buckets:
                return JSONResponse(envelope("RATE_LIMITED", "Too many request identities."), 429)
            buckets[key] += 1
            effective_limit = min(limit, 30) if request.url.path == "/api/auth/login" else limit
            if buckets[key] > effective_limit:
                return JSONResponse(envelope("RATE_LIMITED", "Request limit exceeded."), 429,
                                    headers={"Retry-After": str(60 - int(time.time() % 60))})
        return await call_next(request)

    @app.get("/", tags=["Service"])
    def home():
        return {"name": "Tomato Live", "version": "1.0.0", "docs": "/docs",
                "health": "/health", "description": "Live order dispatch and tracking API"}

    @app.get("/health", tags=["Service"])
    def health(request: Request):
        with request.app.state.db.read() as conn:
            conn.execute("SELECT 1").fetchone()
        if not request.app.state.worker.thread.is_alive():
            raise ApiError(503, "WORKER_UNAVAILABLE", "Dispatch worker is not running.")
        return {"status": "ok", "database": "ok", "dispatch_worker": "running",
                "location_index": "sqlite-rtree", "eval_enabled": request.app.state.settings.eval_enabled}

    @app.post("/api/auth/login", tags=["Auth"])
    def login(body: Login, request: Request):
        with request.app.state.db.read() as conn:
            row = conn.execute("SELECT * FROM actors WHERE email=?", (body.email.strip().lower(),)).fetchone()
        s = request.app.state.settings
        enabled = row and (s.admin_password if row["role"] == "admin" else s.demo_password)
        if not enabled or not verify_password(body.password, row["password_hash"]):
            raise ApiError(401, "INVALID_CREDENTIALS", "Email or password is incorrect.")
        return {"id": row["id"], "role": row["role"],
                "token": issue_token(row["id"], row["role"], request.app.state.settings)}

    @app.post("/api/eval/actors", tags=["Evaluation"], response_model=EvalResponse)
    def eval_actors(body: EvalActors, request: Request):
        s, db = request.app.state.settings, request.app.state.db
        if not s.eval_enabled:
            raise ApiError(404, "NOT_FOUND", "Evaluation hooks are disabled.")
        result = {"riders": [], "restaurants": [], "customers": []}
        near = body.near
        with db.transaction() as conn:
            now = time.time()
            for role, count in (("rider", body.riders), ("restaurant", body.restaurants), ("customer", body.customers)):
                for i in range(count):
                    actor_id = new_id()
                    capacity = body.rider_capacity if role == "rider" else 0
                    # Restaurants start at the supplied location; customer dropoffs
                    # default to a nearby point. Evaluator can override with coordinates.
                    lat = max(-90, min(90, near.lat + (0.01 if role == "customer" else 0)))
                    lng = near.lng
                    conn.execute("INSERT INTO actors(id,role,capacity,lat,lng) VALUES(?,?,?,?,?)",
                                 (actor_id, role, capacity, lat, lng))
                    if role == "rider":
                        upsert_location(conn, actor_id, near.lat, near.lng, now)
                    info = {"id": actor_id, "token": issue_token(actor_id, role, s)}
                    if role == "rider":
                        info["capacity"] = capacity
                    result[role + "s"].append(info)
        request.app.state.worker.wake()
        return result

    @app.post("/api/orders", status_code=201, tags=["Orders"], response_model=OrderResponse,
              responses={200: {"model": OrderResponse, "description": "Idempotent replay"}})
    def post_order(body: OrderCreate, actor: Auth, request: Request, response: Response,
                   idempotency_key: Annotated[str, Header(alias="Idempotency-Key")]):
        order, replay = create_order(request.app.state.db, actor, body, idempotency_key)
        if replay:
            response.status_code = 200
            response.headers["Idempotent-Replay"] = "true"
        return order

    @app.get("/api/orders/{id}", tags=["Orders"], response_model=OrderResponse)
    def read_order(id: str, actor: Auth, request: Request):
        return get_order(request.app.state.db, actor, id)

    @app.post("/api/orders/{id}/status", tags=["Orders"], response_model=OrderResponse)
    def set_status(id: str, body: StatusUpdate, actor: Auth, request: Request):
        result = update_status(request.app.state.db, actor, id, body.status)
        request.app.state.worker.wake()
        return result

    @app.post("/api/riders/{id}/location", tags=["Riders"])
    def rider_location(id: str, body: RiderPing, actor: Auth, request: Request):
        check_rider(actor, id)
        db = request.app.state.db
        with db.transaction() as conn:
            if not conn.execute("SELECT 1 FROM actors WHERE id=? AND role='rider'", (id,)).fetchone():
                raise ApiError(404, "RIDER_NOT_FOUND", "Rider does not exist.")
            now = time.time()
            upsert_location(conn, id, body.lat, body.lng, now)
        # No queue scan or allocation in the request; the worker polls independently.
        return {"rider_id": id, "lat": body.lat, "lng": body.lng, "online": True, "last_seen": now}

    @app.get("/api/riders/{id}/offers", tags=["Riders"], response_model=OffersResponse)
    def get_offers(id: str, actor: Auth, request: Request):
        return list_offers(request.app.state.db, actor, id)

    @app.post("/api/riders/{id}/offers/{offerId}/accept", tags=["Riders"], response_model=OrderResponse)
    def accept(id: str, offerId: str, actor: Auth, request: Request):
        result = accept_offer(request.app.state.db, request.app.state.settings, actor, id, offerId)
        request.app.state.worker.wake()
        return result

    @app.post("/api/payments/webhook", tags=["Payments"], openapi_extra={
        "requestBody": {"required": True, "content": {"application/json": {"schema": {
            "type": "object", "required": ["id", "type", "data"],
            "properties": {"id": {"type": "string"}, "type": {"type": "string", "enum": ["payment.succeeded"]},
                           "data": {"type": "object", "required": ["order_id", "amount"],
                                    "properties": {"order_id": {"type": "string"}, "amount": {"type": "number"}}}}}}}}}
    )
    async def payment_webhook(request: Request, signature: Annotated[str | None, Header(alias="X-Signature")] = None):
        raw = await request.body()
        if len(raw) > 65_536:
            raise ApiError(413, "PAYLOAD_TOO_LARGE", "Webhook payload exceeds limit.")
        return await asyncio.to_thread(process_webhook, request.app.state.db, request.app.state.settings, signature, raw)

    @app.get("/api/orders/{id}/track", tags=["Tracking"], response_class=StreamingResponse,
             responses={200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}}})
    async def track(id: str, actor: Auth, request: Request):
        db, s = request.app.state.db, request.app.state.settings
        first = await asyncio.to_thread(tracking_snapshot, db, actor, id, s)
        async def stream():
            snapshot, previous, last_send = first, None, time.monotonic()
            while not await request.is_disconnected():
                fingerprint = json.dumps({k: v for k, v in snapshot.items() if k != "timestamp"}, sort_keys=True)
                if fingerprint != previous:
                    yield "data: " + json.dumps(snapshot, separators=(",", ":")) + "\n\n"
                    previous, last_send = fingerprint, time.monotonic()
                elif time.monotonic() - last_send >= 15:
                    yield ": heartbeat\n\n"
                    last_send = time.monotonic()
                if snapshot["status"] in {"DELIVERED", "CANCELLED"}:
                    return
                await asyncio.sleep(s.sse_poll_seconds)
                snapshot = await asyncio.to_thread(tracking_snapshot, db, actor, id, s)
        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})

    @app.post("/api/support/ask", tags=["Support"])
    def support(body: SupportQuestion, actor: Auth, request: Request):
        return ask_support(request.app.state.db, request.app.state.settings, actor, body)

    @app.get("/api/support/ops/delays", tags=["Support"])
    def delays(actor: Auth, request: Request, limit: int = Query(100, ge=1, le=500)):
        return ops_delay_report(request.app.state.db, request.app.state.settings, actor, limit)

    return app


app = create_app()
