"""Read-only, same-host comparison of arrivals of identical Pump events."""
import asyncio
from collections import Counter
import json
from pathlib import Path
import time
from uuid import uuid4

from . import provider, pump
from .timing import Metrics, percentiles


def differences(public, quick):
    keys = sorted(public.keys() & quick.keys())
    delta = [(public[k]-quick[k])/1e6 for k in keys]
    return dict(paired_ms=percentiles(delta), quicknode_first=sum(d>0 for d in delta),
                public_first=sum(d<0 for d in delta),
                public_only=len(public)-len(keys), quicknode_only=len(quick)-len(keys))


async def compare(args):
    names = ("public", "quicknode")
    urls = {n: provider.endpoint(n)[1] for n in names}
    folder = Path(args.out) / ("compare-"+uuid4().hex[:10])
    folder.mkdir(parents=True)
    stats = {n: Counter() for n in names}
    metrics = {n: Metrics() for n in names}
    samples = {n: {} for n in names}
    ready = {n: asyncio.Event() for n in names}
    start = None

    async def collect(n):
        def status(label):
            print(n, label, flush=True)
            if label == "subscribed":
                ready[n].set()
            else:
                ready[n].clear()

        def seen(e, timestamp):
            if start is not None and timestamp >= start:
                samples[n].setdefault((e.sig, e.index, e.slot), timestamp)

        async for _ in pump.stream(urls[n], args.mint, lambda: time.monotonic_ns()//10**6,
                                   stats[n], status, commitment=args.commitment,
                                   observe=metrics[n].observe, received=seen):
            pass

    tasks = [asyncio.create_task(collect(n)) for n in names]
    try:
        async with asyncio.timeout(30):
            while not all(x.is_set() for x in ready.values()):
                for task in tasks:
                    if task.done():
                        await task
                await asyncio.sleep(.05)
        start = time.monotonic_ns()
        print(f"Оба RPC подключены. Сравнение {args.duration or 60} с", flush=True)
        await asyncio.sleep(args.duration or 60)
        for task in tasks:
            if task.done():
                await task
    except TimeoutError:
        raise ValueError("Нет двух активных подписок. Проверь токен и доступ к RPC.") from None
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    report = dict(commitment=args.commitment, duration_s=args.duration or 60,
                  **differences(samples["public"], samples["quicknode"]),
                  transport={n: metrics[n].report() for n in names}, counters=stats)
    with (folder/"pairs.jsonl").open("w") as out:
        for key in sorted(samples["public"].keys() | samples["quicknode"].keys()):
            row = dict(signature=key[0], index=key[1], slot=key[2])
            for n in names:
                if key in samples[n]:
                    row[n+"_ms"] = round((samples[n][key]-start)/1e6, 3)
            out.write(json.dumps(row)+"\n")
    (folder/"report.json").write_text(json.dumps(report, indent=2))
    print(folder, json.dumps(report, indent=2))
    print("paired_ms = public − QuickNode. Плюс означает, что QuickNode получил событие раньше.")
    if not report["paired_ms"]["n"]:
        raise ValueError("Нет общих событий. Сравнение недоступно.")
