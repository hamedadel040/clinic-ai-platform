# Clinic AI Platform

One monorepo for Hamed's clinic AI receptionist product: a clinic dashboard,
a FastAPI backend with a unified inbox and a clinic AI agent, and shared
types/constants.

## Layout

```text
apps/dashboard/      Base44 TanStack Start dashboard (React 19, JS)
                     — clinic dashboard, appointments, inbox, agent settings,
                       simulator, WhatsApp webhook. 7 P0 fixes from the
                       2026-12-05 audit applied (see apps/dashboard/P0-FIXES.md).
services/backend/    FastAPI backend — unified inbox module (verbatim copy from
                     repo 7ari9aa-bot/system-sales @ a6771372) plus a NEW
                     clinic agent kind ("clinic") ported from the store
                     customer agent's discipline (grounding ledger, two-part
                     prompt, handover, turn deadline). Vision dropped.
packages/shared/     Shared constants: appointment statuses, channels,
                     handoff reasons (single source of truth for both sides).
```

## Run locally

### Dashboard

```bash
cd apps/dashboard
npm ci
npm run build        # -> dist/client + dist/server (Cloudflare Worker)
npm run dev          # local dev via Base44: base44 dev
```

The dashboard is a Base44 app: `base44 login` once per machine,
`base44 link` once per clone, `base44 deploy` to publish.

### Backend

```bash
cd services/backend
python3 -m venv /tmp/venv-clinic
source /tmp/venv-clinic/bin/activate
pip install -r requirements.txt
cp .env.example .env   # fill in LLM_* to enable the agent
python scripts/seed_dev_clinic.py
uvicorn app.main:app --reload --port 8000
```

Without `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` the agent chat
endpoint answers 503 instead of pretending to answer. See
`services/backend/README.md` for endpoints, env vars and known gaps.

## Deploy targets

- **Dashboard** — Vercel, from this repo, root `apps/dashboard`.
  Note: the dashboard was built for Base44/Cloudflare Workers
  (`dist/server` is a Worker). On Vercel it builds and serves the
  static client; server functions need a Vercel adapter to run there.
- **Backend** — Railway, from this repo, root `services/backend`.
  Needs `DATABASE_URL` (Supabase Postgres) and the `LLM_*` env vars.
- **Database** — Supabase Postgres, project `hamedadel040's Project`
  (`prbfmxxgzelbpzphndoc`, eu-west-1). Migrations live in
  `services/backend/migrations/`; the inbox read model needs Postgres
  (`->>` JSON operators, `timestamptz`, `LATERAL`).

## Secrets

No secrets are committed anywhere in this repo. WhatsApp/Meta tokens,
LLM keys and database passwords come from the platform secret stores
(Base44 secrets, Vercel env vars, Railway variables, Supabase dashboard).

## History

Assembled 2026-12-05 from three verbatim copies: the Base44 clinic
dashboard (`exotic-clinic-flow-mate`), the production inbox module and
the store customer agent (both from `7ari9aa-bot/system-sales` @
`a6771372`). Audit: `~/workspace/dashboard-review/AUDIT.md`.
Clinic-agent plan: `~/workspace/dashboard-review/AGENT-CLINIC-PLAN.md`.
