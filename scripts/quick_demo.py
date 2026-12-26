#!/usr/bin/env python3
"""One order, from creation to delivery, including a real SSE event."""
import argparse
import json
import os
import time
import uuid
import httpx
from simulator import auth, make_payment


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    secret = os.getenv("PAYMENT_WEBHOOK_SECRET")
    if not secret:
        raise SystemExit("Set PAYMENT_WEBHOOK_SECRET before running.")
    with httpx.Client(base_url=args.url.rstrip("/"),timeout=15,trust_env=False) as c:
        def post(path, actor=None, **kw):
            headers = kw.pop("headers",{})
            return c.post(path,headers={**headers,**(auth(actor) if actor else {})},**kw).raise_for_status().json()
        actors = post("/api/eval/actors",json={"riders":1,"restaurants":1,"customers":1,
                    "near":{"lat":18.52,"lng":73.85},"rider_capacity":2})
        customer, restaurant, rider = actors["customers"][0], actors["restaurants"][0], actors["riders"][0]
        key, body = str(uuid.uuid4()), {"restaurant_id":restaurant["id"],"total":259}
        order = post("/api/orders",customer,headers={"Idempotency-Key":key},json=body)
        oid = order["id"]
        repeat = post("/api/orders",customer,headers={"Idempotency-Key":key},json=body)
        assert repeat["id"] == oid
        print("Created:",oid,"(duplicate returned same ID)")
        blocked = c.post(f"/api/orders/{oid}/status",headers=auth(restaurant),json={"status":"ACCEPTED"})
        assert blocked.status_code == 409
        print("Unpaid acceptance rejected:",blocked.json()["error"]["code"])
        raw, headers = make_payment(order,secret)
        post("/api/payments/webhook",content=raw,headers=headers)
        print("Signed payment applied.")
        for status in ["ACCEPTED","READY"]:
            post(f"/api/orders/{oid}/status",restaurant,json={"status":status})
            print("Status:",status)
        end = time.monotonic()+15
        offers = []
        while time.monotonic()<end:
            offers = c.get(f"/api/riders/{rider['id']}/offers",headers=auth(rider)).raise_for_status().json()["offers"]
            if offers:
                break
            time.sleep(.15)
        if not offers:
            raise RuntimeError("Dispatch did not offer the order within 15 seconds.")
        assigned = post(f"/api/riders/{rider['id']}/offers/{offers[0]['offer_id']}/accept",rider)
        print("Assigned rider:",assigned["rider_id"])
        support = post("/api/support/ask",customer,json={"order_id":oid,"question":"Where is my order?"})
        print("Support:",support["answer"],"tools:",support["tool_calls"])
        with c.stream("GET",f"/api/orders/{oid}/track",headers=auth(customer)) as stream:
            stream.raise_for_status()
            lines = stream.iter_lines()
            def event(predicate):
                for line in lines:
                    if line.startswith("data: "):
                        data = json.loads(line[6:])
                        if predicate(data):
                            return data
                raise RuntimeError("Stream ended early.")
            first = event(lambda e: bool(e["rider_location"]))
            print("SSE initial ETA:",first["eta_seconds"],"seconds.")
            post(f"/api/riders/{rider['id']}/location",rider,json={"lat":18.525,"lng":73.853})
            moved = event(lambda e:e["rider_location"] and e["rider_location"]["lat"]==18.525)
            print("SSE updated ETA:",moved["eta_seconds"],"seconds.")
            post(f"/api/orders/{oid}/status",rider,json={"status":"PICKED_UP"})
            post(f"/api/orders/{oid}/status",rider,json={"status":"DELIVERED"})
            terminal = event(lambda e:e["status"]=="DELIVERED")
            print("Final status:",terminal["status"],"ETA:",terminal["eta_seconds"])
        print("PASS: end-to-end demo")

if __name__ == "__main__":
    main()
