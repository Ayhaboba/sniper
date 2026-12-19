import asyncio
import base64
from collections import Counter
import json
from struct import pack
import unittest

from sniper import pump

try:
    from websockets.asyncio.server import serve
except ImportError:
    serve = None

MINT = bytes(range(32))
KEY = bytes([13]) * 32
SOL = bytes(32)
OTHER = "11111111111111111111111111111111"


def string(text):
    data = text.encode()
    return pack("<I", len(data)) + data


def create(quote=SOL):
    return (pump.CREATE + string("name") + string("МАЯК") + string("uri") +
            MINT + KEY * 3 + pack("<qQQQQ", 1000, 50, 30, 10, 100) + KEY +
            bytes(2) + quote + pack("<QQBB", 30, 30, 0, 0))


def trade(quote=SOL, extended=True):
    base = (pump.TRADE + MINT + pack("<QQB", 8, 9, 1) + KEY +
            pack("<qQQQQ", 2000, 33, 44, 55, 66))
    if not extended:
        return base
    return (base + KEY + bytes(16) + MINT + bytes(16+33) + string("buy_v3") +
            bytes(33) + pack("<I", 1) + KEY + pack("<H", 10000) + quote +
            pack("<QQQ", 88, 99, 77) + bytes(40))


def message(*blobs, program=pump.PROGRAM, err=None):
    data = ["Program data: " + base64.b64encode(b).decode() for b in blobs]
    logs = [f"Program {program} invoke [1]", *data, f"Program {program} success"]
    value = {"signature": "sig", "err": err, "logs": logs}
    return {"jsonrpc": "2.0", "method": "logsNotification", "params": {
        "subscription": 0, "result": {"context": {"slot": 23}, "value": value}}}


class DecodeTests(unittest.TestCase):
    def setUp(self):
        self.stats = Counter()

    def parse(self, msg):
        return pump.notification(msg, 1500, self.stats)

    def test_base58_and_mint_validation(self):
        self.assertEqual(pump.b58(SOL), OTHER)
        self.assertTrue(pump.valid_mint(pump.b58(MINT)))
        self.assertTrue(pump.valid_mint(pump.PROGRAM))
        self.assertFalse(pump.valid_mint("1"*33))
        self.assertFalse(pump.valid_mint("0"*33))

    def test_current_and_legacy(self):
        events = self.parse(message(create(), trade(extended=False), trade()))
        self.assertEqual(len(events), 3)
        self.assertEqual([e.index for e in events], [1, 2, 3])
        self.assertEqual(events[0].symbol, "МАЯК")
        self.assertEqual(events[1].amount, 8)
        self.assertEqual(events[2].amount, 88)
        self.assertEqual(events[2].vs, 99)
        self.assertEqual(events[2].rs, 77)
        self.assertEqual(events[2].mint, pump.b58(MINT))
        self.assertEqual(events[2].chain_ts, 2000)

    def test_skip_other_quote_mints_even_with_sol_prefix(self):
        self.assertFalse(self.parse(message(create(KEY), trade(KEY))))
        self.assertEqual(self.stats["non_sol"], 2)

    def test_skip_failed_wrong_program_and_truncation(self):
        self.assertFalse(self.parse(message(create(), err={"custom": 1})))
        self.assertFalse(self.parse(message(trade(), program=OTHER)))
        self.assertFalse(self.parse(message(pump.TRADE + bytes(3))))
        m = message(create())
        m["params"]["result"]["value"]["logs"].pop()
        self.assertFalse(self.parse(m))
        self.assertEqual(self.stats["malformed"], 1)
        self.assertEqual(self.stats["truncated"], 1)

    def test_failed_inner_invocation_and_nested_program(self):
        msg = message(trade(), program=OTHER)
        logs = msg["params"]["result"]["value"]["logs"]
        data = logs[1]
        logs[1:2] = [f"Program {pump.PROGRAM} invoke [2]", data,
                     f"Program {pump.PROGRAM} failed: custom program error", data,
                     f"Program {pump.PROGRAM} invoke [2]", data, f"Program {pump.PROGRAM} success"]
        self.assertEqual([e.index for e in self.parse(msg)], [6])

    def test_migration_and_completion(self):
        signals = self.parse(message(pump.COMPLETE+KEY+MINT, pump.MIGRATION+KEY+MINT))
        self.assertEqual([e.kind for e in signals], ["complete"]*2)
        self.assertTrue(all(e.mint == pump.b58(MINT) for e in signals))

    def test_request_only_reads_logs(self):
        self.assertEqual(pump.request()["method"], "logsSubscribe")
        self.assertEqual(pump.request()["params"][0], {"mentions":[pump.PROGRAM]})
        self.assertEqual(pump.request("target")["params"][0], {"mentions":["target"]})


@unittest.skipUnless(serve, "Для теста транспорта установи websockets из requirements.txt")
class StreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_disconnect_and_resubscribe_with_zero_id(self):
        requests, statuses, counters = [], [], Counter()

        async def server(socket):
            requests.append(json.loads(await socket.recv()))
            await socket.send(json.dumps({"id": 1, "result": 0}))
            if len(requests) == 2:
                await socket.send(json.dumps(message(create(), trade())))
                await socket.wait_closed()

        async with serve(server, "127.0.0.1", 0) as srv:
            port = srv.sockets[0].getsockname()[1]
            stream = pump.stream(f"ws://127.0.0.1:{port}", None, lambda: 1, counters, statuses.append)
            try:
                async with asyncio.timeout(6):
                    self.assertEqual((await anext(stream)).kind, "gap")
                    self.assertEqual((await anext(stream)).kind, "create")
                    self.assertEqual((await anext(stream)).kind, "buy")
            finally:
                await stream.aclose()
        self.assertEqual(statuses.count("subscribed"), 2)
        self.assertEqual(requests, [pump.request()]*2)
        self.assertEqual(counters["disconnects"], 1)

    async def test_failed_subscription_never_goes_live(self):
        async def server(socket):
            await socket.recv()
            await socket.send(json.dumps({"id": 1, "error": {"code": -1}}))
        statuses = []
        async with serve(server, "127.0.0.1", 0) as srv:
            stream = pump.stream(f"ws://127.0.0.1:{srv.sockets[0].getsockname()[1]}",
                                 None, lambda: 2, Counter(), statuses.append)
            try:
                self.assertEqual((await asyncio.wait_for(anext(stream), 3)).kind, "gap")
                self.assertNotIn("subscribed", statuses)
            finally:
                await stream.aclose()
