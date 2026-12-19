import asyncio
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sniper import provider
from sniper.compare import compare, differences
from sniper.engine import Engine
from sniper.market import Rules, Event
from sniper.timing import Timing, PROFILES, percentiles
from sniper.tape import demo

try:
    from websockets.asyncio.server import serve
except ImportError:
    serve = None


class LatencyTests(unittest.TestCase):
    def test_percentiles(self):
        for profile, (p50, p95) in PROFILES.items():
            t = Timing(profile, "deadline")
            seq = [t.delay(Event(i, "gap", slot=i), "buy", 1000) for i in range(30000)]
            stats = percentiles(seq)
            self.assertLess(abs(stats['p50']/p50-1), .04)
            self.assertLess(abs(stats['p95']/p95-1), .06)
            print(profile, stats)

    def test_reproducibility(self):
        def simulate(seed):
            actions = []
            b = Engine(Rules(), actions.append, timing=Timing("mainnet","deadline",seed,40))
            for e in demo():
                b.on(e)
                self.assertGreaterEqual(b.cash, b.pending)
            for a in actions:
                if a["action"] in ("buy","sell"):
                    self.assertEqual(a["wait_ms"], a["landing_ms"] + 40)
                    self.assertLessEqual(a["quote_ms"],a["ms"])
                    self.assertEqual(a["extra_wait_ms"],0)
            return actions
        self.assertEqual(simulate(23),simulate(23))
        self.assertNotEqual(simulate(23),simulate(24))

    def pending(self, **kw):
        b = Engine(Rules(latency=162, **kw), timing=Timing(fill="deadline"))
        for e in demo():
            b.on(e)
            if b.pending:
                return b, e
        self.fail()

    def test_before_next_event(self):
        b,e=self.pending()
        b.advance(e.ms+161)
        self.assertEqual(b.stats["buy"],0)
        b.advance(e.ms+162)
        self.assertEqual(b.stats["buy"],1)
        self.assertEqual(b.actions[0]["quote_age_ms"],162)
        self.assertEqual(b.actions[0]["signature"],e.sig)

    def test_gap_cancels(self):
        b,e=self.pending()
        b.on(Event(e.ms+50,"gap"))
        b.advance(e.ms+3000)
        self.assertEqual((b.pending,b.stats["buy"]),(0,0))

    def test_stale_rejected(self):
        b,e=self.pending(stale=100)
        b.advance(e.ms+3000)
        self.assertEqual(b.actions[0]["reason"],"stale_quote")
        self.assertEqual(b.pending,0)

    def test_one_side_only(self):
        r=differences({"a": 4000000,"b":1},{"a":1000000,"c":1})
        self.assertEqual(r["paired_ms"]["p50"],3)
        self.assertEqual((r["public_only"],r["quicknode_only"]),(1,1))


class ProviderTests(unittest.TestCase):
    def test_credentials(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, XDG_CONFIG_HOME=root):
            with patch("getpass.getpass", return_value="token-test-123"):
                provider.setup("https://my-test.solana-mainnet.quiknode.pro/")
            self.assertEqual(provider.location().stat().st_mode & 0o777, 0o600)
            self.assertEqual(provider.endpoint("auto"),("quicknode","wss://my-test.solana-mainnet.quiknode.pro/token-test-123/"))
            self.assertNotIn("token-test-123",provider.endpoint("public")[1])
            provider.location().chmod(0o644)
            with self.assertRaises(ValueError):
                provider.endpoint("auto")
            provider.setup("forget")
            self.assertFalse(provider.location().exists())

    def test_only_quicknode(self):
        for url in ["https://q.quiknode.pro.evil.test","http://q.quiknode.pro","https://q.quiknode.pro/secret/"]:
            with self.assertRaises(ValueError):
                provider.validate(url, "test")


@unittest.skipUnless(serve,"websockets required")
class CompareTests(unittest.IsolatedAsyncioTestCase):
    async def test_paired_feeds(self):
        from test_pump import message, trade
        async def handler(ws):
            data=json.loads(await ws.recv())
            self.assertEqual(data["params"][1]["commitment"],"confirmed")
            await ws.send(json.dumps(dict(id=1,result=0)))
            await asyncio.sleep(.2 if 'private-test' in ws.request.path else .4)
            await ws.send(json.dumps(message(trade())))
            await ws.wait_closed()
        async with serve(handler,"127.0.0.1",0) as srv:
            root="ws://127.0.0.1:"+str(srv.sockets[0].getsockname()[1])
            def endpoint(n):
                return n,root+("/private-test/" if n=="quicknode" else "/")
            with tempfile.TemporaryDirectory() as out, patch.object(provider,"endpoint",endpoint):
                args=SimpleNamespace(out=out,mint=None,commitment="confirmed",duration=1)
                buf=io.StringIO()
                with contextlib.redirect_stdout(buf):
                    await compare(args)
                r=json.loads(next(Path(out).glob("*/report.json")).read_text())
                self.assertEqual(r["quicknode_first"],1)
                self.assertEqual(r["paired_ms"]["n"],1)
                self.assertNotIn("private-test",buf.getvalue())
                for path in Path(out).glob("*/*"):
                    self.assertNotIn("private-test",path.read_text())
