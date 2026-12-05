# Clinic AI Platform

One monorepo for Hamed's clinic AI receptionist product: a clinic dashboard,
a FastAPI backend with a unified inbox and a clinic AI agent, and shared
types/constants.

## Layout

```text
apps/dashboard/      Vite static SPA dashboard (React 19, JS)
                     — clinic dashboard, appointments, inbox, agent settings,
                       simulator, WhatsApp settings. Decoupled from the old
                       platform 2026-12-05 (see apps/dashboard/BASE44-REMOVAL.md);
                       data layer reconciled against services/backend/API-CONTRACT.md.
                       7 P0 fixes from the 2026-12-05 audit applied
                       (see apps/dashboard/P0-FIXES.md).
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
npm run dev          # Vite dev server; VITE_API_URL selects the backend (defaults to live Railway)
npm run build        # -> dist/ (static, served by Vercel)
```

The dashboard is a plain Vite SPA with no server code: it calls the
backend REST API (`VITE_API_URL`, default
`https://backend-production-b97c4a17.up.railway.app`). See
`apps/dashboard/README.md`.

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

- **Dashboard** — Vercel, from this repo, root `apps/dashboard`
  (project `clinic-ai-platform`). Plain `vite build` → static `dist/`;
  no server functions, no adapter needed.
- **Backend** — Railway, from this repo, root `services/backend`.
  Needs `DATABASE_URL` (Supabase Postgres) and the `LLM_*` env vars.
  Password-reset email needs the `SMTP_*` vars plus `DASHBOARD_URL`
  (see `services/backend/.env.example`); without them the reset token
  is stored but no email is sent.
- **Database** — Supabase Postgres, project `hamedadel040's Project`
  (`prbfmxxgzelbpzphndoc`, eu-west-1). Migrations live in
  `services/backend/migrations/`; the inbox read model needs Postgres
  (`->>` JSON operators, `timestamptz`, `LATERAL`).

## Secrets

No secrets are committed anywhere in this repo. WhatsApp/Meta tokens,
LLM keys and database passwords come from the platform secret stores
(Vercel env vars, Railway variables, Supabase dashboard).

## History

Assembled 2026-12-05 from three verbatim copies: the clinic dashboard
(`exotic-clinic-flow-mate`), the production inbox module and the store
customer agent (both from `7ari9aa-bot/system-sales` @ `a6771372`).
Audit: `~/workspace/dashboard-review/AUDIT.md`.
Clinic-agent plan: `~/workspace/dashboard-review/AGENT-CLINIC-PLAN.md`.
Decoupled from the old hosting platform 2026-12-05 (Phases 1–2); the
removal inventory is `apps/dashboard/BASE44-REMOVAL.md`.
