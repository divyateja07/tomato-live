"""Exercise real HTTP streaming; TestClient would buffer an infinite SSE response."""
import hashlib
import hmac
import json
import logging
import socket
import tempfile
import threading
import time
import unittest

import httpx
import uvicorn

from app.config import Settings
from app.main import create_app

logging.getLogger("httpx").setLevel(logging.WARNING)


class StreamingTest(unittest.TestCase):
    def test_live_updates_and_terminal_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(tmp+"/db", "x"*48, "test-sse-secret", eval_enabled=True,
                                worker_poll_seconds=.02, sse_poll_seconds=.05)
            server = uvicorn.Server(uvicorn.Config(create_app(settings), log_level="error", access_log=False))
            sock = socket.socket()
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
            thread.start()
            try:
                start = time.monotonic()
                while not server.started and time.monotonic()-start < 5:
                    time.sleep(.02)
                self.assertTrue(server.started)
                with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=5, trust_env=False) as client:
                    a = client.post("/api/eval/actors",json={"riders":1,"restaurants":1,"customers":1,
                                 "near":{"lat":18.52,"lng":73.85}}).raise_for_status().json()
                    c,r,d = a["customers"][0],a["restaurants"][0],a["riders"][0]
                    auth = lambda who: {"Authorization":"Bearer "+who["token"]}
                    o = client.post("/api/orders",json={"restaurant_id":r["id"],"total":200},
                                    headers={**auth(c),"Idempotency-Key":"sse-test"}).raise_for_status().json()
                    oid = o["id"]
                    raw = json.dumps({"id":"evt-sse","type":"payment.succeeded","data":{"order_id":oid,"amount":200}}).encode()
                    t = str(int(time.time()))
                    sig = hmac.new(settings.webhook_secret.encode(),t.encode()+b"."+raw,hashlib.sha256).hexdigest()
                    client.post("/api/payments/webhook",content=raw,headers={"X-Signature":f"t={t},v1={sig}"}).raise_for_status()
                    with client.stream("GET",f"/api/orders/{oid}/track",headers=auth(c)) as stream:
                        stream.raise_for_status()
                        self.assertIn("text/event-stream",stream.headers["content-type"])
                        lines = stream.iter_lines()
                        def next_event(predicate):
                            for line in lines:
                                if line.startswith("data: "):
                                    event = json.loads(line[6:])
                                    if predicate(event):
                                        return event
                            self.fail("Missing SSE update")
                        initial = next_event(lambda e:e["status"]=="PLACED")
                        self.assertIsNone(initial["eta_seconds"])
                        for status in ("ACCEPTED","READY"):
                            client.post(f"/api/orders/{oid}/status",json={"status":status},headers=auth(r)).raise_for_status()
                        for _ in range(100):
                            offers = client.get(f"/api/riders/{d['id']}/offers",headers=auth(d)).raise_for_status().json()["offers"]
                            if offers:
                                break
                            time.sleep(.02)
                        self.assertTrue(offers)
                        client.post(f"/api/riders/{d['id']}/offers/{offers[0]['offer_id']}/accept",headers=auth(d)).raise_for_status()
                        first = next_event(lambda e:e["rider_id"]==d["id"])
                        self.assertGreater(first["eta_seconds"],0)
                        client.post(f"/api/riders/{d['id']}/location",json={"lat":18.53,"lng":73.86},headers=auth(d)).raise_for_status()
                        moved = next_event(lambda e:e["rider_location"] and e["rider_location"]["lat"]==18.53)
                        self.assertNotEqual(first["eta_seconds"],moved["eta_seconds"])
                        for status in ("PICKED_UP","DELIVERED"):
                            client.post(f"/api/orders/{oid}/status",json={"status":status},headers=auth(d)).raise_for_status()
                        done = next_event(lambda e:e["status"]=="DELIVERED")
                        self.assertEqual(done["eta_seconds"],0)
            finally:
                server.should_exit = True
                thread.join(timeout=8)
                sock.close()
