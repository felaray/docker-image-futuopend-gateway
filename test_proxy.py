import asyncio, unittest
import proxy
from policy import METHODS, PROTO_IDS

def packet(proto_id, body=b"x", serial=7, fmt=0, magic=b"FT", length=None):
    return proxy.HEADER.pack(magic, proto_id, fmt, 0, serial, len(body) if length is None else length, bytes(20), bytes(8)) + body

class ProxyTest(unittest.IsolatedAsyncioTestCase):
    """The upstream is a recorder, never a real OpenD."""
    async def asyncSetUp(self):
        self.seen, self.up = [], []
        async def opend(r, w):
            self.up.append(w)
            try:
                while True:
                    p = await proxy.read_packet(r, 10**7)
                    self.seen.append(p[0]); w.write(packet(p[0], b"reply", p[3])); await w.drain()
            except (asyncio.IncompleteReadError, OSError): pass
            finally: w.close()
        self.opend = await asyncio.start_server(opend, "127.0.0.1", 0)
        self.p = proxy.Proxy("127.0.0.1", self.opend.sockets[0].getsockname()[1], max_clients=2)
        self.srv = await self.p.serve("127.0.0.1", 0)
        self.r, self.w = await self.open()
    async def open(self):
        return await asyncio.open_connection("127.0.0.1", self.srv.sockets[0].getsockname()[1])
    async def asyncTearDown(self):
        self.w.close(); self.srv.close(); self.opend.close()
        await asyncio.sleep(0.05)
    async def ask(self, data):
        self.w.write(data)
        return await asyncio.wait_for(proxy.read_packet(self.r, 10**7), 3)
    async def test_every_number(self):
        ids = [*range(1000, 1020), *range(2000, 2300), *range(3000, 3400), 0, 4001, 2**32 - 1]
        self.w.write(b"".join(packet(i, serial=i) for i in ids))
        for _ in ids:
            got = await asyncio.wait_for(proxy.read_packet(self.r, 10**7), 3)
            self.assertEqual(got[0], got[3])
            self.assertEqual(got[4].endswith(b"reply"), got[0] in PROTO_IDS, got[0])
        self.assertEqual(set(self.seen), set(PROTO_IDS) & set(range(1000, 3400)))
    async def test_sensitive_numbers_are_not_listed(self):
        self.assertFalse([i for i in PROTO_IDS if 2000 <= i < 3000])
        self.assertFalse(PROTO_IDS & {1005, 1006, 1007, 1008, 1009, 3019, 3213, 3214, 3220, 3221, 3222})
    async def test_split_and_joined_packets(self):
        data = packet(3001, b"a" * 50) + packet(2202) + packet(3203)
        for i in range(0, len(data), 7):
            self.w.write(data[i:i + 7]); await self.w.drain(); await asyncio.sleep(0)
        got = [(await asyncio.wait_for(proxy.read_packet(self.r, 10**7), 3))[0] for _ in range(3)]
        self.assertEqual((sorted(got), self.seen), ([2202, 3001, 3203], [3001, 3203]))
    async def test_pushes(self):
        await self.ask(packet(1001))
        for i in (2208, 2218, 3019, 3005): self.up[0].write(packet(i, b"push"))
        self.assertEqual((await asyncio.wait_for(proxy.read_packet(self.r, 10**7), 3))[0], 3005)
    async def test_garbage_is_dropped(self):
        for bad in (packet(3001, magic=b"GE"), packet(3001, length=2**31)):
            r, w = await self.open(); w.write(bad)
            self.assertEqual(await asyncio.wait_for(r.read(), 3), b""); w.close()
        self.assertEqual(self.seen, [])
    async def test_client_limit(self):
        await self.ask(packet(1001)); r2, w2 = await self.open()
        await asyncio.sleep(0.05); r3, w3 = await self.open()
        self.assertEqual(await asyncio.wait_for(r3.read(), 3), b"")
        w2.close(); w3.close(); await asyncio.sleep(0.1)
        self.assertEqual(self.p.clients, 1)

class SdkTest(unittest.TestCase):
    def test_refusal_is_understood_by_the_sdk(self):
        try: from futu.common.pb import Trd_PlaceOrder_pb2 as pb
        except ImportError: self.skipTest("futu-api is not installed")
        rsp = pb.Response(); rsp.ParseFromString(proxy.refusal(2202, 0, 0, 1)[44:])
        self.assertEqual((rsp.retType, rsp.retMsg), (-1, proxy.REFUSED))
    def test_listed_methods_exist(self):
        try: import futu
        except ImportError: self.skipTest("futu-api is not installed")
        self.assertEqual([m for m in METHODS if not hasattr(futu.OpenQuoteContext, m)], [])

if __name__ == "__main__": unittest.main()
