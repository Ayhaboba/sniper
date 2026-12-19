from dataclasses import replace
from pathlib import Path
import unittest

from sniper.engine import Engine
from sniper.market import SOL, Event, Rules, buy, sell, lamports
from sniper.tape import demo, replay

CFG = Rules(buyers=1, min_flow=1)


def launch(ms=0, mint="m"):
    return Event(ms, "create", mint, 1, mint + "-new", symbol="TEST", creator="author")


def trade(ms=1, mint="m", sol=32, actor="a", kind="buy", **fields):
    vs = int(sol * SOL)
    t = Event(ms, kind, mint, ms+1, f"{mint}-{ms}", user=actor, amount=SOL,
              vs=vs, vt=30*SOL*10**15//vs, rs=vs-30*SOL, rt=500_000_000_000_000)
    return replace(t, **fields)


def position(rules=CFG):
    bot = Engine(rules)
    for event in (launch(), trade(), trade(1001)):
        bot.on(event)
    return bot


class MarketTests(unittest.TestCase):
    def test_scale_and_validation(self):
        self.assertEqual(lamports("0.100000001"), 100_000_001)
        for v in ("NaN", "inf", "-1", "0.0000000001"):
            with self.assertRaises(ValueError):
                lamports(v)
        for kw in (dict(sl=101), dict(latency=-1), dict(size=0), dict(slip_bps=10000),
                   dict(buyers=0), dict(hold=0), dict(risk_pct=101), dict(tp=True)):
            with self.assertRaises(ValueError):
                Rules(**kw)

    def test_integer_quotes(self):
        cfg = Rules(fee_bps=0, slip_bps=0)
        e = trade(vs=100, vt=400, rt=300, rs=80)
        self.assertEqual(buy(e, 100, cfg).units, 200)
        self.assertEqual(sell(e, 100, cfg).units, 20)
        self.assertIsNone(sell(replace(e, rs=19), 100, cfg))
        self.assertIsNone(buy(replace(e, rt=200), 100, cfg))

    def test_round_trip_fees_and_impact(self):
        e = trade()
        q = buy(e, CFG.size, CFG)
        self.assertGreater(q.fee, 0)
        self.assertLess(q.units, e.vt*CFG.size//e.vs)
        back = sell(e, q.units, CFG)
        self.assertLess(back.units, CFG.size - q.fee - back.fee)
        self.assertLess(buy(e, CFG.size, CFG).units, buy(e, CFG.size, Rules(slip_bps=0)).units)


class StrategyTests(unittest.TestCase):
    def test_new_launch_required_unless_targeted(self):
        a, b = Engine(CFG), Engine(CFG, mint="m")
        for bot in (a, b):
            bot.on(trade(mint="z"))
            bot.on(trade())
        self.assertFalse(a.active)
        self.assertEqual(list(b.active), ["m"])
        self.assertEqual(b.stats["signal"], 1)

    def test_wallet_count_duplicate_slot_and_creator(self):
        bot = Engine(Rules())
        bot.on(launch())
        bot.on(trade(1, actor="author"))
        bot.on(trade(2))
        bot.on(trade(2))
        bot.on(trade(3))
        bot.on(trade(4, actor="b", slot=4))
        self.assertEqual(bot.stats["dedup"], 1)
        self.assertEqual(bot.active["m"].flow, 3*SOL)
        self.assertEqual(bot.stats["signal"], 0)
        bot.on(trade(5, actor="c", slot=4))
        self.assertEqual(bot.stats["signal"], 1)
        bot.on(trade(6, actor="author", kind="sell"))
        self.assertEqual(bot.actions[0]["reason"], "creator_sell")
        self.assertEqual(bot.pending, 0)

    def test_signed_flow_and_window(self):
        bot = Engine(Rules(buyers=2))
        for e in (launch(), trade(1, amount=100_000_000), trade(2, kind="sell"),
                  trade(3, actor="b"), trade(12001)):
            bot.on(e)
        self.assertEqual(bot.stats["signal"], 0)
        self.assertEqual(bot.actions[0]["reason"], "window")

    def test_next_eligible_quote_no_lookahead(self):
        bot = Engine(CFG)
        for e in (launch(), trade(), trade(1000, slot=2), trade(1001, slot=2),
                  trade(1200, slot=1)):
            bot.on(e)
        self.assertEqual(bot.stats["late"], 1)
        self.assertEqual(bot.cash, SOL)
        self.assertEqual(bot.pending, CFG.size+CFG.tx_fee)
        bot.on(trade(1300, sol=32.2))
        self.assertEqual(bot.actions[0]["wait_ms"], 1299)
        self.assertEqual(bot.actions[0]["tokens"], buy(trade(sol=32.2), CFG.size, CFG).units)
        self.assertEqual(bot.pending, 0)

    def test_cancellation_releases_reserve(self):
        for e, why in [(trade(5002), "no_fill"), (trade(1001, sol=38), "chase"),
                       (trade(1001, rt=10), "liquidity"), (trade(9, kind="sell"), "weak_flow"),
                       (Event(20, "gap"), "gap")]:
            bot = Engine(CFG)
            for tick in (launch(), trade(), e):
                bot.on(tick)
            self.assertEqual(bot.actions[0]["reason"], why)
            self.assertEqual(bot.cash, SOL)
            self.assertEqual(bot.pending, 0)
            self.assertEqual(bot.stats["buy"], 0)

    def test_capacity_and_available_cash(self):
        for cfg, why in [(replace(CFG, max_positions=1), "capacity"),
                         (replace(CFG, balance=50_000_000, risk_pct=100), "cash")]:
            bot = Engine(cfg)
            for event in [launch(), launch(mint="n"), trade(), trade(mint="n")]:
                bot.on(event)
            self.assertEqual(bot.actions[0]["reason"], why)
            self.assertLessEqual(bot.pending, bot.cash)
            bot.on(trade(1001))
            self.assertGreaterEqual(bot.cash, 0)

    def test_sell_trigger_is_not_execution(self):
        bot = position()
        bot.on(trade(1500, sol=36))
        self.assertEqual(bot.actions[0]["reason"], "take")
        bot.on(trade(2499, sol=36))
        self.assertEqual(bot.stats["sell"], 0)
        bot.on(trade(2500, sol=31))
        self.assertLess(bot.realized, 0)
        self.assertEqual(bot.cash, SOL+bot.realized)
        self.assertEqual(bot.closed[0]["reason"], "take")
        self.assertEqual(bot.fees, sum(r["tx_fee"] + r["curve_fee"] for r in bot.actions
                                      if r["action"] in ("buy", "sell")))
        bot.on(launch(3000))
        self.assertFalse(bot.active)

    def test_gap_illiquidity_and_recovery(self):
        bot = position()
        bot.advance(8000)
        self.assertIsNone(bot.snapshot()["equity"])
        bot.on(Event(9000, "gap"))
        self.assertIsNone(bot.snapshot()["positions"][0]["pnl"])
        bot.on(trade(9200, sol=31, rs=0))
        self.assertEqual(bot.stats["sell"], 0)
        bot.on(trade(9700, sol=31))
        self.assertIsNotNone(bot.snapshot()["equity"])
        self.assertEqual(bot.actions[0]["reason"], "stop")
        bot.on(trade(11000, sol=31, rs=0))
        self.assertEqual(bot.stats["sell"], 0)
        bot.on(trade(12000, sol=31))
        self.assertEqual(bot.stats["sell"], 1)

    def test_migration_is_unresolved(self):
        for tick in (Event(3000, "complete", "m", 5000, "done"), trade(3000, rt=0)):
            bot = position()
            bot.on(tick)
            self.assertIsNone(bot.snapshot()["equity"])
            self.assertEqual(bot.unresolved_cost, CFG.size + CFG.tx_fee)
            self.assertEqual(bot.stats["sell"], 0)
            self.assertEqual(bot.realized, 0)
            self.assertEqual(bot.cash+bot.unresolved_cost, SOL)

    def test_backwards_time_rejected(self):
        bot = position()
        with self.assertRaises(ValueError):
            bot.on(trade(0))

    def check_balance(self, bot):
        s = bot.snapshot()
        self.assertEqual(s["cash"] + s["open_cost"] + s["unresolved_cost"],
                         bot.cfg.balance + s["realized"])
        self.assertTrue(0 <= bot.pending <= bot.cash)
        self.assertLessEqual(sum(bool(t.position or t.order) for t in bot.active.values()),
                             bot.cfg.max_positions)

    def test_demo_accounting_and_paths(self):
        bot = Engine(Rules())
        for e in demo():
            bot.on(e)
            self.check_balance(bot)
        self.assertEqual({r["reason"] for r in bot.closed}, {"take","stop","trail","timeout"})
        self.assertEqual(bot.stats["buy"], 10)
        self.assertEqual(bot.stats["sell"], 9)
        self.assertEqual(bot.snapshot()["unknown"], 1)

    def test_real_tape_accounting(self):
        bot = Engine(Rules())
        path = Path(__file__).resolve().parents[1] / "samples/pump.jsonl.gz"
        for event in replay(path):
            bot.on(event)
            self.check_balance(bot)
        self.assertEqual(bot.stats["launches"], 67)
        self.assertEqual(bot.stats["buy"], 7)
        self.assertEqual(bot.stats["sell"], 6)
        self.assertEqual(bot.stats["gaps"], 1)
        self.assertEqual(bot.realized, -26_954_646)
        self.assertEqual(bot.snapshot()["unknown"], 1)
