"""Run with python3 -m sniper or bash run.sh."""
import argparse
import asyncio
from collections import Counter
from dataclasses import asdict
import math
import sys
import time
import zlib

from . import pump, tape, provider
from .timing import Timing, Metrics, PROFILES
from .compare import compare
from .engine import Engine
from .market import Event, Rules, SOL, lamports
from .panel import Panel


def parse(argv=None):
    p = argparse.ArgumentParser(prog="bash run.sh", description="Solana · Pump.fun · только виртуальные сделки")
    p.add_argument("mode", nargs="?", choices=("demo", "live", "replay", "setup", "compare"), default="demo")
    p.add_argument("path", nargs="?", help="путь для replay или HTTPS Base URL для setup")
    p.add_argument("--rpc", choices=("auto","quicknode","public"), default="auto")
    p.add_argument("--commitment", choices=("confirmed","processed"), default="confirmed")
    p.add_argument("--profile", choices=("fixed", *PROFILES), help="модель включения, не выбор RPC")
    p.add_argument("--fill", choices=("deadline","next"), help="последняя цена к сроку или следующая сделка")
    p.add_argument("--seed", type=int, help="повторяемость задержек")
    p.add_argument("--overhead-ms", type=int, help="дополнительное время до отправки на сторону")
    p.add_argument("--mint", help="наблюдать один mint с первой полученной сделки")
    p.add_argument("--duration", type=int, help="время live в секундах")
    p.add_argument("--speed", type=float, help="скорость demo/replay, 0 = мгновенно")
    p.add_argument("--open", action="store_true", help="открыть панель в браузере")
    p.add_argument("--serve", action="store_true", help="панель без открытия браузера")
    p.add_argument("--port", type=int, default=8765, help="порт панели, 0 = свободный")
    p.add_argument("--out", default="runs", help="каталог сессий")
    p.add_argument("--no-tape", action="store_true", help="не записывать поток событий")
    p.add_argument("--quiet", action="store_true", help="без печати отдельных сделок")
    g = p.add_argument_group("Модель исполнения и правила входа")
    for key, title in (
        ("balance", "начальный баланс, SOL"), ("size", "лимит сделки, SOL"),
        ("min_flow", "минимальный чистый приток, SOL"), ("buyers", "минимум покупателей"),
        ("risk_pct", "лимит вложения в процентах от капитала"),
        ("max_positions", "лимит открытых и ожидающих покупки"),
        ("window", "окно входа в мс"), ("latency", "задержка одной стороны в мс"),
        ("ttl", "ожидание покупки после задержки в мс"), ("stale", "срок актуальности цены в мс"),
        ("fee_bps", "комиссия кривой, б.п."), ("slip_bps", "доп. проскальзывание, б.п."),
        ("max_chase_bps", "лимит ухудшения входа, б.п."), ("tx_fee", "лампортов за сторону"),
        ("tp", "тейк-профит, %"), ("sl", "стоп-лосс, %"),
        ("trail", "отступ от пика после выхода в плюс, %, 0 = выкл."),
        ("hold", "лимит времени удержания в мс"),
    ):
        amount = key in ("balance", "size", "min_flow")
        flag = "--" + key.replace("_", "-")
        if key in ("window", "latency", "ttl", "hold", "stale"):
            flag += "-ms"
        default = getattr(Rules(), key)
        title = title.replace("%", "%%")
        g.add_argument(flag, dest=key, type=lamports if amount else int,
                       help=f"{title} ({default/SOL if amount else default})")
    args = p.parse_args(argv)
    if args.mode == "setup":
        return args
    if args.latency is not None and args.profile in PROFILES:
        p.error("--latency-ms задаёт фиксированную задержку, несовместимую с профилем")
    if (args.mode == "replay") != bool(args.path):
        p.error("replay требует путь к events.jsonl, для demo и live путь не нужен")
    if args.duration is not None and (args.mode not in ("live","compare") or args.duration <= 0):
        p.error("--duration задаётся для live и compare в целых секундах > 0")
    if args.speed is not None and (args.mode == "live" or args.speed < 0 or not math.isfinite(args.speed)):
        p.error("--speed задаётся для demo/replay, число ≥ 0")
    if not 0 <= args.port <= 65535:
        p.error("неверный порт")
    if args.mint and args.mode == "demo":
        p.error("--mint доступен для live и replay")
    args.serve |= args.open
    if args.speed is None:
        args.speed = 1 if args.serve else 0
    return args


def settings(args):
    params = {}
    source = args.mode
    previous = {}
    if args.mode == "replay":
        meta = tape.header(args.path)
        previous = meta.get("timing", {})
        if not isinstance(previous, dict):
            raise ValueError("Некорректная модель задержек")
        source, params = meta["source"], meta["config"]
        if not isinstance(params, dict):
            raise ValueError("Отсутствуют параметры исходной сессии")
        if meta.get("mint") and args.mint and args.mint != meta["mint"]:
            raise ValueError("Запись сделана для другого mint")
        args.mint = args.mint or meta.get("mint")
    if args.mint is not None and (not isinstance(args.mint, str) or not pump.valid_mint(args.mint)):
        raise ValueError("Неверный mint, нужен адрес Solana в base58")
    profile = args.profile or ("fixed" if args.latency is not None else
                               previous.get("profile", "mainnet" if args.mode == "live" else "fixed"))
    fill = args.fill or ("deadline" if args.profile in PROFILES else
                         previous.get("fill", "next" if profile == "fixed" else "deadline"))
    args.timing = Timing(profile, fill, args.seed if args.seed is not None else previous.get("seed",42),
                         args.overhead_ms if args.overhead_ms is not None else previous.get("overhead_ms",0))
    params.update({k: getattr(args, k) for k in vars(Rules()) if getattr(args, k) is not None})
    try:
        return source, Rules(**params)
    except TypeError as exc:
        raise ValueError("Некорректная конфигурация записи") from exc


def amount(value):
    return "н/д" if value is None else f"{value/SOL:.6f}"


class Session:
    def __init__(self, args, source, rules, journal, panel):
        self.args, self.source = args, source
        self.journal, self.panel = journal, panel
        self.bot = Engine(rules, self.action, args.mint, args.timing)
        self.metrics = Metrics()
        self.provider = "offline"
        self.received_ns = None
        self.latency_log = None
        self.counters = Counter()
        self.status = "starting"
        self.start = time.monotonic()
        self.last_print = self.last_save = self.last_render = self.start - 30

    def clock(self):
        return int((time.monotonic() - self.start) * 1000)

    def connection(self, status):
        self.status = status
        print(f"RPC  {status}", flush=True)

    def action(self, row):
        if row["action"] in ("buy","sell"):
            self.metrics.observe(row["action"]+"_wait_ms", row["wait_ms"])
            self.metrics.observe("quote_age_ms", row.get("quote_age_ms",0))
        if self.received_ns and row["action"] in ("signal","exit_signal"):
            elapsed = (time.monotonic_ns()-self.received_ns)/1e6
            self.metrics.observe("receive_to_signal_ms", elapsed)
            if self.latency_log:
                self.latency_log.write(tape.line(dict(
                    ms=row["ms"], action=row["action"], mint=row["mint"], slot=row["slot"],
                    signature=row["signature"], index=row["event_index"],
                    receive_to_signal_ms=round(elapsed, 3),
                    model_ms=row.get("model_ms", self.bot.cfg.latency))))
        self.journal.action(row)
        if self.args.quiet or (not self.args.mint and row["action"] not in
                               ("buy", "sell", "unresolved", "cancel")):
            return
        output = f"{row['ms']/1000:7.2f}s  {row['action']:10} {row['symbol']:<12} {row['reason']}"
        if "wait_ms" in row:
            output += f"  {row['wait_ms']} мс · возраст цены {row.get('quote_age_ms',0)} мс"
        if "pnl" in row:
            output += f"  {row['pnl']/SOL:+.6f} SOL ({row['pct']:+.2f}%)"
        if self.args.mint and row["action"] in ("sell", "skip", "cancel", "unresolved"):
            output += "  · Наблюдение за этим mint завершено"
        print(output, flush=True)

    def publish(self, final=False):
        now = time.monotonic()
        if not final and now - self.last_render < (.25 if self.panel else 2):
            return
        self.last_render = now
        bot = self.bot
        state = dict(**bot.snapshot(), source=self.source, mode=self.args.mode,
                     status=self.status, feed=dict(self.counters), mint=self.args.mint,
                     session=self.journal.path.name, done=final, provider=self.provider, commitment=self.args.commitment if self.args.mode=="live" else None,
                     timing=asdict(self.args.timing), metrics=self.metrics.report())
        if self.panel:
            self.panel.update(state)
        if final or now - self.last_save >= 2:
            self.last_save = now
            self.journal.snapshot(state)
        if final or (self.args.mode == "live" and now - self.last_print >= 10):
            self.last_print = now
            if state['metrics']:
                print("мс p50/p95  " + "  ".join(f"{k} {v['p50']}/{v['p95']}" for k,v in state['metrics'].items()))
            print(f"[{self.status}]  RPC {self.counters['notifications']}  "
                  f"запуски {bot.stats['launches']}  сделки рынка {bot.stats['trades']}  "
                  f"куплено {bot.stats['buy']}  закрыто {bot.stats['sell']}  "
                  f"открыто {len(state['positions'])}  без оценки {state['unknown']}\n"
                  f"Свободно {amount(bot.cash-bot.pending)} SOL  "
                  f"реализовано {bot.realized/SOL:+.6f} SOL  "
                  f"оценка капитала {amount(state['equity'])} SOL", flush=True)

    async def live(self):
        self.provider, url = provider.endpoint(self.args.rpc)
        print(f"Источник {self.provider} · {self.args.commitment}", flush=True)

        def received(event, ns):
            self.received_ns = ns

        stream = pump.stream(url, self.args.mint, self.clock, self.counters, self.connection,
                             commitment=self.args.commitment, observe=self.metrics.observe,
                             received=received)

        async def consume():
            async for event in stream:
                started = time.monotonic_ns()
                self.accept(event)
                self.metrics.observe("decision_log_ms", (time.monotonic_ns()-started)/1e6)
                self.received_ns = None

        self.latency_log = (self.journal.path/"signals.jsonl").open("x", encoding="utf-8", buffering=1)
        task = asyncio.create_task(consume())
        try:
            while not task.done():
                await asyncio.wait([task], timeout=.01 if self.args.timing.fill == "deadline" else .25)
                self.bot.advance(self.clock())
                self.publish()
                if self.args.duration and self.clock() >= self.args.duration * 1000:
                    break
            if task.done():
                await task
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.latency_log.close()
            await stream.aclose()

    def accept(self, event):
        self.bot.on(event)
        self.journal.event(event)

    async def playback(self):
        self.status = "playing"
        events = tape.demo() if self.args.mode == "demo" else tape.replay(self.args.path)
        speed = self.args.speed
        for i, event in enumerate(events):
            if speed:
                while (delay := event.ms / speed - self.clock()) > 0:
                    self.bot.advance(min(event.ms, int(self.clock() * speed)))
                    self.publish()
                    await asyncio.sleep(min(.2, delay / 1000))
            elif i % 1000 == 0:
                await asyncio.sleep(0)
            if event.kind == "end":
                self.bot.advance(event.ms)
                break
            self.accept(event)
            self.publish()

    async def run(self):
        t = self.args.timing
        ms = PROFILES.get(t.profile)
        detail = f"p50/p95 {ms[0]}/{ms[1]}" if ms else str(self.bot.cfg.latency)
        print(f"Модель {t.profile} · {detail} мс + {t.overhead_ms} мс · {t.fill} · seed {t.seed}")
        print(f"PAPER ONLY · {self.args.mode} ({self.source}) · "
              f"старт {amount(self.bot.cfg.balance)} SOL\nСессия   {self.journal.path}", flush=True)
        self.publish()
        if self.panel:
            self.panel.start(self.args.open)
        try:
            if self.args.mode == "live":
                await self.live()
            else:
                await self.playback()
            self.status = "finished"
        except asyncio.CancelledError:
            self.status = "stopped"
            raise
        except Exception:
            self.status = "error"
            raise
        finally:
            if self.status != "error":
                self.accept(Event(self.bot.now, "end"))
            self.publish(final=True)
        if self.args.mode == "live" and not self.counters["notifications"]:
            print("Нет уведомлений RPC за сессию. Проверь соединение и активность mint.", flush=True)
        if self.panel:
            print("Результаты в панели. Для выхода нажми Ctrl+C.", flush=True)
            await asyncio.Event().wait()


def main():
    args = parse()
    panel = journal = None
    try:
        if sys.version_info < (3, 11):
            raise ValueError("Нужен Python 3.11+")
        if args.mode == "setup":
            provider.setup(args.path)
            return 0
        if args.mode in ("live","compare"):
            try:
                from websockets.asyncio.client import connect  # noqa: F401
            except ImportError as exc:
                raise ValueError("Запусти bash run.sh live для установки websockets") from exc
        source, rules = settings(args)
        if args.mode == "compare":
            asyncio.run(compare(args))
            return 0
        panel = Panel(args.port) if args.serve else None
        meta = dict(schema=1, source=source, mint=args.mint, config=asdict(rules))
        if args.mode == "live":
            meta.update(provider=provider.endpoint(args.rpc)[0], commitment=args.commitment)
        if args.timing != Timing():
            meta["timing"] = asdict(args.timing)
        journal = tape.Journal(args.out, args.mode, meta, not args.no_tape)
        session = Session(args, source, rules, journal, panel)
        asyncio.run(session.run())
        if args.mode == "live" and not session.counters["notifications"]:
            return 2
    except KeyboardInterrupt:
        print("\nОстановлено.")
    except (OSError, EOFError, zlib.error, ValueError, KeyError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 2
    finally:
        if journal:
            journal.close()
        if panel:
            panel.close()


if __name__ == "__main__":
    sys.exit(main())
