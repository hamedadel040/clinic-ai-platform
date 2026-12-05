#!/usr/bin/env python3
"""One-shot WhatsApp worker run — every tenant, one cycle each.

Usage (from services/backend/):

    python scripts/run_worker.py [--tenant-id <uuid>] [--limit N]

Runs the same cycle ``POST /api/jobs/run`` runs per clinic (pending
webhook events, then queued WhatsApp delivery) — but without the HTTP
layer or the job runner, so it can be the command of a Railway Cron
service, a systemd timer, or a plain cron line:

    */10 * * * * cd /app && python scripts/run_worker.py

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
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402

from app.core.db import SessionLocal  # noqa: E402
from app.modules.ai.agents.clinic.models import Clinic  # noqa: E402
from app.modules.conversations.worker import run_worker_cycle  # noqa: E402


async def _main() -> dict:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-id", default=None, help="only this tenant")
    parser.add_argument("--limit", type=int, default=None,
                        help="max queued WhatsApp messages per tenant")
    args = parser.parse_args()
    tenants: list[uuid.UUID] = []
    if args.tenant_id:
        tenants = [uuid.UUID(args.tenant_id)]
    else:
        async with SessionLocal() as session:
            rows = (await session.execute(select(Clinic.tenant_id))).scalars().all()
        tenants = list(dict.fromkeys(rows))
    summary: dict = {"tenants": len(tenants), "results": []}
    for tenant_id in tenants:
        async with SessionLocal() as session:
            cycle = await run_worker_cycle(
                session, tenant_id, outbound_limit=args.limit
            )
        summary["results"].append({"tenant_id": str(tenant_id), **cycle})
    return summary


if __name__ == "__main__":
    print(json.dumps(asyncio.run(_main()), ensure_ascii=False))
