# packages/shared — shared constants for the clinic platform

Single source of truth for the enums both sides use. The dashboard
(Base44 entities) and the FastAPI backend must agree on these strings.

- `constants.json` — appointment statuses, conversation channels and
  states, handoff reasons, message directions.
- Keep this file in sync with `apps/dashboard/base44/entities/*.jsonc`
  and `services/backend/app/modules/conversations/models.py`.
