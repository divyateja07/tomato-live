#!/usr/bin/env python3
"""Drive the same public endpoints evaluators use; no database shortcuts.

Default: 200 orders, 100 riders, 5-second location pings. Rider tasks accept,
pick up and deliver quickly (simulated time); use --orders 300 for stress.
"""
import argparse
import asyncio
from collections import Counter
import hashlib
import hmac
import json
import os
import random
import time
import uuid
import httpx


def auth(actor):
    return {"Authorization": "Bearer " + actor["token"]}


def make_payment(order, secret):
    raw = json.dumps({"id": str(uuid.uuid4()), "type": "payment.succeeded",
                      "data": {"order_id": order["id"], "amount": order["total"]}},
                     separators=(",", ":")).encode()
    ts = str(int(time.time()))
    digest = hmac.new(secret.encode(), ts.encode()+b"."+raw, hashlib.sha256).hexdigest()
    return raw, {"X-Signature": f"t={ts},v1={digest}", "Content-Type": "application/json"}


def pct(values, p):
    if not values:
        return None
    return round(sorted(values)[min(len(values)-1, int(len(values)*p))], 3)


async def run(args):
    secret = os.getenv("PAYMENT_WEBHOOK_SECRET")
    if not secret:
        raise SystemExit("Set PAYMENT_WEBHOOK_SECRET in your shell.")
    random.seed(42)
    start = time.monotonic()
    near = {"lat": 18.52, "lng": 73.85}
    metrics = {"created": set(), "ready": {}, "assigned": {}, "delivered": set(),
               "active": Counter(), "max_active": Counter(), "errors": [], "duplicate": 0, "capacity": 0,
               "pings": 0, "assignment_latency": []}
    stop = asyncio.Event()
    sem = asyncio.Semaphore(args.concurrency)
    async with httpx.AsyncClient(base_url=args.url.rstrip("/"), timeout=20, trust_env=False,
                                 limits=httpx.Limits(max_connections=100, max_keepalive_connections=30)) as client:
        response = await client.post("/api/eval/actors", json={"riders": args.riders, "restaurants": 5,
                                    "customers": min(args.orders, 100), "near": near, "rider_capacity": 2})
        response.raise_for_status()
        actors = response.json()

        async def call(method, route, actor=None, **kwargs):
            headers = kwargs.pop("headers", {})
            if actor:
                headers = {**headers, **auth(actor)}
            async with sem:
                reply = await client.request(method, route, headers=headers, **kwargs)
            reply.raise_for_status()
            return reply.json()

        async def create(i):
            customer = actors["customers"][i % len(actors["customers"])]
            restaurant = actors["restaurants"][i % len(actors["restaurants"])]
            try:
                payload = {"restaurant_id": restaurant["id"], "total": 100 + i % 200,
                           "pickup": {"lat": near["lat"] + random.uniform(-.003,.003), "lng": near["lng"] + random.uniform(-.003,.003)},
                           "dropoff": {"lat": near["lat"] + random.uniform(-.015,.015), "lng": near["lng"] + random.uniform(-.015,.015)}}
                order = await call("POST","/api/orders",customer, json=payload,
                                   headers={"Idempotency-Key":f"sim-{uuid.uuid4()}"})
                oid = order["id"]
                metrics["created"].add(oid)
                raw, headers = make_payment(order, secret)
                await call("POST","/api/payments/webhook",content=raw,headers=headers)
                await call("POST",f"/api/orders/{oid}/status",restaurant,json={"status":"ACCEPTED"})
                # Record before request completes: avoids a race if an offer is accepted immediately.
                metrics["ready"][oid] = time.monotonic()
                await call("POST",f"/api/orders/{oid}/status",restaurant,json={"status":"READY"})
            except Exception as exc:
                metrics["errors"].append(f"create {i}: {type(exc).__name__}: {str(exc)[:180]}")

        async def move(rider, index):
            lat, lng = near["lat"] + random.uniform(-.006,.006), near["lng"] + random.uniform(-.006,.006)
            await asyncio.sleep((index % 20) * .03)
            while not stop.is_set():
                try:
                    lat += random.uniform(-.00015,.00015)
                    lng += random.uniform(-.00015,.00015)
                    await call("POST",f"/api/riders/{rider['id']}/location",rider,json={"lat":lat,"lng":lng})
                    metrics["pings"] += 1
                except Exception as exc:
                    metrics["errors"].append(f"ping: {type(exc).__name__}: {str(exc)[:150]}")
                try:
                    await asyncio.wait_for(stop.wait(),timeout=5)
                except asyncio.TimeoutError:
                    pass

        async def rider_loop(rider, index):
            rid = rider["id"]
            await asyncio.sleep((index % 30) * .025)
            while not stop.is_set():
                try:
                    offered = await call("GET",f"/api/riders/{rid}/offers",rider)
                    for offer in offered["offers"]:
                        try:
                            order = await call("POST",f"/api/riders/{rid}/offers/{offer['offer_id']}/accept",rider)
                        except httpx.HTTPStatusError as exc:
                            if exc.response.status_code == 409:
                                continue  # Expiry is an expected race, not double assignment.
                            raise
                        oid = order["id"]
                        previous = metrics["assigned"].get(oid)
                        if previous is not None and previous != rid:
                            metrics["duplicate"] += 1
                        if previous is None:
                            metrics["assigned"][oid] = rid
                            if oid in metrics["ready"]:
                                metrics["assignment_latency"].append(time.monotonic()-metrics["ready"][oid])
                            metrics["active"][rid] += 1
                            metrics["max_active"][rid] = max(metrics["max_active"][rid],metrics["active"][rid])
                            if metrics["active"][rid] > rider["capacity"]:
                                metrics["capacity"] += 1
                        await call("POST",f"/api/orders/{oid}/status",rider,json={"status":"PICKED_UP"})
                        # Small simulated travel time. Real rider movement is handled separately.
                        await asyncio.sleep(.15)
                        await call("POST",f"/api/orders/{oid}/status",rider,json={"status":"DELIVERED"})
                        if oid not in metrics["delivered"]:
                            metrics["delivered"].add(oid)
                            metrics["active"][rid] -= 1
                except Exception as exc:
                    metrics["errors"].append(f"rider: {type(exc).__name__}: {str(exc)[:160]}")
                try:
                    await asyncio.wait_for(stop.wait(), timeout=.5)
                except asyncio.TimeoutError:
                    pass

        tasks = [asyncio.create_task(move(r,i)) for i,r in enumerate(actors["riders"])]
        tasks += [asyncio.create_task(rider_loop(r,i)) for i,r in enumerate(actors["riders"])]
        # Bounded client-side concurrency permits location traffic during order creation.
        await asyncio.gather(*(create(i) for i in range(args.orders)))
        while len(metrics["delivered"]) < args.orders and time.monotonic()-start < args.duration:
            await asyncio.sleep(.25)
        stop.set()
        await asyncio.gather(*tasks,return_exceptions=True)

    result = {"target_orders": args.orders, "riders": args.riders, "created": len(metrics["created"]),
              "assigned": len(metrics["assigned"]), "delivered": len(metrics["delivered"]), "location_pings": metrics["pings"],
              "double_assignments": metrics["duplicate"], "capacity_violations": metrics["capacity"],
              "assignment_p50_seconds": pct(metrics["assignment_latency"],.5),
              "assignment_p95_seconds": pct(metrics["assignment_latency"],.95),
              "elapsed_seconds": round(time.monotonic()-start,2), "error_count":len(metrics["errors"]),
              "sample_errors": metrics["errors"][:5]}
    print(json.dumps(result,indent=2))
    if args.report:
        with open(args.report,"w",encoding="utf-8") as handle:
            json.dump(result,handle,indent=2)
            handle.write("\n")
    success = (result["delivered"] == args.orders and result["elapsed_seconds"] <= args.duration
               and result["double_assignments"] == result["capacity_violations"] == result["error_count"] == 0)
    return 0 if success else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url",default="http://127.0.0.1:8000")
    parser.add_argument("--orders",type=int,default=200)
    parser.add_argument("--riders",type=int,default=100)
    parser.add_argument("--concurrency",type=int,default=32)
    parser.add_argument("--duration",type=int,default=120)
    parser.add_argument("--report")
    args = parser.parse_args()
    if min(args.orders,args.riders,args.concurrency,args.duration) < 1:
        parser.error("All numeric options must be positive.")
    raise SystemExit(asyncio.run(run(args)))
