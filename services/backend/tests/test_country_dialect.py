"""Country → dialect tests: the dialect follows the country.

* PATCH /clinics/{id} with ``country`` derives dialect + reply language.
* Unknown country → 422. A direct ``dialect`` patch (clinic or agent
  config) is ignored — the dialect can only change via the country.
* GET /api/agent/config returns ``country`` + ``country_options``.
* The prompt guidance actually differs per dialect (Saudi vs Emirati).
* No Egypt anywhere: no "eg" country, no "egyptian" dialect in options.

Runs against the local dev SQLite database (``var/clinic.db``), like
test_dashboard_api.py: seeds one tenant + owner + reception, exercises
the API over HTTP, then deletes everything it created.
"""

import asyncio
import unittest
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import delete, select

import app.main
from app.core.db import SessionLocal
from app.core.security import hash_password
from app.modules.ai.agents.clinic.countries import (
    COUNTRY_CODES,
    COUNTRY_OPTIONS,
    dialect_for_country,
)
from app.modules.ai.agents.clinic.models import Clinic
from app.modules.ai.agents.clinic.prompts import StyleDirective, style_directive_text
from app.modules.identity.models import Tenant, TenantUser, User


def _run(coro):
    return asyncio.run(coro)


class TestCountryDialect(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = app.main.app
        cls.client = TestClient(cls.app)
        from app.core.db import init_db

        _run(init_db())
        cls.tenant = uuid.uuid4()
        cls.owner_id = uuid.uuid4()
        cls.reception_id = uuid.uuid4()
        cls.clinic_id = None

        async def _seed():
            async with SessionLocal() as session:
                session.add(Tenant(id=cls.tenant, name="country-t", lifecycle_state="active"))
                session.add(User(id=cls.owner_id, email="country-owner@example.com",
                                 full_name="Country Owner", password_hash=hash_password("password-one"),
                                 is_active=True, auth_version=0))
                session.add(User(id=cls.reception_id, email="country-reception@example.com",
                                 full_name="Country Reception", password_hash=hash_password("password-two"),
                                 is_active=True, auth_version=0))
                session.add(TenantUser(tenant_id=cls.tenant, user_id=cls.owner_id, role_code="owner"))
                session.add(TenantUser(tenant_id=cls.tenant, user_id=cls.reception_id, role_code="reception"))
                clinic = Clinic(tenant_id=cls.tenant, name="Country Clinic", specialty="dental",
                                timezone="Asia/Riyadh", currency="SAR")
                session.add(clinic)
                await session.flush()
                cls.clinic_id = clinic.id
                await session.commit()

        _run(_seed())

    @classmethod
    def tearDownClass(cls):
        async def _cleanup():
            async with SessionLocal() as session:
                await session.execute(delete(Clinic).where(Clinic.tenant_id == cls.tenant))
                await session.execute(delete(TenantUser).where(TenantUser.tenant_id == cls.tenant))
                await session.execute(delete(User).where(User.id.in_([cls.owner_id, cls.reception_id])))
                await session.execute(delete(Tenant).where(Tenant.id == cls.tenant))
                await session.commit()

        _run(_cleanup())

    def _login(self, email, password):
        resp = self.client.post("/api/auth/login", json={"email": email, "password": password})
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["access_token"]

    @property
    def _owner(self):
        return {"Authorization": f"Bearer {self._login('country-owner@example.com', 'password-one')}"}

    @property
    def _reception(self):
        return {"Authorization": f"Bearer {self._login('country-reception@example.com', 'password-two')}"}

    def _set_country(self, code):
        return self.client.patch(
            f"/api/clinics/{self.clinic_id}", headers=self._owner,
            json={"patch": {"country": code}},
        )

    # ------------------------------------------------------------ options
    def test_no_egypt_anywhere(self):
        self.assertNotIn("eg", COUNTRY_CODES)
        for option in COUNTRY_OPTIONS:
            self.assertNotEqual(option["dialect"], "egyptian")
            self.assertNotIn("egypt", option["code"])
        self.assertEqual(len(COUNTRY_OPTIONS), 8)

    def test_defaults_are_saudi(self):
        # SQLAlchemy `default=` applies on flush, not on construction.
        async def _check():
            async with SessionLocal() as session:
                clinic = Clinic(tenant_id=uuid.uuid4(), name="Defaults")
                session.add(clinic)
                await session.flush()
                self.assertEqual(clinic.country, "sa")
                self.assertEqual(clinic.dialect, "saudi")
                await session.rollback()

        _run(_check())

    def test_dialect_for_country(self):
        self.assertEqual(dialect_for_country("sa"), "saudi")
        self.assertEqual(dialect_for_country("ae"), "emirati")
        self.assertEqual(dialect_for_country("qa"), "gulf")
        self.assertEqual(dialect_for_country("kw"), "gulf")
        self.assertEqual(dialect_for_country("us"), "gulf")
        self.assertEqual(dialect_for_country("xx"), "gulf")

    # ------------------------------------------------------------ HTTP: country
    def test_agent_config_reports_country_options(self):
        resp = self.client.get("/api/agent/config", headers=self._owner)
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["country"], "sa")
        self.assertEqual(body["dialect"], "saudi")
        codes = [o["code"] for o in body["country_options"]]
        self.assertEqual(codes, ["sa", "ae", "qa", "kw", "us", "gb", "de", "fr"])
        by_code = {o["code"]: o for o in body["country_options"]}
        self.assertEqual(by_code["ae"]["dialect"], "emirati")
        self.assertEqual(by_code["us"]["response_language"], "en")
        self.assertEqual(by_code["sa"]["timezone"], "Asia/Riyadh")

    def test_patch_country_derives_dialect_and_language(self):
        try:
            ae = self._set_country("ae")
            self.assertEqual(ae.status_code, 200, ae.text)
            self.assertEqual(ae.json()["country"], "ae")
            self.assertEqual(ae.json()["dialect"], "emirati")
            self.assertEqual(ae.json()["response_language"], "ar")

            qa = self._set_country("qa")
            self.assertEqual(qa.json()["country"], "qa")
            self.assertEqual(qa.json()["dialect"], "gulf")

            us = self._set_country("us")
            self.assertEqual(us.json()["country"], "us")
            self.assertEqual(us.json()["dialect"], "gulf")
            self.assertEqual(us.json()["response_language"], "en")
        finally:
            back = self._set_country("sa")
            self.assertEqual(back.status_code, 200, back.text)
            self.assertEqual(back.json()["country"], "sa")
            self.assertEqual(back.json()["dialect"], "saudi")
            self.assertEqual(back.json()["response_language"], "ar")

    def test_patch_unknown_country_is_422(self):
        bad = self._set_country("eg")
        self.assertEqual(bad.status_code, 422)
        bad2 = self._set_country("xx")
        self.assertEqual(bad2.status_code, 422)
        # The failed patches changed nothing.
        got = self.client.get(f"/api/clinics/{self.clinic_id}", headers=self._owner)
        self.assertEqual(got.json()["country"], "sa")

    def test_reception_cannot_change_country(self):
        denied = self.client.patch(
            f"/api/clinics/{self.clinic_id}", headers=self._reception,
            json={"patch": {"country": "ae"}},
        )
        self.assertEqual(denied.status_code, 403)

    def test_direct_dialect_patch_is_ignored(self):
        # A direct dialect patch (clinic or agent config) must not move
        # the dialect — it only follows the country.
        direct = self.client.patch(
            f"/api/clinics/{self.clinic_id}", headers=self._owner,
            json={"patch": {"dialect": "egyptian"}},
        )
        self.assertEqual(direct.status_code, 200, direct.text)
        self.assertEqual(direct.json()["dialect"], "saudi")
        cfg = self.client.patch(
            "/api/agent/config", headers=self._owner, json={"dialect": "egyptian"},
        )
        self.assertEqual(cfg.status_code, 200, cfg.text)
        self.assertEqual(cfg.json()["dialect"], "saudi")

    # ------------------------------------------------------------ prompt
    def test_prompt_guidance_differs_per_dialect(self):
        saudi = style_directive_text(StyleDirective(dialect="saudi"))
        emirati = style_directive_text(StyleDirective(dialect="emirati"))
        gulf = style_directive_text(StyleDirective(dialect="gulf"))
        self.assertIn("سعودية", saudi)
        self.assertIn("أبشر", saudi)
        self.assertIn("إماراتية", emirati)
        self.assertIn("باجر", emirati)
        self.assertIn("خليجية", gulf)
        self.assertNotEqual(saudi, emirati)
        self.assertNotEqual(saudi, gulf)
        # The legacy value still renders (old rows keep working).
        self.assertIn("مصرية", style_directive_text(StyleDirective(dialect="egyptian")))


if __name__ == "__main__":
    unittest.main()
