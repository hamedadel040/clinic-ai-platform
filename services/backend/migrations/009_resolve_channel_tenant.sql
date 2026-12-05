-- 009_resolve_channel_tenant.sql — webhook tenant resolution.
--
-- The inbox webhook path resolves the tenant through these SECURITY DEFINER
-- functions (app/modules/conversations/gateway/ingest.py), because the
-- integrations table is FORCE-RLS and no tenant GUC is bound yet when a
-- webhook arrives. The functions were part of the original platform but
-- were never ported into this assembly's migrations, so a correctly
-- signed delivery raised UndefinedFunction and the webhook answered 500
-- (found live 2026-12-05 while verifying the audit §3c webhook tests:
-- unsigned/wrongly-signed deliveries correctly 403, correctly signed
-- ones 500). They return ONLY the tenant id — provider credentials in
-- integrations.credentials never leave the table.
--
-- Both functions are fail-closed on ambiguity: when more than one
-- DISTINCT tenant matches a key, they return NULL instead of guessing
-- a tenant (a batch could otherwise file one merchant's messages under
-- another merchant's inbox). Several rows for the SAME tenant (e.g. an
-- old disconnected integration plus the live one) still resolve.
--
-- Key locations (see the gateway adapters + channel_access):
--   WhatsApp phone_number_id .... integrations.credentials.phone_number_id
--   Meta page / IG account id .... integrations.config.account_id
--   WhatsApp Business Account id . integrations.credentials.waba_id

CREATE OR REPLACE FUNCTION public.resolve_channel_tenant(p_provider text, p_key text)
RETURNS uuid
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public
AS $$
  WITH owners AS (
    SELECT DISTINCT tenant_id
    FROM public.integrations
    WHERE provider = p_provider
      AND kind = 'channel'
      AND (
        credentials ->> 'phone_number_id' = p_key
        OR credentials ->> 'account_id' = p_key
        OR config ->> 'account_id' = p_key
        OR config ->> 'phone_number_id' = p_key
      )
  )
  SELECT tenant_id FROM owners WHERE (SELECT count(*) FROM owners) = 1;
$$;

CREATE OR REPLACE FUNCTION public.resolve_whatsapp_waba_tenant(p_waba text)
RETURNS uuid
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public
AS $$
  WITH owners AS (
    SELECT DISTINCT tenant_id
    FROM public.integrations
    WHERE provider = 'whatsapp'
      AND kind = 'channel'
      AND (
        credentials ->> 'waba_id' = p_waba
        OR config ->> 'waba_id' = p_waba
      )
  )
  SELECT tenant_id FROM owners WHERE (SELECT count(*) FROM owners) = 1;
$$;
