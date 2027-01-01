"""Quote-only gateway in front of Futu OpenD: an HTTP API here, the native protocol in proxy.py.

No trading context is ever created, so this process has no way to place an order.
"""
import asyncio
import base64
import hmac
import json
import multiprocessing
import os
import re
import socket
import threading
import time
from collections import deque
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from policy import METHODS
from proxy import Proxy

OPEND_HOST = os.environ.get("OPEND_HOST", "opend")
OPEND_PORT = int(os.environ.get("OPEND_PORT", "11111"))
LISTEN_HOST = os.environ.get("LISTEN_HOST", "127.0.0.1")
HTTP_PORT = int(os.environ.get("HTTP_PORT", "8090"))
NATIVE_PORT = int(os.environ.get("NATIVE_PORT", "11111"))
MAX_BODY = 16 * 1024
CALL_TIMEOUT = float(os.environ.get("CALL_TIMEOUT", "12"))
RATE_LIMIT = int(os.environ.get("RATE_LIMIT", "50"))  # requests per 30 s

CODE_RE = re.compile(r"^(HK|US|SH|SZ|SG|JP|MY)\.[A-Z0-9.\-]{1,24}$")
KTYPES = {"1m": "K_1M", "5m": "K_5M", "15m": "K_15M", "30m": "K_30M",
          "60m": "K_60M", "day": "K_DAY", "week": "K_WEEK", "month": "K_MON"}
QUOTE_FIELDS = ["code", "name", "update_time", "last_price", "open_price", "high_price",
                "low_price", "prev_close_price", "volume", "turnover", "bid_price",
                "ask_price", "suspension"]
KLINE_FIELDS = ["time_key", "open", "high", "low", "close", "volume", "turnover"]


def lookback_days(ktype, count):
    """Calendar days sure to hold `count` bars, long holidays included."""
    if ktype == "K_MON":
        return 31 * count + 31
    if ktype == "K_WEEK":
        return 7 * count + 21
    # The shortest trading day, in mainland China, has 240 minutes
    minutes = 240 if ktype == "K_DAY" else int(ktype[2:-1])
    return -(-count * minutes // 240) * 8 // 5 + 14


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def load_keys(raw):
    keys = {}
    for item in filter(None, (x.strip() for x in raw.split(","))):
        name, sep, key = item.partition(":")
        if not sep or not name or len(key) < 32:
            raise SystemExit("API_KEYS must look like name:key, with keys of 32+ characters")
        keys[name] = key.encode()
    return keys


def to_json(value):
    """Turns what the SDK returns into plain JSON types."""
    if hasattr(value, "to_json"):  # a pandas table
        return json.loads(value.to_json(orient="records"))
    if isinstance(value, bytes):  # page_req_key, sent back as it is
        return {"base64": base64.b64encode(value).decode()}
    if isinstance(value, dict):
        return {str(k): to_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [to_json(v) for v in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


class RateLimiter:
    def __init__(self, limit, window=30.0):
        self.limit, self.window = limit, window
        self.hits, self.lock = deque(), threading.Lock()

    def allow(self):
        now = time.monotonic()
        with self.lock:
            while self.hits and now - self.hits[0] >= self.window:
                self.hits.popleft()
            if len(self.hits) >= self.limit:
                return False
            self.hits.append(now)
            return True


class Quotes:
    """Asks OpenD through the SDK. Lives in the process that Worker starts."""

    def __init__(self):
        self.ctx = None

    def _context(self):
        if self.ctx is None:
            # The SDK retries forever when OpenD is down, so check the port first.
            try:
                socket.create_connection((OPEND_HOST, OPEND_PORT), 3).close()
            except OSError:
                raise ApiError(503, "OpenD is not reachable")
            from futu import OpenQuoteContext
            self.ctx = OpenQuoteContext(host=OPEND_HOST, port=OPEND_PORT)
        return self.ctx

    @staticmethod
    def _rows(data, fields):
        frame = data[[f for f in fields if f in data.columns]]
        return json.loads(frame.to_json(orient="records"))

    def forward(self, method, args):
        def call():
            try:
                ret, *data = getattr(self._context(), method)(**args)
            except TypeError as e:
                raise ApiError(400, str(e))
            if ret != 0:
                raise ApiError(502, str(data[0]))
            return to_json(data[0] if len(data) == 1 else data)
        return call()

    def snapshot(self, codes):
        def call():
            ret, data = self._context().get_market_snapshot(codes)
            if ret != 0:
                raise ApiError(502, str(data))
            return self._rows(data, QUOTE_FIELDS)
        return call()

    def kline(self, code, ktype, start, end, count):
        """The first `count` bars from `start`, or the latest ones without it."""
        latest = start is None
        # Left out, OpenD would stop one year after `start`. One day ahead, because
        # the container runs on UTC and Asia is already on the next date.
        end = end or (date.today() + timedelta(days=1)).isoformat()
        if latest:
            last_day = date.fromisoformat(end)
            start = (last_day - timedelta(days=lookback_days(ktype, count))).isoformat()

        def call():
            rows, key = [], None
            while True:
                # OpenD returns the oldest bars first, so the latest need every page
                ret, data, key = self._context().request_history_kline(
                    code, start=start, end=end, ktype=ktype,
                    max_count=1000 if latest else count, page_req_key=key)
                if ret != 0:
                    raise ApiError(502, str(data))
                rows += self._rows(data, KLINE_FIELDS)
                if key is None or not latest:
                    return rows[-count:] if latest else rows[:count]
        return call()


def serve_quotes(conn):
    quotes = Quotes()
    while True:
        try:
            name, args = conn.recv()
        except EOFError:
            return
        try:
            reply = 200, getattr(quotes, name)(*args)
        except ApiError as e:
            reply = e.status, str(e)
        except Exception as e:
            print("internal error:", type(e).__name__, e, flush=True)
            reply = 500, "internal error"
        conn.send(reply)


class Worker:
    """Runs Quotes in one process of its own. The SDK can hang for good, for example when
    OpenD restarts, and only a process can be stopped then. The next call starts a new one."""

    def __init__(self, target=serve_quotes):
        self.target = target
        self.lock = threading.Lock()
        self.process = self.conn = None

    def _start(self):
        spawn = multiprocessing.get_context("spawn")
        self.conn, theirs = spawn.Pipe()
        self.process = spawn.Process(target=self.target, args=(theirs,), daemon=True)
        self.process.start()
        theirs.close()

    def stop(self):
        if self.process:
            self.process.kill()
            self.process.join()
            self.conn.close()
        self.process = self.conn = None

    def _call(self, name, *args):
        late = ApiError(504, "OpenD did not answer in time; check that it is logged in")
        if not self.lock.acquire(timeout=CALL_TIMEOUT):
            raise late
        try:
            if self.process is None or not self.process.is_alive():
                self.stop()
                self._start()
            self.conn.send((name, args))
            if not self.conn.poll(CALL_TIMEOUT):
                raise late
            status, body = self.conn.recv()
        except (ApiError, EOFError, OSError) as e:
            print("restarting the OpenD connection:", type(e).__name__, flush=True)
            self.stop()
            raise late
        finally:
            self.lock.release()
        if status != 200:
            raise ApiError(status, body)
        return body

    def forward(self, method, args):
        return self._call("forward", method, args)

    def snapshot(self, codes):
        return self._call("snapshot", codes)

    def kline(self, *args):
        return self._call("kline", *args)


def check_code(code):
    code = code.strip().upper()
    if not CODE_RE.match(code):
        raise ApiError(400, "bad code; use for example HK.00700 or US.AAPL")
    return code


def check_date(value, name):
    if value is None:
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise ApiError(400, name + " must be YYYY-MM-DD")


def make_handler(keys, quotes, limiter):
    class Handler(BaseHTTPRequestHandler):
        server_version = "quote-api"
        sys_version = ""
        timeout = 15

        def _send(self, status, body):
            raw = json.dumps(body, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _client(self):
            scheme, _, token = self.headers.get("Authorization", "").partition(" ")
            sent = token.strip().encode("utf-8", "replace")
            found = None
            for name, key in keys.items():
                if hmac.compare_digest(sent, key):
                    found = name
            return found if scheme.lower() == "bearer" else None

        def _forward(self):
            try:
                size = int(self.headers.get("Content-Length", ""))
            except ValueError:
                raise ApiError(411, "Content-Length is required")
            if not 0 <= size <= MAX_BODY:
                raise ApiError(413, "request too large")
            try:
                body = json.loads(self.rfile.read(size))
                method, args = body["method"], body.get("args", {})
                if not isinstance(method, str) or not isinstance(args, dict):
                    raise TypeError
                args = {k: base64.b64decode(v["base64"]) if k == "page_req_key" and v else v
                        for k, v in args.items()}
            except (ValueError, KeyError, TypeError, AttributeError):
                raise ApiError(400, 'send {"method": "...", "args": {...}}')
            if method not in METHODS:
                print(f"http {self.client} BLOCKED {method[:60]!r}", flush=True)
                raise ApiError(403, "this method is not forwarded")
            return lambda: quotes.forward(method, args)

        def _route(self):
            url = urlsplit(self.path)
            if self.command == "GET" and url.path == "/healthz":
                return {"ok": True}
            self.client = self._client()
            if self.client is None:
                raise ApiError(401, "missing or wrong API key")
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            if self.command == "POST":
                if url.path != "/v1/call":
                    raise ApiError(404, "not found")
                call = self._forward()
            elif url.path == "/v1/methods":
                return {"data": sorted(METHODS)}
            elif url.path == "/v1/quote":
                codes = [check_code(c) for c in q.get("codes", "").split(",") if c.strip()]
                if not 1 <= len(codes) <= 50:
                    raise ApiError(400, "codes needs 1 to 50 entries")
                call = lambda: quotes.snapshot(codes)
            elif url.path == "/v1/kline":
                code = check_code(q.get("code", ""))
                if q.get("ktype", "day") not in KTYPES:
                    raise ApiError(400, "ktype must be one of " + ", ".join(KTYPES))
                ktype = KTYPES[q.get("ktype", "day")]
                start, end = check_date(q.get("start"), "start"), check_date(q.get("end"), "end")
                try:
                    count = int(q.get("count", "100"))
                except ValueError:
                    count = 0
                if not 1 <= count <= 1000:
                    raise ApiError(400, "count must be 1 to 1000")
                call = lambda: quotes.kline(code, ktype, start, end, count)
            else:
                raise ApiError(404, "not found")
            if not limiter.allow():
                raise ApiError(429, "rate limit reached; retry in 30 seconds")
            return {"data": call()}

        def do_GET(self):
            self.client = None
            try:
                status, body = 200, self._route()
            except ApiError as e:
                status, body = e.status, {"error": str(e)}
            except Exception as e:
                print("internal error:", type(e).__name__, e, flush=True)
                status, body = 500, {"error": "internal error"}
            self._send(status, body)

        do_POST = do_GET

        def log_message(self, fmt, *args):
            # Keys travel in a header, so they never reach this line.
            if not self.path.startswith("/healthz"):
                print(getattr(self, "client", None) or "-", fmt % args, flush=True)

    return Handler


async def run():
    keys = load_keys(os.environ.get("API_KEYS", ""))
    if keys:
        server = ThreadingHTTPServer((LISTEN_HOST, HTTP_PORT),
                                     make_handler(keys, Worker(), RateLimiter(RATE_LIMIT)))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        print(f"http on {HTTP_PORT}, clients: {', '.join(keys)}", flush=True)
    else:
        print("http is off: API_KEYS is empty", flush=True)
    native = await Proxy(OPEND_HOST, OPEND_PORT).serve(LISTEN_HOST, NATIVE_PORT)
    print(f"native on {NATIVE_PORT}, forwarding to {OPEND_HOST}:{OPEND_PORT}", flush=True)
    await native.serve_forever()


if __name__ == "__main__":
    asyncio.run(run())
