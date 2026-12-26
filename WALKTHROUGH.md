# Tomato Live — 20-minute interview preparation

Do not memorize answers without understanding the code. Open each file next to this guide and trace a real request. The most valuable preparation is running `python scripts/quick_demo.py`, studying `app/dispatch.py`, and then explaining why the transaction guarantees hold.

## 1-minute intro

"I built Tomato Live, a backend for food-order dispatch. FastAPI exposes authenticated APIs for orders, rider pings and payments. When a restaurant marks a paid order READY, the API writes a persistent queue job and replies immediately. A separate worker uses a spatial index and Haversine distance to offer it to the closest online rider with capacity. Accepting an offer is one guarded SQL transaction, which prevents duplicate assignment and over-capacity. Customers receive SSE updates with a distance-based ETA, and support uses authorized real-data tools to answer order questions. I verified the core paths with integration tests and a 300-order, 100-rider local simulator. I used AI to assist implementation and reviewed the design and tests."

Say the last sentence only after actually doing your own review.

## Code walkthrough order (20 minutes)

| Minutes | Files | What to show |
|---|---|---|
| 0–2 | README, ARCHITECTURE | Problem, stack, diagram, local measured results |
| 2–5 | main.py, schemas.py, auth.py | HTTP routes, Pydantic, JWT roles, read/write ownership |
| 5–8 | orders.py, payments.py | State machine, idempotency, verified payment before acceptance |
| 8–13 | db.py, dispatch.py, geo.py | Writer lock, reservation, guarded assignment, timeout, offline |
| 13–16 | orders.py, main.py | SSE stream + Haversine ETA, browser fetch auth |
| 16–18 | support.py | Tool names, same snapshot, model chooses only tool, grounded template |
| 18–20 | tests/, scripts/, Dockerfile | Tests, load measurements, limitations and deployment |

## Critical questions

### How do you prevent double assignment?

**Answer:** I use a database transaction with `BEGIN IMMEDIATE`. That obtains SQLite's writer lock before I check current order status, rider capacity and offer expiry. Only one writer can mutate these records at a time. The guarded order update requires status READY and rider_id IS NULL. A second concurrent accept either returns the same accepted assignment for a retry or fails. Partial unique indexes also enforce one pending and one accepted offer per order. The queue and offer state changes commit with the assignment.

Open `app/db.py` and show `Database.transaction`, then `app/dispatch.py` at `accept_offer`. Point out the capacity check and conditional update. If asked whether the lock is in-memory: no, it is a SQLite database writer lock, which serializes processes using the same file.

### Can a rider take three orders if capacity is two?

The worker counts assigned active orders **and** unexpired pending offers. It won't reserve a third. Acceptance counts assigned READY/PICKED_UP orders again while holding the write lock. Delivered/cancelled orders are excluded from active load. The integration test `test_capacity_two_reserves_and_releases` proves two concurrent accepts work and a third becomes available only after completing a delivery.

### What happens if a rider accepts after 30 seconds?

The server compares `expires_at` to the current clock **after acquiring the transaction lock**. At or after the deadline, reject with 409 OFFER_EXPIRED. The worker's persistent due job expires the current offer and tries the next closest available rider not previously offered. Even if the worker's timeout handling is slightly late, a late accept cannot succeed.

### How does rider location ingestion scale?

Pings are UPSERTs of one indexed row per rider. For 100 riders, every five seconds equals 20 updates per second. I do not store a new historical row per ping. The R*Tree bounding-box query narrows neighbors, Haversine computes exact distance, and the query excludes riders without a heartbeat in 60 seconds. A production deployment with very high write rates would move the location store to Redis GEO and freshness TTL or PostGIS and move orders to PostgreSQL. The current SQLite design is one-region/one-volume and is not horizontally scalable as-is.

### Why use an async worker instead of HTTP background tasks?

If dispatch is done inside a request, it increases request latency, and an in-memory job can disappear during restart. Here READY and the queue row commit together, the API returns, and the independent thread polls persisted due work. On restart the worker resumes from the same DB. The thread isn't tied to the client connection.

### What happens when a rider has no location or goes offline?

The test fixture seeds positions, and real pings update their timestamp. After 60 seconds without pings, the nearest query and accept logic exclude the rider. The tracking event still reports the last known point as offline and ETA becomes null. An assigned offline rider remains assigned (ops can classify the delay; we do not silently double-dispatch it).

### How does idempotency work?

Client sends a unique Idempotency-Key. The DB has a unique (customer_id, key) constraint and stores a request hash. Same key and same normalized payload returns same order. Same key with different payload returns 409. Concurrent creation requests serialize, so only one order is inserted.

### How is a webhook authenticated?

Compute HMAC-SHA256 of timestamp + dot + exact raw body with the shared secret. Compare digests in constant time. Reject missing, malformed, forged or more than 300 seconds old/future signatures. Within the payment DB transaction, ensure the provider event ID hasn't been processed, amount equals order total and order is PLACED. Unique success per order prevents a second payment. Mark paid and log event atomically. Only then can a restaurant accept.

### Why is payment not the same as order ACCEPTED?

Payment.success verifies funding; restaurant acceptance confirms the kitchen has accepted the order. Separate concepts. Restaurant cannot change status from PLACED to ACCEPTED until paid, but payment alone does not claim that the restaurant accepted.

### Why SSE instead of WebSocket?

Tracking is one-way server-to-customer. SSE is simple text over an HTTP connection; no bidirectional protocol needed. Initial snapshot plus changes and heartbeat. Client uses Authorization header (fetch or curl). If you need a two-way rider messaging system, WebSockets could fit better. SSE reconnect returns a fresh snapshot.

### How does ETA change?

Compute Haversine distance from live rider position to pickup + dropoff when READY, or rider to dropoff when PICKED_UP. Multiply by 1.25 to approximate road detour and divide by assumed 22 km/h; add 90 seconds for pickup when needed. This is not traffic data, so ETA is an estimate. Unknown/offline ETA is null; delivered is zero.

### What makes AI support grounded?

A question is routed to an explicit read-only tool. The optional model may pick a tool but cannot select another user's order or generate unsupported facts. The server authenticates access, binds the order ID, executes allowlisted `get_order_status` and `classify_delay_reason` using one snapshot, then renders factual status/ETA/reason text. Local intent routing handles the required questions without API credentials. If a model is configured it can use actual function calling; external model was not live-tested during development. No traffic or restaurant incidents are invented.

### Explain delay classification.

Codes such as WAITING_PAYMENT, WAITING_RESTAURANT_ACCEPTANCE, RESTAURANT_PREPARATION, WAITING_FOR_RIDER, RIDER_OFFLINE, RIDER_TO_PICKUP, IN_TRANSIT, DELIVERED and CANCELLED describe the recorded stage. Thresholds (30 seconds ready without an assigned rider, 15 minutes preparation, 10 minutes pickup, 30 minutes in transit, etc.) flag likely delay for ops. No promise of SLA or unsupported cause.

### Why are you using SQLite and not Redis/PostgreSQL?

The problem allows a similar efficient spatial store. R*Tree is an index built into SQLite; WAL allows concurrent readers and the one-writer lock is straightforward to reason about. Persistent SQL queue lets the status transition and enqueue be atomic. With the deadline and evaluator load this was a practical, locally tested design. For multiple replicas or production peaks I would migrate order transactions to PostgreSQL, location writes to Redis GEO/PostGIS, and queue/pub-sub to a durable distributed service.

### How do you know the code really works?

Show `python -m unittest discover -v`, `scripts/quick_demo.py`, and `STRESS_RESULTS.json`. Mention specific coverage:
- concurrent order creation with same key;
- concurrent identical signed webhook;
- parallel dispatch workers and repeated accepts;
- two distinct simultaneous accepts at capacity;
- 30-second expiry logic tested with injected short timeout;
- offline exclusion, cancellation and queue restart;
- real HTTP SSE event after rider location update;
- rate limit, authorization and grounded support.

Local simulator travel is compressed for testing, not a real-world ETA benchmark. Public host needs a separate smoke and load test.

## Small exercises before the walkthrough

1. Explain every condition in the SQL `UPDATE orders ... rider_id IS NULL` query.
2. Temporarily change offer expiry in a local test to 2 seconds, observe 409 for a late accept, then restore it.
3. In Swagger create two customers. Create an order with one token and try reading the order with the other; explain the 403.
4. Sign one payment in the demo, then try with a wrong secret and replay the same event; predict the responses.
5. Read a tracking event before pickup, send a new location ping, see ETA change, then mark delivered.
6. Explain why using a Python lock only would be insufficient for multiple processes.
7. Find the relevant columns and indexes in `app/db.py`. Explain why an index on job due_at avoids scanning all future jobs.
8. Explain limitations honestly: unverified host, fixed ETA speed, single writer, evaluation-only public fixture hook, optional external planner untested with real provider, no optimized batching/surge.

## Submission text (three lines, below 600 characters)

Built a FastAPI backend with JWT role/ownership checks, idempotent payment-gated orders, and a durable asynchronous dispatch worker that uses atomic SQL transactions to prevent double assignment.
An R*Tree location index supports nearest online riders, 30-second offers, capacity limits, live SSE tracking and updating ETA.
Includes grounded support tools, delay classification, race-condition tests, a 100-rider simulator, and Docker deployment configuration.
