import json, threading, unittest, urllib.error, urllib.request
from http.server import ThreadingHTTPServer
import app

KEY = "k" * 40

class FakeQuotes:
    def forward(self, method, args): return {"method": method, "args": args}
    def snapshot(self, codes): return [{"code": c, "last_price": 1.0} for c in codes]
    def kline(self, *a): return [{"args": list(a)}]

class ApiTest(unittest.TestCase):
    limit = 100
    def setUp(self):
        h = app.make_handler(app.load_keys("pc:" + KEY), FakeQuotes(), app.RateLimiter(self.limit))
        h.log_message = lambda *a: None
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), h)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
    def tearDown(self):
        self.srv.shutdown(); self.srv.server_close()
    def get(self, path, key=KEY, method="GET"):
        r = urllib.request.Request(f"http://127.0.0.1:{self.srv.server_port}{path}", method=method)
        if key: r.add_header("Authorization", "Bearer " + key)
        try:
            with urllib.request.urlopen(r, timeout=5) as x: return x.status, json.load(x)
        except urllib.error.HTTPError as e:
            with e: return e.code, e.read()
    def test_auth(self):
        self.assertEqual(self.get("/v1/quote?codes=US.AAPL", None)[0], 401)
        self.assertEqual(self.get("/v1/quote?codes=US.AAPL", "x" * 40)[0], 401)
        self.assertEqual(self.get("/healthz", None)[0], 200)
    def test_quote(self):
        s, b = self.get("/v1/quote?codes=hk.00700,US.BRK.B")
        self.assertEqual((s, [r["code"] for r in b["data"]]), (200, ["HK.00700", "US.BRK.B"]))
    def test_bad_input(self):
        for p in ("/v1/quote", "/v1/quote?codes=AAPL", "/v1/kline?code=US.AAPL&ktype=x",
                  "/v1/kline?code=US.AAPL&start=nope", "/v1/kline?code=US.AAPL&count=9999"):
            self.assertEqual(self.get(p)[0], 400, p)
    def test_kline(self):
        s, b = self.get("/v1/kline?code=US.AAPL&start=2026-12-01&end=2026-12-31&count=5")
        self.assertEqual(b["data"][0]["args"], ["US.AAPL", "K_DAY", "2026-12-01", "2026-12-31", 5])
    def test_no_other_surface(self):
        for p in ("/v1/order", "/v1/account", "/"): self.assertEqual(self.get(p)[0], 404, p)
        self.assertEqual(self.get("/v1/quote?codes=US.AAPL", method="POST")[0], 404)
        self.assertEqual(self.get("/v1/call", method="DELETE")[0], 501)
    def call(self, body, key=KEY):
        r = urllib.request.Request(f"http://127.0.0.1:{self.srv.server_port}/v1/call", method="POST",
                                   data=body if isinstance(body, bytes) else json.dumps(body).encode())
        r.add_header("Authorization", "Bearer " + key)
        try:
            with urllib.request.urlopen(r, timeout=5) as x: return x.status, json.load(x)
        except urllib.error.HTTPError as e:
            with e: return e.code, e.read()
    def test_call(self):
        s, b = self.call({"method": "get_market_snapshot", "args": {"code_list": ["US.AAPL"]}})
        self.assertEqual((s, b["data"]["args"]), (200, {"code_list": ["US.AAPL"]}))
        self.assertEqual(self.call({"method": "get_market_snapshot"}, "x" * 40)[0], 401)
    def test_call_refuses_everything_else(self):
        for m in ("place_order", "unlock_trade", "modify_user_security", "set_price_reminder", "get_user_info",
                  "verification", "test_cmd", "close", "__init__", "_lock", ""):
            self.assertEqual(self.call({"method": m})[0], 403, m)
        for b in (b"", b"[]", b"no", {"method": 1}, {"args": {}}, {"method": "get_rehab", "args": []}):
            self.assertEqual(self.call(b)[0], 400, b)
    def test_weak_keys_refused(self):
        for raw in ("pc:short", KEY):
            with self.assertRaises(SystemExit): app.load_keys(raw)

def fake_worker(conn):
    """Stands in for serve_quotes: hangs, dies, refuses, or answers."""
    while True:
        name, args = conn.recv()
        if args[0] == ["hang"]: threading.Event().wait()
        if args[0] == ["die"]: return
        conn.send((502, "refused") if args[0] == ["refuse"] else (200, args[0]))

class WorkerTest(unittest.TestCase):
    def setUp(self):
        self.old, app.CALL_TIMEOUT = app.CALL_TIMEOUT, 5
        self.w = app.Worker(fake_worker)
    def tearDown(self):
        app.CALL_TIMEOUT = self.old; self.w.stop()
    def fails(self, what, status):
        with self.assertRaises(app.ApiError) as e: self.w.snapshot([what])
        self.assertEqual(e.exception.status, status)
    def test_recovers_after_a_hang(self):
        self.assertEqual(self.w.snapshot(["a"]), ["a"])
        first, app.CALL_TIMEOUT = self.w.process, 0.3
        self.fails("hang", 504)
        app.CALL_TIMEOUT = 5
        self.assertEqual(self.w.snapshot(["b"]), ["b"])
        self.assertIsNot(self.w.process, first)
    def test_recovers_after_the_process_dies(self):
        self.fails("die", 504)
        self.assertEqual(self.w.snapshot(["a"]), ["a"])
    def test_a_refusal_keeps_the_process(self):
        self.fails("refuse", 502)
        first = self.w.process
        self.assertEqual(self.w.snapshot(["a"]), ["a"])
        self.assertIs(self.w.process, first)

class KlineTest(unittest.TestCase):
    """OpenD stand-in with one bar a day, oldest first, 3 bars a page."""
    def ask(self, *args):
        import datetime as d
        class Ctx:
            def request_history_kline(self, code, start, end, ktype, max_count, page_req_key):
                first, last = d.date.fromisoformat(start), d.date.fromisoformat(end)
                days = [str(first + d.timedelta(i)) for i in range((last - first).days + 1)]
                at = page_req_key or 0
                size = min(3, max_count)
                return 0, days[at:at + size], at + size if at + size < len(days) else None
        q = app.Quotes(); q.ctx = Ctx(); q._rows = lambda data, fields: list(data)
        return q.kline("US.AAPL", "K_DAY", *args)
    def test_without_start_gives_the_latest(self):
        self.assertEqual(self.ask(None, "2026-12-31", 2), ["2026-12-30", "2026-12-31"])
    def test_with_start_gives_the_first(self):
        self.assertEqual(self.ask("2026-12-01", "2026-12-31", 2), ["2026-12-01", "2026-12-02"])
    def test_end_defaults_to_tomorrow(self):
        import datetime as d
        self.assertEqual(self.ask(None, None, 1), [str(d.date.today() + d.timedelta(1))])
    def test_lookback(self):
        for k in app.KTYPES.values(): self.assertGreater(app.lookback_days(k, 1), 13)
        self.assertGreater(app.lookback_days("K_DAY", 1000), 1400)

class LimitTest(ApiTest):
    limit = 2
    def runTest(self): pass
    def test_limit(self):
        self.assertEqual([self.get("/v1/quote?codes=US.AAPL")[0] for _ in range(3)], [200, 200, 429])

if __name__ == "__main__": unittest.main()
