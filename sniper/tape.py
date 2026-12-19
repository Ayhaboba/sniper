"""Deterministic scenarios and streaming input/output for isolated sessions."""
from dataclasses import asdict
from datetime import datetime, timezone
import gzip
import json
from pathlib import Path
import random
from uuid import uuid4

from .market import Event, SOL
from .pump import b58


def demo():
    """Scripted liquidity paths exercise the engine. They aren't a backtest."""
    rng = random.Random(42)
    tape = []
    # Seconds, symbol, cumulative external SOL on the curve after each half second.
    paths = [
        (0, "ORBIT", [1.0, 1.2, 2, 3.1, 4.2, 5.5, 5.1, 4.8]),
        (2, "PEBBLE", [1.1, 1.3, 1.7, 1.4, .7, .18, .22, .28]),
        (4, "KITE", [1.1, 3.8, 4.2, 4.5]),
        (6, "PULSE", [1, 1.1, 1.9, 2.8, 3.25, 2.6, 1.8, 1.9, 2.1]),
        (8, "DUST", [.85, .3]),
        (10, "NIMBUS", [1.1, 1.3] + [1.4, 1.5, 1.45, 1.6] * 15),
        (12, "MOSS", [1.1, 1.25, 1.5, .45, .22, .16, .1]),
        (14, "ECHO", []),
        (17, "RIPPLE", [1.05, 1.17, 1.6, 2.65, 3.1, 4.8, 4.6, 4.4]),
        (20, "LIMA", [1.1, 1.2, 1.5, 2.1, .25, .21, .24]),
        (24, "TIDE", [1.1, 1.3, 1.6, 2.3, 3.1, 2.8, 1.7, 1.9, 2.05]),
        (27, "MICA", [1.13, 1.25, 1.7]),   # Deliberate loss of fresh quotes
        (31, "NOVA", [1.1, 1.2, 1.8, 3.1, 4.5, 4.9, 5.25]),
    ]
    for start, symbol, path in paths:
        mint, creator = b58(rng.randbytes(32)), b58(rng.randbytes(32))
        ms = start * 1000
        tape.append(Event(ms, "create", mint, 1000 + ms//400, f"{symbol}-create",
                          symbol=symbol, creator=creator))
        previous = 0
        for i, value in enumerate([.30, .6, .9] + path):
            ms += 500
            balance = round(value * SOL)
            vs = 30 * SOL + balance
            vt = (30 * SOL * 1_073_000_000_000_000) // vs
            actor = creator if symbol == "DUST" and i == 4 else b58(rng.randbytes(32))
            tape.append(Event(ms, "buy" if balance > previous else "sell", mint,
                              1000 + ms//400, f"{symbol}-{i}", user=actor,
                              amount=abs(balance-previous), vs=vs, vt=vt, rs=balance,
                              rt=vt-279_900_000_000_000))
            previous = balance
    tape.sort(key=lambda x: x.ms)
    yield from tape
    yield Event(tape[-1].ms + 500, "end")


def open_tape(path):
    reader = gzip.open if str(path).endswith(".gz") else open
    return reader(path, "rt", encoding="utf-8")


def header(path):
    with open_tape(path) as src:
        meta = json.loads(src.readline())
    if not isinstance(meta, dict) or meta.get("schema") != 1 or meta.get("source") not in ("demo", "live"):
        raise ValueError("Неподдерживаемая версия записи")
    return meta


def replay(path):
    with open_tape(path) as src:
        next(src)  # session header
        end = False
        for n, line in enumerate(src, 2):
            try:
                if end:
                    raise ValueError("данные после end")
                event = Event(**json.loads(line))
            except (ValueError, TypeError) as exc:
                raise ValueError(f"Некорректная запись, строка {n} ({exc})") from exc
            end = event.kind == "end"
            yield event
        if not end:
            raise ValueError("Запись неполная, отсутствует end. Результат предварительный.")


def line(item):
    return json.dumps(item, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n"


class Journal:
    def __init__(self, root, mode, meta, tape=True):
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.path = Path(root) / f"{stamp}-{mode}-{uuid4().hex[:6]}"
        self.path.mkdir(parents=True, exist_ok=False)
        self.events = (self.path / "events.jsonl").open("x", encoding="utf-8") if tape else None
        if self.events:
            self.events.write(line(meta))
        self.actions = (self.path / "actions.jsonl").open("x", encoding="utf-8", buffering=1)

    def event(self, e):
        if self.events:
            self.events.write(line(asdict(e)))

    def action(self, item):
        self.actions.write(line(item))

    def snapshot(self, state):
        if self.events:
            self.events.flush()
        tmp = self.path / "state.tmp"
        tmp.write_text(line(state), encoding="utf-8")
        tmp.replace(self.path / "summary.json")

    def close(self):
        if self.events:
            self.events.close()
        self.actions.close()
