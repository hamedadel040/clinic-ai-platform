-- Dev seed for the LIVE Supabase (agent-brain live test, 2026-12-05).
-- Mirrors scripts/seed_dev_clinic.py (tenant 00000000-0000-0000-0000-000000000001).
-- Idempotent: ON CONFLICT DO NOTHING everywhere.
INSERT INTO tenants (id, name, lifecycle_state, created_at, updated_at)
VALUES ('00000000-0000-0000-0000-000000000001', 'Dev Clinic Tenant', 'active', now(), now())
ON CONFLICT (id) DO NOTHING;

INSERT INTO users (id, email, is_active, auth_version, created_at, updated_at)
VALUES ('00000000-0000-0000-0000-000000000002', 'dev@example.invalid', true, 0, now(), now())
ON CONFLICT (id) DO NOTHING;

INSERT INTO tenant_users (id, tenant_id, user_id, role_code, created_at)
VALUES (gen_random_uuid(), '00000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-000000000002', 'owner', now())
ON CONFLICT DO NOTHING;

INSERT INTO clinics (id, tenant_id, name, specialty, timezone, currency, dialect, response_language, greeting, persona_prompt, show_prices, handoff_enabled, deposit_policy, working_hours, branches, insurance, payment_methods, policies, status, retention_days, size, plan, modules, module_settings, limits, storage_adapter, created_at, updated_at)
VALUES (
  '00000000-0000-0000-0000-000000000010',
  '00000000-0000-0000-0000-000000000001',
  'عيادة الابتسامة للأسنان', 'dental', 'Asia/Riyadh', 'SAR', 'saudi', 'ar',
  'هلا والله، أنا نور من عيادة الابتسامة للأسنان',
  'سعودية مهذبة، ودودة، ومختصرة.',
  true, true, NULL,
  '[{"weekday": 5, "open": "09:00", "close": "21:00"}, {"weekday": 6, "open": "09:00", "close": "21:00"}, {"weekday": 0, "open": "09:00", "close": "21:00"}, {"weekday": 1, "open": "09:00", "close": "21:00"}, {"weekday": 2, "open": "09:00", "close": "21:00"}, {"weekday": 3, "open": "09:00", "close": "21:00"}]',
  '[{"name": "الفرع الرئيسي", "address": "الرياض، حي العليا، طريق الملك فهد", "phone": "+966500000000"}]',
  '["التعاونية", "بوبا"]',
  '["كاش", "شبكة", "فيزا"]',
  '{"cancellation": "الإلغاء مجاني قبل 24 ساعة من المعاد.", "no_show": "عدم الحضور من غير إلغاء بيتحسب معاد فايت."}',
  'active', 30, 'solo', 'standard', '[]', '{}', '{}', 'embedded',
  now(), now()
)
ON CONFLICT (id) DO NOTHING;

INSERT INTO doctors (id, tenant_id, clinic_id, name, title, specialty, working_hours, days_off, is_active, created_at, updated_at)
VALUES (
  '00000000-0000-0000-0000-000000000011',
  '00000000-0000-0000-0000-000000000001',
  '00000000-0000-0000-0000-000000000010',
  'د. سارة أحمد', 'أخصائية تجميل الأسنان', 'تجميل الأسنان',
  '[]', '[]', true, now(), now()
)
ON CONFLICT (id) DO NOTHING;

INSERT INTO clinic_services (id, tenant_id, clinic_id, name, description, price, duration_minutes, prep_instructions, aftercare, doctor_ids, is_active, photo_keys, created_at, updated_at)
VALUES
  ('00000000-0000-0000-0000-000000000012', '00000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-000000000010',
   'تنظيف الأسنان', 'تنظيف وتلميع الأسنان وإزالة الجير.', 200, 30, NULL, NULL,
   '["00000000-0000-0000-0000-000000000011"]', true, '[]', now(), now()),
  ('00000000-0000-0000-0000-000000000013', '00000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-000000000010',
   'فينير الأسنان', 'قشور تجميلية للأسنان الأمامية.', 1500, 60, 'ممنوع الأكل قبل الجلسة بساعتين.', NULL,
   '["00000000-0000-0000-0000-000000000011"]', true, '[]', now(), now())
ON CONFLICT (id) DO NOTHING;

INSERT INTO clinic_playbooks (id, tenant_id, clinic_id, title, problem, steps, escalate_when, is_active, created_at, updated_at)
VALUES (
  '00000000-0000-0000-0000-000000000014',
  '00000000-0000-0000-0000-000000000001',
  '00000000-0000-0000-0000-000000000010',
  'أكل بعد الحشو',
  'المريض بيسأل يقدر ياكل بعد الحشو ولا لأ',
  '["الحشو الأبيض تقدر تاكل عليه بعد ساعة", "الحشو الفضي استنى 24 ساعة قبل الأكل عليه"]',
  'المريض بيشتكي من ألم شديد مستمر',
  true, now(), now()
)
ON CONFLICT (id) DO NOTHING;

INSERT INTO clinic_knowledge_items (id, tenant_id, clinic_id, title, content, source_type, source_ref, visibility, created_at, updated_at)
VALUES
  ('00000000-0000-0000-0000-000000000015', '00000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-000000000010',
   'مواعيد العمل', 'العيادة شغالة من السبت للخميس من 9 الصبح لـ 9 بالليل. الجمعة إجازة.', 'policy', 'hours', 'customer_facing', now(), now()),
  ('00000000-0000-0000-0000-000000000016', '00000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-000000000010',
   'سياسة الإلغاء', 'إلغاء أو تغيير المعاد مجاني قبل 24 ساعة من المعاد.', 'policy', 'cancellation', 'customer_facing', now(), now())
ON CONFLICT (id) DO NOTHING;
