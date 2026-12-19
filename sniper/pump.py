"""Pump.fun Anchor events from successful Solana logsSubscribe notifications.

Schema: https://github.com/pump-fun/pump-public-docs/blob/main/idl/pump.json
Only the emitting program's own data is accepted. No transaction-building API.
"""
import asyncio
import base64
from collections import Counter
import json
import re
import struct
import time

from .market import Event

PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
ENDPOINT = "wss://api.mainnet-beta.solana.com"
CREATE = bytes([27, 114, 169, 77, 222, 235, 99, 118])
TRADE = bytes([189, 219, 127, 211, 78, 230, 97, 238])
COMPLETE = bytes([95, 114, 97, 156, 212, 46, 152, 8])
MIGRATION = bytes([189, 233, 93, 185, 92, 148, 234, 148])
ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
SOL_MINTS = {"1" * 32, "So11111111111111111111111111111111111111112"}
FRAME = re.compile(r"Program ([1-9A-HJ-NP-Za-km-z]{32,44}) (invoke \[(\d+)\]|success|failed:.*)$")


def b58(data):
    n = int.from_bytes(data, "big")
    result = ""
    while n:
        n, digit = divmod(n, 58)
        result = ALPHABET[digit] + result
    return "1" * (len(data) - len(data.lstrip(b"\0"))) + result


def valid_mint(s):
    if not 32 <= len(s) <= 44 or any(c not in ALPHABET for c in s):
        return False
    n = 0
    for c in s:
        n = n * 58 + ALPHABET.index(c)
    return (n.bit_length() + 7) // 8 + len(s) - len(s.lstrip("1")) == 32


class Reader:
    def __init__(self, data):
        self.data = data
        self.i = 8

    @property
    def left(self):
        return len(self.data) - self.i

    def take(self, size):
        if size > self.left:
            raise ValueError("truncated event")
        self.i += size
        return self.data[self.i-size:self.i]

    def key(self):
        return b58(self.take(32))

    def string(self):
        size, = struct.unpack("<I", self.take(4))
        return self.take(size).decode("utf-8")

    def numbers(self, fmt):
        return struct.unpack("<" + fmt, self.take(struct.calcsize("<" + fmt)))


def decode(data, counters, **meta):
    """Read common fields and distinguish legacy native SOL from newer custom pairs."""
    tag, r = data[:8], Reader(data)
    if tag == CREATE:
        r.string()
        symbol = "".join(c for c in r.string() if c.isprintable())[:20]
        r.string()
        mint = r.key()
        r.take(32)
        user = r.key()
        creator = r.key() if r.left else user
        timestamp = 0
        if r.left:
            timestamp, _, initial_sol, _, _ = r.numbers("qQQQQ")
            if r.left:
                r.take(32)  # token_program
                if r.left:
                    r.take(1)  # mayhem
                if r.left:
                    r.take(1)  # cashback
                if r.left and r.key() not in SOL_MINTS:
                    counters["non_sol"] += 1
                    return
            if not initial_sol:
                counters["non_sol"] += 1
                return
        return Event(kind="create", mint=mint, symbol=symbol, user=user, creator=creator,
                     chain_ts=timestamp, **meta)
    if tag in (COMPLETE, MIGRATION):
        r.take(32)
        return Event(kind="complete", mint=r.key(), **meta)
    if tag != TRADE:
        return
    mint = r.key()
    amount, _, side = r.numbers("QQB")
    user = r.key()
    timestamp, vs, vt, rs, rt = r.numbers("qQQQQ")
    if side > 1:
        raise ValueError("bad direction")

    creator = ""
    if r.left:
        r.take(32 + 16)  # fee_recipient, bps, fee
    if r.left:
        creator = r.key()
        r.take(16)  # creator fee
    if r.left:
        r.take(1 + 32)  # volume tracking
    if r.left:
        r.string()  # instruction name
    for size in (1, 16, 16):  # mayhem, cashback, buyback
        if r.left:
            r.take(size)
    if r.left:
        count, = r.numbers("I")
        r.take(count * 34)  # Shareholder = pubkey + u16
    if r.left:
        if r.key() not in SOL_MINTS:
            counters["non_sol"] += 1
            return
        quote, vq, rq = r.numbers("QQQ")
        if vq:  # New events also expose the generic quote fields.
            amount, vs, rs = quote, vq, rq
    if not vs:
        counters["non_sol"] += 1
        return
    return Event(kind="buy" if side else "sell", mint=mint, amount=amount, user=user,
                 creator=creator, vs=vs, vt=vt, rs=rs, rt=rt, chain_ts=timestamp, **meta)


def notification(message, ms, counters: Counter):
    """Discard failed transactions, truncated logs and rolled-back inner calls."""
    if message.get("method") != "logsNotification":
        return []
    counters["notifications"] += 1
    result = message["params"]["result"]
    slot, tx = result["context"]["slot"], result["value"]
    if tx["err"] is not None:
        counters["failed_tx"] += 1
        return []

    output, frames = [], []
    for i, line in enumerate(tx["logs"]):
        if line.startswith("Log truncated"):
            counters["truncated"] += 1
            return []
        if line.startswith("Program data: "):
            if frames and frames[-1][0] == PROGRAM:
                try:
                    event = decode(base64.b64decode(line[14:], validate=True), counters,
                                   ms=ms, slot=slot, sig=tx["signature"], index=i)
                except (ValueError, struct.error):
                    counters["malformed"] += 1
                    continue
                if event:
                    frames[-1][1].append(event)
            continue
        match = FRAME.fullmatch(line)
        if not match:
            continue
        program, status, depth = match.groups()
        if depth:
            if int(depth) != len(frames) + 1:
                counters["bad_stack"] += 1
                return []
            frames.append((program, []))
        elif frames and program == frames[-1][0]:
            _, inner = frames.pop()
            if status == "success":
                (frames[-1][1] if frames else output).extend(inner)
        elif frames:
            counters["bad_stack"] += 1
            return []
    if frames:
        counters["truncated"] += 1
        return []
    counters["decoded"] += len(output)
    return output


def request(mint=None, commitment="confirmed"):
    return {"jsonrpc": "2.0", "id": 1, "method": "logsSubscribe",
            "params": [{"mentions": [mint or PROGRAM]}, {"commitment": commitment}]}


class FeedError(Exception):
    pass


async def stream(url, mint, clock, counters, status, *, commitment="confirmed",
                 observe=None, received=None):
    from websockets.asyncio.client import connect
    from websockets.exceptions import WebSocketException

    class Direct(connect):
        def process_redirect(self, exc):
            return exc  # Credentials must stay on the configured host.

    backoff = 1
    while True:
        status("connecting")
        started = time.monotonic_ns()
        try:
            async with Direct(url, open_timeout=10, close_timeout=2, ping_interval=15,
                               ping_timeout=15, max_size=2**22, max_queue=128) as ws:
                if observe:
                    observe("connect_ms", (time.monotonic_ns()-started)/1e6)
                sent = time.monotonic_ns()
                await ws.send(json.dumps(request(mint, commitment)))
                ack = json.loads(await asyncio.wait_for(ws.recv(), 10))
                if not isinstance(ack, dict) or ack.get("id") != 1 or type(ack.get("result")) is not int:
                    raise FeedError("subscription_rejected")
                if observe:
                    observe("subscribe_ms", (time.monotonic_ns()-sent)/1e6)
                last_ping = 0
                status("subscribed")
                while True:
                    # A single mint can stay quiet. WebSocket pings check it separately.
                    data = await asyncio.wait_for(ws.recv(), None if mint else 35)
                    arrived = time.monotonic_ns()
                    ms = clock()
                    msg = json.loads(data)
                    if not isinstance(msg, dict) or "error" in msg:
                        raise FeedError("rpc_error")
                    if msg.get("params", {}).get("subscription") != ack["result"]:
                        continue
                    backoff = 1
                    events = notification(msg, ms, counters)
                    if observe:
                        observe("decode_ms", (time.monotonic_ns()-arrived)/1e6)
                        if ws.latency and ws.latency != last_ping:
                            last_ping = ws.latency
                            observe("ping_rtt_ms", 1000*last_ping)
                    for event in events:
                        if not mint or event.mint == mint:
                            if received:
                                received(event, arrived)
                            yield event
        except (OSError, EOFError, TimeoutError, WebSocketException, FeedError,
                KeyError, ValueError, TypeError, AttributeError) as exc:
            if getattr(getattr(exc, "response", None), "status_code", None) in (401, 403):
                raise ValueError("Доступ к RPC отклонён. Проверь токен и ограничения провайдера.") from None
            # Do not print exception text or URLs: RPC query strings may carry keys.
            label = str(exc) if isinstance(exc, FeedError) else type(exc).__name__
            counters["disconnects"] += 1
            status(f"retry {backoff}s ({label})")
            yield Event(clock(), "gap")
            await asyncio.sleep(backoff)
            backoff = min(30, backoff * 2)
