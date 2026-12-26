# Tomato Live

A single-city food-order dispatch and live-tracking backend for the AI Open Round 2 Software Engineer (Backend) build. It uses FastAPI, a transactional SQLite WAL database with an R*Tree spatial index, a persistent SQL dispatch queue and an independent worker thread, JWT, server-sent events (SSE), HMAC webhooks and grounded support tools.

**API documentation:** `/docs` (Swagger UI), `/redoc`, `/openapi.json`.  
**Health:** `/health`.  
The backend is the product; no frontend is required.

## Feature status

| Requirement | Implementation / evidence |
|---|---|
| M1 | JWT HS256, customer/restaurant/rider/admin, ownership, Pydantic validation, error envelope; optional demo login |
| M2 | State machine, cancellation policy, per-customer unique idempotency key + request hash |
| M3 | One latest position per rider; R*Tree indexed bounding box + Haversine radius; offline after 60 seconds |
| M4 | Durable SQL queue; independent worker; 30-second offers, nearest available rider, atomic assignment and capacity reservations |
| M5 | Authenticated SSE snapshots, location/status changes, updated ETA, idle heartbeat |
| M6 | Raw-body HMAC-SHA256, timestamp window, event ID uniqueness, order amount check, payment before acceptance |
| M7 | Authorized order/ETA tool and delay-classifier tool, factual template answer; optional compatible LLM tool planner; no external model required for the local router |
| G1 | Integration tests for races, replay, ownership, expiry, capacity, recovery and HTTP SSE |
| G2 | Async simulator: default 200 orders, 100 riders, 5-second moving pings; stress mode 300 orders |
| Bonus | Per-identity rate limiter (fixed 60-second window); 2-order capacity works, but optimized route batching and surge are not implemented |

See [VALIDATION.md](VALIDATION.md) and [STRESS_RESULTS.json](STRESS_RESULTS.json) for measured local test results, [ARCHITECTURE.md](ARCHITECTURE.md) for design and trade-offs, [WALKTHROUGH.md](WALKTHROUGH.md) to prepare for the interview, and [AI_USAGE.md](AI_USAGE.md) for assistance disclosure.

**Verification scope:** local tests run against Python/FastAPI/SQLite. A hosting provider must be configured and the public URL re-tested before submission. Stress-test deliveries intentionally use compressed simulated travel time; measured assignment times are local, not guarantees for real couriers.

## Quick start (Windows PowerShell)

Python 3.12+ recommended (use a current version with SQLite R*Tree enabled).

```powershell
cd tomato-live
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

$env:JWT_SECRET = (.\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_hex(32))")
$env:PAYMENT_WEBHOOK_SECRET = Read-Host "Enter the mock payment webhook secret from the competition brief"
$env:ENABLE_EVAL = "true"
$env:DATABASE_PATH = "./data/tomato.db"
# Optional login credentials. Use unique values, especially for the admin:
$env:DEMO_PASSWORD = "local-demo-only"
$env:ADMIN_PASSWORD = (.\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_hex(24))")
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open http://127.0.0.1:8000/docs and http://127.0.0.1:8000/health.

In a second PowerShell terminal, set the same webhook secret before running the demo or simulator:

```powershell
cd tomato-live
$env:PAYMENT_WEBHOOK_SECRET = Read-Host "Same mock webhook secret"
.\.venv\Scripts\python.exe scripts/quick_demo.py
.\.venv\Scripts\python.exe scripts/simulator.py --orders 200 --riders 100
.\.venv\Scripts\python.exe -m unittest discover -v
```

## macOS / Linux

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export JWT_SECRET="$(python -c 'import secrets; print(secrets.token_hex(32))')"
read -rs -p 'Mock webhook secret: ' PAYMENT_WEBHOOK_SECRET; echo
export PAYMENT_WEBHOOK_SECRET
export ENABLE_EVAL=true DATABASE_PATH=./data/tomato.db
export DEMO_PASSWORD=local-demo-only
export ADMIN_PASSWORD="$(python -c 'import secrets; print(secrets.token_hex(24))')"
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Docker alternative: copy `.env.example` to `.env`, replace placeholders with real development values and run `docker compose up --build -d`. The named volume preserves the DB. The application deliberately does not read a `.env` on its own: export variables for direct Uvicorn or use Compose's `env_file`.

## Test logins and evaluation fixtures

With `DEMO_PASSWORD=local-demo-only` in your **local** environment, all of these email/password logins work at `POST /api/auth/login`:

| Email | Role | Local demo password |
|---|---|---|
| customer@tomato.example | customer | local-demo-only |
| restaurant@tomato.example | restaurant | local-demo-only |
| rider@tomato.example | rider, capacity 2 | local-demo-only |
| admin@tomato.example | admin | value of separate ADMIN_PASSWORD env var |

The admin password is never public. Demo accounts only exist or can log in when the corresponding environment variable is configured. Use the real deployment's configured demo password when testing a public instance; do not publish admin credentials. The unauthenticated evaluation hook is intentionally enabled only via `ENABLE_EVAL=true`. It creates disposable actors and returns ready-to-use tokens; do not enable it on a real production service.

In Swagger, call the actor fixture endpoint. Copy a returned token and press **Authorize**; paste the JWT without the Bearer prefix. Change the token to match the actor performing each action.

```http
POST /api/eval/actors
Content-Type: application/json

{"riders":2,"restaurants":1,"customers":1,"near":{"lat":18.52,"lng":73.85},"rider_capacity":2}
```

Returns `{"riders":[{"id":"...","token":"...","capacity":2}],"restaurants":[{"id":"...","token":"..."}],"customers":[{"id":"...","token":"..."}]}`. Initial rider locations are seeded at `near`; pings replace them, and each goes offline after 60 seconds without a ping. Restaurants default to `near`, customers to a nearby point, but a create-order request can override both coordinates.

## API contract

Use `Authorization: Bearer <token>` unless noted.

| Method / path | Actor | Request or behavior |
|---|---|---|
| POST /api/eval/actors | no auth, flag gated | Exact fixture schema above |
| POST /api/auth/login | no auth | email, password |
| POST /api/orders | customer, admin | `Idempotency-Key` header and order body |
| POST /api/orders/:id/status | owning restaurant/rider/customer or admin according to transition | `{"status":"READY"}` |
| GET /api/orders/:id | authorized participant, admin | order JSON, including id, status, total |
| POST /api/riders/:id/location | rider self, admin | `{"lat":18.52,"lng":73.85}` |
| GET /api/riders/:id/offers | rider self, admin | `{"offers":[{"offer_id":"...","order_id":"..."}]}` |
| POST /api/riders/:id/offers/:offerId/accept | rider self, admin | no body; atomically accepts valid offer |
| GET /api/orders/:id/track | authorized participant, admin | SSE, default message event with JSON |
| POST /api/payments/webhook | mock provider, signed | raw JSON + X-Signature |
| POST /api/support/ask | authorized participant, admin | order_id, question |
| GET /api/support/ops/delays?limit=100 | admin | bounded delay-reason report |

Example order (customer token and header `Idempotency-Key: example-123`):
```json
{
  "restaurant_id": "RESTAURANT_ID",
  "total": 259.50,
  "pickup": {"lat": 18.52, "lng": 73.85},
  "dropoff": {"lat": 18.54, "lng": 73.87},
  "items": [{"name": "meal", "quantity": 1}]
}
```
`pickup` and `dropoff` may be omitted for fixture actors. Common coordinate aliases are also accepted: `pickup_location`, `delivery_location`, `restaurant_location`, `customer_location`, or flat `pickup_lat`/`pickup_lng`, `dropoff_lat`/`dropoff_lng`. Coordinates validated, total stored as integer minor units. Creation returns 201; same key + equivalent normalized request returns the existing order (200), and same key + changed request is 409.

### State machine and cancellation

```
PLACED -- payment succeeds + restaurant accepts --> ACCEPTED
ACCEPTED -- restaurant --> READY -- assigned rider --> PICKED_UP -- assigned rider --> DELIVERED
```

Payment only records a successful mock event; it does not automatically mark food accepted. Customer can cancel PLACED/ACCEPTED. Restaurant or admin may cancel PLACED/ACCEPTED/READY. No cancellation after pickup, no further transitions from terminal statuses. On cancellation the queue/pending offer is removed and assigned capacity is freed. Mock refunds are out of scope; paid cancellations retain their audit record. Repeat of an authorized, already-applied update returns the current order.

Errors always use this shape:
```json
{"error":{"code":"ILLEGAL_TRANSITION","message":"Cannot transition from PLACED to READY.","details":null}}
```
401 authentication, 403 role/ownership, 404 missing resource, 409 state/idempotency conflict, 422 validation, 429 rate limited.

### Signed payment mock

Header: `X-Signature: t=<unix_seconds>,v1=<hex_hmac>`.  
Compute HMAC-SHA256 using the configured provider secret over the exact raw bytes prefixed with `<timestamp>.`. Timestamp tolerance is ±300 seconds. Duplicate event IDs and repeated success for the same order are rejected with 409 without mutation. Forgery/stale signature is 401. Amount must match the order total exactly.

The evaluator's required mock secret must be set in the hosting dashboard to the **exact value from the brief**; never put a real secret in source code or repo history. The scripts below create correctly signed messages automatically.

### Live tracking (SSE)

```bash
curl -N -H "Authorization: Bearer CUSTOMER_JWT" https://YOUR_BASE_URL/api/orders/ORDER_ID/track
```

The first event is an immediate snapshot. A new JSON `data:` message is emitted when the persisted order/event or rider position/online state changes, typically within 0.5 seconds. A heartbeat comment is sent after 15 seconds without a change. Stream closes after DELIVERED/CANCELLED or disconnect; reconnect returns a fresh snapshot. SSE polling coalesces rapid updates (not a guaranteed history stream). For browser clients, use fetch streaming with an Authorization header rather than native EventSource, which cannot set custom headers.

Example:
```json
{"type":"tracking","order_id":"ORDER_ID","status":"READY","rider_id":"RIDER_ID","rider_location":{"lat":18.52,"lng":73.85,"last_seen":1798000000,"online":true},"rider_online":true,"eta_seconds":270,"eta_minutes":4.5}
```

ETA uses Haversine distance × 1.25 estimated road multiplier, 22 km/h assumed city speed and 90 seconds pickup handling if still READY. Unknown/unassigned/offline ETA is null; delivered is 0. No paid map engine or traffic data is claimed.

### Grounded support

```json
{"order_id":"ORDER_ID","question":"Why is my order late?"}
```
The system resolves the order using authenticated ownership, then calls two read-only tools: `get_order_status` and `classify_delay_reason`. It returns status, ETA, delay code, tool names and a factual answer composed from the same database snapshot. It does not invent traffic, driver behavior or restaurant incidents. Thresholds classify **possible stage delay** for ops, not a guaranteed delivery SLA.

Local intent selection works without an external LLM. To enable an actual model tool-selection request, set:
- `SUPPORT_MODEL_URL`: HTTPS compatible chat-completions endpoint.
- `SUPPORT_MODEL_TOKEN`: provider API token in private hosting environment variables.
- `SUPPORT_MODEL`: model name supporting tools.

The optional model sees the support question and zero-argument read-only tool schemas, not JWTs or order records. The server binds the authorized order ID, only accepts these two tool names, runs the tool and uses deterministic answer rendering. On provider failure the local router handles both required questions. The real external provider has not been configured/tested; a mocked model tool response is covered by automated tests.

## Testing and simulator

```bash
python -m unittest discover -v
python scripts/quick_demo.py --url http://127.0.0.1:8000
python scripts/simulator.py --url http://127.0.0.1:8000 --orders 200 --riders 100
python scripts/simulator.py --url http://127.0.0.1:8000 --orders 300 --riders 100 --duration 120 --report stress.json
```

Set the same `PAYMENT_WEBHOOK_SECRET` in the simulator terminal. The test suite uses a temporary database and test-only credentials, not your live one. The simulator actually creates fixtures, makes requests, signs webhooks, sends moving pings, handles offers, accepts and advances each order to delivered. It prints p50/p95 assignment latency, count assigned/delivered, double assignment/capacity checks and errors. The database transaction integration tests separately exercise parallel writers and distinct accepts at capacity.

## Deployment

### Railway (one always-on service, persistent volume)

1. Publish all repository files (including hidden config files) to a **new public GitHub repo**. Confirm no `.env`, DB data, secrets or local caches are tracked.
2. In Railway, create a project from that GitHub repository. Set its root to the project root containing `Dockerfile`; Railway detects it. The included `railway.toml` provides deployment configuration.
3. Attach one persistent volume at `/app/data`. Set `DATABASE_PATH=/app/data/tomato.db`. Use one replica, not a multi-replica local-volume setup.
4. Set variables privately: `JWT_SECRET` (random 32+ chars), `PAYMENT_WEBHOOK_SECRET` (required evaluation secret from the brief), `ENABLE_EVAL=true`, suitable `DEMO_PASSWORD` (optional), a separate `ADMIN_PASSWORD` (optional), `DISPATCH_RADIUS_KM=10`. The server listens to Railway's injected PORT. Enable optional support model only if you have credentials.
5. Confirm the service uses a plan and settings that will keep it running **through 31 January** (disable sleep/serverless mode; verify credits/billing with the account owner before committing). Usage, costs and uptime depend on the hosting plan. Avoid free sleeping tiers if they cannot meet the competition's always-available requirement.
6. Generate a public HTTPS domain in service networking. Open the resulting `/health` and `/docs` without login and run `quick_demo.py --url https://YOUR_DOMAIN` (local simulator uses the same private webhook secret). Run the load test against a clean evaluation environment if allowed.
7. Submit the **base HTTPS URL**, not a local address. Confirm GitHub is public and the repo creation date meets the brief.

Official docs: [Dockerfile](https://docs.railway.com/builds/dockerfiles), [GitHub service source](https://docs.railway.com/services), [persistent volumes](https://docs.railway.com/volumes), [healthcheck configuration](https://docs.railway.com/deployments/healthchecks).

### Other container hosting

A Docker-capable host that supports an always-running HTTP process and persistent local disk works. Mount a writable volume at `/app/data`, expose PORT, configure secrets in the host, and set health path `/health`. Do not deploy on a request-only/serverless function product: the independent dispatch thread and SSE depend on process lifetime.

## Environment reference

See `.env.example`. The webhook and JWT values are mandatory. `ENABLE_EVAL` defaults false. The 30-second offer/60-second offline settings are fixed at the required values in normal deployment. Tests inject a shorter offer timeout to test expiry quickly. Rate limit defaults to 1,800 requests/minute per token or unauthenticated IP (30/minute on login); set 0 to turn it off. Only evaluation data should be used when eval mode is enabled.

## Submission summary (3 lines)

Built a FastAPI order backend with JWT roles, a payment-gated state machine and durable asynchronous rider dispatch protected by atomic SQL transactions.
Indexed rider locations power nearest-rider offers, expiry/reassignment, capacity checks, SSE tracking and distance-based ETA.
Grounded read-only support tools, race tests, a moving-rider simulator, and Docker deployment configuration are included.

## Before submission

- [ ] New public GitHub repository created after the round unlocked.
- [ ] `README.md`, `ARCHITECTURE.md`, `.env.example`, `AI_USAGE.md`, tests and simulator present.
- [ ] No real secrets, auth tokens, or generated DB files committed.
- [ ] Live link `/health` and `/docs` work with no login from a separate browser.
- [ ] Evaluation hook enabled; exact mock payment secret configured; real API smoke test passes.
- [ ] Hosting remains available until deadline specified in the brief.
- [ ] Review and understand source and accurately disclose AI help before certifying authorship.
