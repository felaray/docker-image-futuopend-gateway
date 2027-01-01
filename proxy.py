"""Native Futu protocol, forwarded packet by packet when policy.py allows it."""
import asyncio
import hashlib
import json
import struct

from policy import PROTO_IDS

# magic, function number, body format, version, serial number, body length, SHA-1, reserved
HEADER = struct.Struct("<2sI2B2I20s8s")
MAX_REQUEST = 1024 * 1024
MAX_RESPONSE = 64 * 1024 * 1024
IDLE_TIMEOUT = 180  # clients send a heartbeat well within this
REFUSED = "Blocked by futuopend-gateway: only quotes are forwarded"


def refusal(proto_id, fmt, version, serial):
    """An error in the shape every Futu response shares, so the SDK shows it at once."""
    if fmt == 1:
        body = json.dumps({"retType": -1, "retMsg": REFUSED, "errCode": 0}).encode()
    else:
        text = REFUSED.encode()
        # retType (field 1) = -1, retMsg (field 2) = text
        body = b"\x08" + b"\xff" * 9 + b"\x01" + b"\x12" + bytes([len(text)]) + text
    return HEADER.pack(b"FT", proto_id, fmt, version, serial, len(body),
                       hashlib.sha1(body).digest(), bytes(8)) + body


async def read_packet(reader, limit):
    head = await reader.readexactly(HEADER.size)
    magic, proto_id, fmt, version, serial, length, _, _ = HEADER.unpack(head)
    if magic != b"FT" or length > limit:
        raise ValueError("not a valid Futu packet")
    return proto_id, fmt, version, serial, head + await reader.readexactly(length)


class Proxy:
    def __init__(self, host, port, max_clients=32):
        self.host, self.port, self.max_clients = host, port, max_clients
        self.clients = 0

    async def serve(self, host, port):
        return await asyncio.start_server(self.handle, host, port)

    async def handle(self, reader, writer):
        peer = (writer.get_extra_info("peername") or ["?"])[0]
        if self.clients >= self.max_clients:
            print(f"native {peer} refused: too many clients", flush=True)
            writer.close()
            return
        self.clients += 1
        up_writer = None
        try:
            up_reader, up_writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port), 5)
            print(f"native {peer} connected", flush=True)
            tasks = [asyncio.create_task(self.requests(reader, writer, up_writer, peer)),
                     asyncio.create_task(self.responses(up_reader, writer))]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    if isinstance(task.exception(), ValueError):
                        print(f"native {peer} dropped: {task.exception()}", flush=True)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        except (OSError, asyncio.TimeoutError):
            print(f"native {peer}: OpenD is not reachable", flush=True)
        finally:
            self.clients -= 1
            for w in (writer, up_writer):
                if w is not None:
                    w.close()

    async def requests(self, reader, writer, up_writer, peer):
        while True:
            proto_id, fmt, version, serial, packet = await asyncio.wait_for(
                read_packet(reader, MAX_REQUEST), IDLE_TIMEOUT)
            if proto_id in PROTO_IDS:
                up_writer.write(packet)
                await up_writer.drain()
            else:
                print(f"native {peer} BLOCKED {proto_id}", flush=True)
                # One write per packet, so it cannot land inside a response
                writer.write(refusal(proto_id, fmt, version, serial))
                await writer.drain()

    async def responses(self, up_reader, writer):
        while True:
            proto_id, *_, packet = await read_packet(up_reader, MAX_RESPONSE)
            if proto_id in PROTO_IDS:
                writer.write(packet)
                await writer.drain()
