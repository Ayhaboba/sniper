"""One causal state machine shared by demo, live feed and tape replay."""
from collections import Counter, deque
from dataclasses import asdict, dataclass, field
from typing import Callable

from .market import BPS, Event, Rules, buy, sell


@dataclass
class Order:
    ms: int
    slot: int
    reason: str
    budget: int = 0
    expected: int = 0


@dataclass
class Position:
    opened: int
    cost: int
    tokens: int
    peak: int = 0
    worth: int | None = None


@dataclass
class Launch:
    mint: str
    symbol: str
    creator: str
    start: int
    slot: int
    flow: int = 0
    buyers: set = field(default_factory=set)
    order: Order | None = None
    position: Position | None = None
    last: Event | None = None
    history: deque = field(default_factory=lambda: deque(maxlen=100))

    def info(self):
        return dict(mint=self.mint, symbol=self.symbol, flow=self.flow,
                    buyers=len(self.buyers), start=self.start)


class Engine:
    def __init__(self, rules: Rules, record: Callable = lambda row: None, mint=None):
        self.cfg = rules
        self.record = record
        self.mint = mint
        self.now = 0
        self.cash = rules.balance
        self.realized = self.fees = self.unresolved_cost = 0
        self.active: dict[str, Launch] = {}
        self.last_launches = deque(maxlen=50)
        self.actions = deque(maxlen=120)
        self.closed = deque(maxlen=100)
        self.curve = deque([(0, 0)], maxlen=300)
        self.stats = Counter()
        self.seen = {}
        self.finished = {}
        self.pending = 0  # cash reserved for buys, including tx fees
        self.next_expiry = None

    def log(self, token, action, reason, **extra):
        row = dict(ms=self.now, action=action, reason=reason, cash=self.cash,
                   slot=token.slot, **token.info(), **extra)
        if token.last:
            row.update(signature=token.last.sig, event_index=token.last.index)
        self.stats[action] += 1
        self.record(row)
        self.actions.appendleft(row)
        return row

    def finish(self, t, action, reason):
        if t.order and not t.position:
            self.pending -= t.order.budget + self.cfg.tx_fee
        if t.position:
            # Mark completion without a supported market as an unresolved asset.
            self.unresolved_cost += t.position.cost
            self.log(t, "unresolved", reason, cost=t.position.cost, tokens=t.position.tokens)
        elif action:
            self.log(t, action, reason)
        del self.active[t.mint]
        self.finished[t.mint] = True
        if len(self.finished) > 50_000:
            del self.finished[next(iter(self.finished))]
        self.last_launches.appendleft(dict(**t.info(), state=reason, ms=self.now))

    def deadline(self, t):
        if t.position:
            return None
        if t.order:
            return t.order.ms + self.cfg.latency + self.cfg.ttl
        return t.start + self.cfg.window

    def schedule(self, t):
        at = self.deadline(t)
        if at is not None and (self.next_expiry is None or at < self.next_expiry):
            self.next_expiry = at

    def advance(self, ms):
        if ms < self.now:
            raise ValueError("Время в записи должно идти по возрастанию")
        if self.next_expiry is not None and ms > self.next_expiry:
            self.next_expiry = None
            expiring = sorted((self.deadline(t), t.mint) for t in self.active.values()
                              if not t.position)
            for at, mint in expiring:
                t = self.active[mint]
                if ms <= at:
                    self.schedule(t)
                    break
                self.now = at + 1
                if t.order:
                    self.finish(t, "cancel", "no_fill")
                else:
                    self.finish(t, "skip", "window")
        self.now = ms

    def gap(self):
        self.stats["gaps"] += 1
        for t in list(self.active.values()):
            if not t.position:
                self.finish(t, "cancel" if t.order else "skip", "gap")
            else:
                t.last = t.order = None
                t.position.worth = None
                self.log(t, "stale", "gap")

    def on(self, e: Event):
        self.advance(e.ms)
        if e.kind == "end":
            return
        if e.kind == "gap":
            self.gap()
            return
        if self.mint and self.mint != e.mint:
            return
        if e.mint in self.finished:
            return
        t = self.active.get(e.mint)
        if not t and e.kind != "create" and not (self.mint and e.kind in ("buy", "sell")):
            return  # In scanner mode a fresh create is mandatory.
        key = (e.sig, e.index)
        if key in self.seen:
            self.stats["dedup"] += 1
            return
        self.seen[key] = True
        if len(self.seen) > 50_000:
            del self.seen[next(iter(self.seen))]
        if not t:
            if len(self.active) >= 2048:
                self.stats["overflow"] += 1
                return
            t = Launch(e.mint, e.symbol or e.mint[:6], e.creator, e.ms, e.slot)
            self.active[e.mint] = t
            self.schedule(t)
            self.stats["launches"] += 1
        if e.slot < t.slot:
            self.stats["late"] += 1
            return
        if e.kind == "create":
            return
        t.slot = e.slot
        t.last = e
        if e.kind == "complete" or not e.rt:
            self.finish(t, "cancel" if t.order else "skip", "migration")
            return

        self.stats["trades"] += 1
        t.history.append(e.vs / e.vt)
        if t.position:
            self.manage(t, e)
            return

        if not t.creator:
            t.creator = e.creator
        if e.user == t.creator:
            if e.kind == "sell":
                self.finish(t, "cancel" if t.order else "skip", "creator_sell")
                return
        else:
            if e.kind == "buy":
                t.buyers.add(e.user)
                t.flow += e.amount
            else:
                t.flow -= e.amount

        if t.order:
            if t.flow < self.cfg.min_flow:
                self.finish(t, "cancel", "weak_flow")
            elif self.ready(t.order, e):
                self.enter(t, e)
        elif e.kind == "buy" and e.user != t.creator and len(t.buyers) >= self.cfg.buyers \
                and t.flow >= self.cfg.min_flow:
            self.signal(t, e)

    def ready(self, order, e):
        return e.ms >= order.ms + self.cfg.latency and e.slot > order.slot

    def signal(self, t, e):
        cfg = self.cfg
        busy = sum(1 for x in self.active.values() if x.position or x.order)
        if busy >= cfg.max_positions:
            self.finish(t, "skip", "capacity")
            return
        # Size from settled capital at cost. Never size from volatile paper gains.
        capital = cfg.balance + self.realized - self.unresolved_cost
        budget = min(cfg.size, capital * cfg.risk_pct // 100, self.cash - self.pending - cfg.tx_fee)
        if budget <= 0:
            self.finish(t, "skip", "cash")
            return
        q = buy(e, budget, cfg)
        if not q:
            self.finish(t, "skip", "liquidity")
            return
        t.order = Order(e.ms, e.slot, "flow", budget, q.units)
        self.pending += budget + cfg.tx_fee
        self.schedule(t)
        self.log(t, "signal", "flow", budget=budget, expected=q.units)

    def enter(self, t, e):
        order = t.order
        q = buy(e, order.budget, self.cfg)
        if not q:
            self.finish(t, "cancel", "liquidity")
            return
        if q.units * BPS < order.expected * (BPS - self.cfg.max_chase_bps):
            self.finish(t, "cancel", "chase")
            return
        cost = order.budget + self.cfg.tx_fee
        self.pending -= cost
        self.cash -= cost
        self.fees += q.fee + self.cfg.tx_fee
        t.position = Position(e.ms, cost, q.units)
        t.order = None
        self.mark(t, e)
        self.log(t, "buy", "flow", cost=cost, tokens=q.units, curve_fee=q.fee,
                 tx_fee=self.cfg.tx_fee, slip_tokens=q.haircut, wait_ms=e.ms-order.ms,
                 signal_ms=order.ms, vs=e.vs, vt=e.vt)

    def mark(self, t, e):
        p = t.position
        q = sell(e, p.tokens, self.cfg)
        p.worth = q.units - self.cfg.tx_fee if q else None
        if p.worth is not None:
            p.peak = max(p.peak, p.worth)
        return q

    def manage(self, t, e):
        p, cfg = t.position, self.cfg
        q = self.mark(t, e)
        if t.order:
            if q and self.ready(t.order, e) and self.cash - self.pending + p.worth >= 0:
                self.exit(t, e, q)
            return
        # No future tick is consulted. A timeout is detected on the first new quote.
        if p.worth is not None and p.worth * 100 <= p.cost * (100 - cfg.sl):
            reason = "stop"
        elif p.worth is not None and p.worth * 100 >= p.cost * (100 + cfg.tp):
            reason = "take"
        elif cfg.trail and p.worth is not None and p.peak > p.cost \
                and p.worth * 100 <= p.peak * (100 - cfg.trail):
            reason = "trail"
        elif e.ms >= p.opened + cfg.hold:
            reason = "timeout"
        else:
            return
        t.order = Order(e.ms, e.slot, reason)
        self.log(t, "exit_signal", reason, mark=p.worth)

    def exit(self, t, e, q):
        p, order = t.position, t.order
        net = p.worth - p.cost
        self.cash += p.worth
        self.realized += net
        self.fees += q.fee + self.cfg.tx_fee
        self.stats["wins"] += int(net > 0)
        self.curve.append((e.ms, self.realized))
        row = self.log(t, "sell", order.reason, pnl=net, pct=100*net/p.cost,
                       received=p.worth, cost=p.cost, tokens=p.tokens,
                       curve_fee=q.fee, tx_fee=self.cfg.tx_fee, slip_lamports=q.haircut,
                       hold_ms=e.ms-p.opened, wait_ms=e.ms-order.ms,
                       signal_ms=order.ms, vs=e.vs, vt=e.vt)
        self.closed.appendleft(row)
        t.position = t.order = None
        self.finish(t, None, order.reason)

    def snapshot(self):
        positions, watch = [], []
        estimate, stale, basis = self.cash, 0, 0
        for t in self.active.values():
            p = t.position
            if not p:
                watch.append(dict(**t.info(), state="pending" if t.order else "watch",
                                  ms=t.last.ms if t.last else t.start))
                continue
            basis += p.cost
            age = self.now - t.last.ms if t.last else None
            valid = age is not None and age <= self.cfg.stale and p.worth is not None
            if valid:
                estimate += p.worth
            else:
                stale += 1
            positions.append(dict(**t.info(), opened=p.opened, cost=p.cost, tokens=p.tokens,
                                  pnl=p.worth-p.cost if valid else None, quote_age=age,
                                  state=t.order.reason if t.order else "open",
                                  history=list(t.history)))
        unknown = stale + self.stats["unresolved"]
        return dict(ms=self.now, cash=self.cash, reserved=self.pending, realized=self.realized,
                    fees=self.fees, open_cost=basis, unresolved_cost=self.unresolved_cost,
                    unknown=unknown, equity=None if unknown else estimate,
                    stats=dict(self.stats), config=asdict(self.cfg), positions=positions,
                    watch=(watch[::-1] + list(self.last_launches))[:50],
                    actions=list(self.actions), closed=list(self.closed), curve=list(self.curve))
