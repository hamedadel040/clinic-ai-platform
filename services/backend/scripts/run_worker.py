#!/usr/bin/env python3
"""WhatsApp worker — one-shot run, or a long-running loop.

One-shot (default, from services/backend/):

    python scripts/run_worker.py [--tenant-id <uuid>] [--limit N]

Runs the same cycle ``POST /api/jobs/run`` runs per clinic (pending
webhook events, then queued WhatsApp delivery) — but without the HTTP
layer or the job runner, so it can be the command of a Railway Cron
service, a systemd timer, or a plain cron line:

    */10 * * * * cd /app && python scripts/run_worker.py

Loop mode (a long-running service instead of a cron call):

    python scripts/run_worker.py --loop [--interval 20]

Runs one cycle every ``--interval`` seconds (15–30 s; default 20 s)
until SIGINT / SIGTERM. This is the low-latency path: inbound
webhooks only queue today (``processing_status='pending'``) and the
agent fan-out / outbound delivery happen only in the drain cycle, so
with the 5-minute Railway jobs-cron an inbound message can wait up to
5 minutes for its reply. The loop cuts that to one interval. The
loop is a *second* consumer of the same queues — safe to run
alongside the cron, because the worker claims each row atomically
(one UPDATE wins; the loser finds nothing to do).

``--max-cycles N`` bounds a loop run (used by tests and dry runs);
without it the loop runs until stopped. Each cycle prints one JSON
summary line; stopping prints a final ``{"stopped": ...}`` line and
exits 0. A cycle that fails for one tenant never stops the loop —
the per-tenant error is in that cycle's summary.

Prints one JSON summary line and exits 0 unless the database itself
is unreachable. WhatsApp credentials come from each tenant's
Integration row, else the WHATSAPP_ACCESS_TOKEN /
WHATSAPP_PHONE_NUMBER_ID env fallback (see .env.example). No
credentials → the tenant's messages stay queued and are reported,
never failed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import signal
import sys
import uuid
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402

from app.core.db import SessionLocal  # noqa: E402
from app.modules.ai.agents.clinic.models import Clinic  # noqa: E402
from app.modules.conversations.worker import run_worker_cycle  # noqa: E402

#: Loop cadence: one drain cycle every 15–30 s (default 20 s). Below
#: 15 s the worker would mostly re-scan empty queues; above 30 s it
#: stops being the low-latency path the loop exists for.
LOOP_INTERVAL_DEFAULT_SECONDS = 20
LOOP_INTERVAL_MIN_SECONDS = 15
LOOP_INTERVAL_MAX_SECONDS = 30


def _interval_seconds(value: str) -> int:
    """argparse type: a loop interval inside the 15–30 s band."""
    try:
        seconds = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an integer: {value!r}") from None
    if not LOOP_INTERVAL_MIN_SECONDS <= seconds <= LOOP_INTERVAL_MAX_SECONDS:
        raise argparse.ArgumentTypeError(
            f"loop interval must be {LOOP_INTERVAL_MIN_SECONDS}–"
            f"{LOOP_INTERVAL_MAX_SECONDS} seconds, got {seconds}"
        )
    return seconds


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="run_worker.py", description=__doc__)
    parser.add_argument("--tenant-id", default=None, help="only this tenant")
    parser.add_argument("--limit", type=int, default=None,
                        help="max queued WhatsApp messages per tenant")
    parser.add_argument("--loop", action="store_true",
                        help="run cycles forever until SIGINT/SIGTERM")
    parser.add_argument("--interval", type=_interval_seconds,
                        default=LOOP_INTERVAL_DEFAULT_SECONDS,
                        help=f"seconds between loop cycles "
                             f"({LOOP_INTERVAL_MIN_SECONDS}–"
                             f"{LOOP_INTERVAL_MAX_SECONDS}, "
                             f"default {LOOP_INTERVAL_DEFAULT_SECONDS})")
    parser.add_argument("--max-cycles", type=int, default=None,
                        help="stop the loop after N cycles "
                             "(tests / dry runs; default: run until stopped)")
    return parser.parse_args(argv)


async def _list_tenants(tenant_id: uuid.UUID | None) -> list[uuid.UUID]:
    if tenant_id is not None:
        return [tenant_id]
    async with SessionLocal() as session:
        rows = (await session.execute(select(Clinic.tenant_id))).scalars().all()
    return list(dict.fromkeys(rows))


async def _run_once(
    *,
    tenant_id: uuid.UUID | None = None,
    limit: int | None = None,
) -> dict:
    """One worker cycle for every tenant (or one tenant). Never raises
    for a per-tenant failure — the error lands in that tenant's entry,
    exactly like ``POST /api/jobs/run``."""
    tenants = await _list_tenants(tenant_id)
    summary: dict = {"tenants": len(tenants), "results": []}
    for tid in tenants:
        try:
            async with SessionLocal() as session:
                cycle = await run_worker_cycle(
                    session, tid, outbound_limit=limit
                )
        except Exception as exc:  # noqa: BLE001 — one tenant must not stop the batch
            cycle = {"error": str(exc)[:200]}
        summary["results"].append({"tenant_id": str(tid), **cycle})
    return summary


async def run_loop(
    *,
    tenant_id: uuid.UUID | None = None,
    limit: int | None = None,
    interval_s: float = LOOP_INTERVAL_DEFAULT_SECONDS,
    max_cycles: int | None = None,
    stop_event: asyncio.Event | None = None,
    on_cycle: Callable[[int, dict], None] | None = None,
    cycle_fn: Callable[[], Coroutine[Any, Any, dict]] | None = None,
) -> dict:
    """Run worker cycles until stopped.

    Stops when ``max_cycles`` cycles ran, when ``stop_event`` is set
    (SIGINT/SIGTERM in the CLI), or when the task is cancelled.
    Returns ``{"cycles": N, "stopped": <reason>, "last": <last cycle
    summary>}``. ``on_cycle`` (if given) is called as
    ``on_cycle(cycle_index, summary)`` after each cycle — the CLI
    uses it to print the per-cycle JSON line. ``cycle_fn`` (tests)
    replaces the real one-tenant-sweep cycle. A failed cycle never
    stops the loop.
    """
    if interval_s < 0:
        raise ValueError(f"interval_s must be >= 0, got {interval_s}")
    if max_cycles is not None and max_cycles < 0:
        raise ValueError(f"max_cycles must be >= 0, got {max_cycles}")
    stop = stop_event or asyncio.Event()
    run_one = cycle_fn or (lambda: _run_once(tenant_id=tenant_id, limit=limit))
    cycles = 0
    last: dict = {"tenants": 0, "results": []}
    reason = "stop_requested" if stop.is_set() else "cancelled"
    try:
        while not stop.is_set():
            if max_cycles is not None and cycles >= max_cycles:
                reason = "max_cycles"
                break
            last = await run_one()
            cycles += 1
            if on_cycle is not None:
                on_cycle(cycles, last)
            if max_cycles is not None and cycles >= max_cycles:
                reason = "max_cycles"
                break
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval_s)
            except TimeoutError:
                continue
            reason = "stop_requested"
            break
    except asyncio.CancelledError:
        reason = "cancelled"
        raise
    return {"cycles": cycles, "stopped": reason, "last": last}


async def _main() -> dict:
    args = _parse_args()
    tenant_id = uuid.UUID(args.tenant_id) if args.tenant_id else None
    if not args.loop:
        return await _run_once(tenant_id=tenant_id, limit=args.limit)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError, ValueError):
            pass  # non-Unix / non-main-thread: KeyboardInterrupt still stops us
    state: dict = {"cycles": 0, "last": {}}

    def _emit(n: int, summary: dict) -> None:
        state["cycles"] = n
        state["last"] = summary
        print(json.dumps({"cycle": n, **summary}, ensure_ascii=False), flush=True)

    try:
        return await run_loop(
            tenant_id=tenant_id,
            limit=args.limit,
            interval_s=args.interval,
            max_cycles=args.max_cycles,
            stop_event=stop,
            on_cycle=_emit,
        )
    except KeyboardInterrupt:
        return {"cycles": state["cycles"], "stopped": "interrupted",
                "last": state["last"]}


if __name__ == "__main__":
    print(json.dumps(asyncio.run(_main()), ensure_ascii=False))
