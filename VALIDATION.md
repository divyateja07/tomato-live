# Local validation report — 26 December 2026

Commands executed on the final source:
- `python -m compileall -q app tests scripts`
- `python -m unittest discover -v`
- `python scripts/quick_demo.py --url http://127.0.0.1:8766`
- `python scripts/simulator.py --url http://127.0.0.1:8767 --orders 300 --riders 100 --duration 120 --report STRESS_RESULTS.json`
- SQLite database integrity / duplicate accepted-offer query / pending queue count.
- Generated OpenAPI 3.1 schema and checked all 10 required/evaluation paths.

## Automated test results

15 passed, 0 failed (5.165s in final run).

- Auth, role/ownership and optional admin login.
- Two distinct simultaneous accepts and capacity release.
- Concurrent signed webhook replay.
- Evaluation flag and uniform errors.
- Concurrent idempotent creation and conflicting replay.
- Illegal status and cancellation rules.
- Nearest offer expiry and next-rider reassignment.
- Online/offline location and refreshed ETA.
- Optional model tool selection via mocked response.
- Parallel workers and simultaneous offer accepts.
- Rate limiter.
- Persistent worker queue recovery.
- Grounded support.
- Invalid HMAC, stale signature, incorrect amount and payment replay.
- Real HTTP SSE delivery, moving rider, changing ETA and terminal status.

## Real HTTP demo

PASS: order creation, identical idempotent replay, blocked unpaid acceptance, signed payment, status READY, offer assignment, grounded support and SSE location/ETA update, final DELIVERED (ETA zero).

## Final clean stress run (STRESS_RESULTS.json)

| Metric | Measured |
|---|---:|
| Riders | 100 |
| Orders created / assigned / delivered | 300 / 300 / 300 |
| Rider location pings | 200 |
| Double assignments | 0 |
| Capacity violations | 0 |
| API errors | 0 |
| Assignment p50 | 3.019 seconds |
| Assignment p95 | 4.507 seconds |
| Run duration | 8.45 seconds |
| Database integrity | ok |
| Duplicate accepted offers in database | 0 |
| Pending jobs after completion | 0 |

Additional run (STRESS_WITH_IDLE_RIDER.json): simulator run after a single demo order in the same database, leaving an extra online fixture rider with no simulator offer-polling loop. All 300 target orders still completed within 35.1 seconds, with 700 pings, 0 double assignments, 0 capacity violations and 0 API errors. This scenario also exercises the regular 30-second offer expiration/retry behavior.

The simulator uses short, artificial delivery waits, not real-world travel estimates. It measures local HTTP API and dispatch behavior; these results do not establish production SLA or live-host performance. Unit/integration tests additionally cover capacity races.

## Environment and limitations

Python 3.12.16; FastAPI 0.141.1; Uvicorn 0.52.1; PyJWT 2.13.0; httpx 0.28.1; Pydantic 2.13.4; SQLite 3.55.0 (R*Tree available).
No Docker daemon was available to run the container build. The Python service was run directly through Uvicorn, and the Docker/Railway files have been authored but not live-deployed. No actual model provider token was configured; tool selection was verified with a mocked model and the real local intent planner. Public GitHub repo, live deployment, evaluator's private tests and January hosting uptime are not verified.
