# Architecture: Tomato Live

## System diagram

```mermaid
flowchart TD
    customer[Customer JWT] --> api[FastAPI / Orders]
    restaurant[Restaurant JWT] --> api
    rider[Rider JWT] --> api
    provider[Mock Payment Provider] --> pay[HMAC webhook]
    api -->|Order transaction| db[(SQLite WAL)]
    pay -->|Verified raw body: record event + mark paid| db
    rider -->|Location ping every 5 s| geo[Location Ingestion]
    geo -->|UPSERT latest location| db
    db --- spatial[R*Tree spatial index]
    api -->|READY + enqueue in same transaction| jobs[(dispatch_jobs)]
    jobs --> worker[Independent Dispatch Worker]
    worker -->|R*Tree + Haversine + capacity| db
    worker -->|Insert 30 s pending offer| db
    rider -->|Poll and accept offer| api
    api -->|BEGIN IMMEDIATE + guarded assign| db
    db --> sse[SSE Gateway + ETA]
    sse --> customer
    customer --> support[Support tool router]
    support -->|Authorized read-only tools| db
    support -. optional model tool selection .-> model[External LLM]
```

## Code map

| Module | Responsibility |
|---|---|
| `app/main.py` | FastAPI routes, error handlers, health, lifespan, SSE, eval fixtures, rate limiting |
| `app/config.py` | Environment settings, no mandatory secret defaults |
| `app/auth.py` | JWT issuance and verification, actor lookups, role checks, demo password hashing |
| `app/schemas.py` | Pydantic request validation and coordinate aliases |
| `app/db.py` | Schema, connection lifecycle, WAL and atomic write transaction context manager |
| `app/orders.py` | Order lifecycle, idempotency keys, ownership, audit events, tracking snapshot/ETA |
| `app/geo.py` | Coordinate UPSERT, spatial prefilter, Haversine and availability |
| `app/dispatch.py` | Durable queue consumption, offers, timeout/retries, accept transaction |
| `app/payments.py` | HMAC verification and exactly-once payment effect |
| `app/support.py` | Read-only support tools, delay taxonomy, optional model planner |
| `tests/` | Integration, concurrency and network SSE tests |
| `scripts/` | Quick demo and moving-rider simulator |
| `Dockerfile`, `railway.toml`, `compose.yaml` | Single-service deployment |

## Data model

```mermaid
erDiagram
    ACTORS ||--o{ ORDERS : places_or_handles
    ACTORS ||--o| RIDER_LOCATIONS : sends_latest
    RIDER_LOCATIONS ||--|| RIDER_GEO : indexed_by_RTree
    ORDERS ||--o{ OFFERS : receives
    ACTORS ||--o{ OFFERS : accepts
    ORDERS ||--o| DISPATCH_JOBS : queued
    ORDERS ||--o| PAYMENTS : payment
    ORDERS ||--o{ ORDER_EVENTS : audited
    ACTORS {
        text id PK
        text role
        int capacity
        real lat
        real lng
    }
    ORDERS {
        text id PK
        text customer_id FK
        text restaurant_id FK
        text rider_id FK
        text status
        int total_cents
        bool paid
        text idempotency_key
        text request_hash
        real ready_at
    }
    RIDER_LOCATIONS {
        int location_id PK
        text rider_id FK
        real lat
        real lng
        real last_seen
    }
    RIDER_GEO {
        int location_id PK
        real min_lat
        real max_lat
        real min_lng
        real max_lng
    }
    OFFERS {
        text id PK
        text order_id FK
        text rider_id FK
        text state
        real expires_at
    }
    DISPATCH_JOBS {
        text order_id PK
        real due_at
        int attempts
    }
    PAYMENTS {
        text event_id PK
        text order_id FK
        int amount_cents
        text event_type
    }
    ORDER_EVENTS {
        int event_id PK
        text order_id FK
        text kind
        text payload
        real created_at
    }
```

- `actors`: JWT subject refers to this row; role and rider capacity are controlled in DB.
- `orders`: the single assigned rider field is null until acceptance. Unique (customer_id, idempotency_key).
- `offers`: offer history. Partial unique index prevents more than one pending offer per order and more than one accepted offer per order.
- `dispatch_jobs`: one durable job per ready order, indexed by due_at. Reuses the job for timeout/retry. Deleting it occurs in the same transaction as assignment/cancellation.
- `rider_locations`: latest point + server receipt time. Spatial triggers maintain `rider_geo` atomically; no separate archive or unbounded point history.
- `payments`: unique provider event ID plus unique success per order.
- `order_events`: compact audit events for payment, status, offer and assignment (not every location ping).

Amounts are integer minor units; API accepts two-decimal currency units. Time values are Unix seconds. All identifiers generated as UUIDs, except intentionally named optional demo users.

## Core dispatch algorithm

```mermaid
sequenceDiagram
    participant R as Restaurant
    participant A as API
    participant D as Database/Queue
    participant W as Worker
    participant B as Rider
    R->>A: POST status READY
    A->>D: BEGIN IMMEDIATE; update READY; insert job; COMMIT
    A-->>R: READY response
    W->>D: Read due job, then BEGIN IMMEDIATE and re-read
    W->>D: Filter online riders within radius & free capacity
    W->>D: Insert PENDING offer; set due_at = expires_at; COMMIT
    B->>A: GET offers
    A-->>B: offer_id, order_id
    alt Before expiry and still eligible
      B->>A: POST accept
      A->>D: BEGIN IMMEDIATE; check deadline, owner, status, load
      A->>D: Assign guarded order row; accept offer; delete job; COMMIT
      A-->>B: Order with rider_id
    else Expired, rider did not accept
      W->>D: Mark offer EXPIRED; offer to next eligible rider; COMMIT
      B->>A: Late accept
      A-->>B: 409 OFFER_EXPIRED
    end
```

### Why no double assignment?

SQLite WAL supports concurrent readers but serializes writers. Every reservation, acceptance, cancellation, state mutation and payment uses `BEGIN IMMEDIATE`: acquire the writer lock **before** reading state or capacity. A second writer waits, then rechecks newly committed values. Inside that transaction, acceptance verifies:

1. Offer belongs to the authenticated rider, is PENDING and expires_at is strictly greater than current server time.
2. The order is READY and rider_id is NULL.
3. Rider is online (last_seen strictly less than 60 seconds ago) and assigned active order count is below capacity.
4. Guarded `UPDATE orders ... WHERE status='READY' AND rider_id IS NULL` affects exactly one row.
5. Change offer to ACCEPTED and delete job atomically.

Pending, unexpired offers count as reservations when finding available riders, so the worker cannot flood a capacity-two rider with a third live offer. Actual capacity is rechecked when accepted, because an HTTP offer is not itself an assignment. UNIQUE constraints are defense in depth. A repeat of the same accepted offer returns its existing assignment without changing counts.

If there is no available rider, the job stays queued and retries after 2 seconds. On expiry, try nearest eligible rider not previously offered that order; if all have been tried, retry the least recently offered eligible rider. The deadline is checked from the clock even if the worker has not yet marked the row expired. Expired reservations no longer count against capacity. Cancellation and delivery free slots (terminal orders excluded from active count).

### Async and crash recovery

HTTP READY commits only the status and a job: it never calls the dispatch algorithm directly. A lifespan background thread wakes on readiness and polls at 250 ms. After each due-job transaction it processes additional due jobs, up to a small batch before yielding. The polling loop probes the queue read-only first. Worker exceptions roll back and log, then retry. If the server dies after readiness or offer insertion, persistence preserves the relevant job and due time; the next worker resumes. No memory-only job can be lost between READY and queueing.

### Location ingest / nearest query

A rider sends lat/lng every five seconds. Validate coordinate ranges/finite numbers; set a server receipt timestamp and UPSERT the one latest point using an indexed unique rider_id. The R*Tree trigger replaces the spatial entry in the same transaction. Locate candidates using a bounding box indexed in the R*Tree, then use Haversine to find exact radius and distance, and filter online/capacity. The radius defaults to 10 km. At the poles/dateline a wider coarse longitude scan avoids incorrect exclusion; exact distance still filters.

Offline is a query predicate: last_seen <= now − 60 seconds is offline; no cleanup cron or separate flag that can go stale is required. Tracking also checks that predicate at every snapshot, so ETA becomes unavailable if pings stop.

## Reliability and security

- JWT: HS256, issuer/audience/expiry, signed role, actor existence rechecked, all accesses scoped by ownership. HS256 key provided by the deployment environment. Demo passwords use salted scrypt hashes.
- Idempotency: unique customer + key and a canonical input hash. Exact replay returns prior order; conflicting replay gets 409. Payment uses HMAC over raw bytes, constant-time digest compare, timestamp window and transactionally unique event ID.
- Authorization: no cross-customer support or tracking; restaurant can accept/ready its own orders; only assigned rider picks up/delivers; admin override still follows state machine.
- Input validation and JSON error envelope; optional public eval hook is a sandbox, not production authentication.
- Rate limit: process-local fixed window, token identity hashed, separate 30/min login bucket, bounded number of bucket entries. Not a distributed limit or complete abuse mitigation.
- SSE snapshots: per-order owner check, WAL consistent read of order and latest location, default SSE JSON messages, heartbeat, disconnect and terminal close. Polling at 0.5 s coalesces updates; a reconnect gets latest state rather than replay history.
- Payment model is intentionally mock, no actual charges/refunds; reject replays rather than charge twice.

## Design trade-offs and next scale stage

At 50,000 orders/day the *average* arrival rate is approximately 0.58 orders/s (peak may be much higher). The evaluator's target of 300 orders in 120 seconds is 2.5 orders/s average; 100 riders pinging each five seconds is 20 pings/s. Local stress measurements are in STRESS_RESULTS.json. The R*Tree avoids a full-city distance scan, and the fixed-size location table avoids accumulating 17,280 pings per rider per day. The local workload is much larger than average order arrivals, but actual peak patterns and disk/server capacity must be measured.

A single local-file database with one writable volume was chosen to make correctness and deployment feasible within the deadline and thoroughly test it without external infrastructure. SQLite's one writer limits cross-region, multi-replica or very high write throughput. It is **not** a claim that this single service can serve every real production peak. Use PostgreSQL with row locks and uniqueness constraints, PostGIS or Redis GEO with freshness keys, a Redis Streams / durable message broker or PostgreSQL outbox with SKIP LOCKED, and Redis pub/sub or event broker for a horizontally scalable production design. The transaction boundaries and service contracts can be preserved. Production would also need observability, backups, security hardening, provider payment/refunds, route traffic data and load testing with realistic city-wide concurrency.

Capacity-two allocation supports a rider holding two orders, but no optimization of the route or surge pricing is claimed. ETA uses fixed assumptions and is an estimate, not a map-routing service. Support reason labels describe recorded stages and configured thresholds, not inferred real-world causes. No LLM provider is required for deterministic local support, but the actual optional external model must be configured and smoke-tested for model-driven tool selection. The live host and public repo need to be verified separately from local code.
