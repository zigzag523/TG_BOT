import dataclasses
from copy import deepcopy
from unittest.mock import patch
from pathlib import Path
from unittest import IsolatedAsyncioTestCase

from aiohttp.test_utils import TestClient, TestServer
from cryptography.fernet import Fernet

from bot.miniapp.server import JOBS_KEY, create_app
from bot.service import BotService
from config import Config
from core.connections import ConnectionManager
from core.listing_safety import LISTING_POLICY_NOTICE, ListingPolicyError
from core.secret_store import EncryptedFileSecretStore
from database.models import Plan
from tests.base import A
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN, signed_init_data


class _RuleClient:
    def __init__(self, creds, *, required_fields=True):
        self.creds = creds
        self.required_fields = required_fields

    async def whoami(self):
        return "rule-account"

    async def close(self):
        pass

    async def get_catalog_obtaining_types(self, category_id):
        return [{"id": "obt-1", "name": "Способ"}]

    async def get_catalog_category(self, category_id):
        return {"id": category_id, "name": "Категория", "options": []}

    async def get_catalog_data_fields(self, category_id, obtaining_id):
        if not self.required_fields:
            return []
        return [{"id": "field-1", "label": "Логин", "type": "ITEM_DATA",
                 "input_type": "INPUT", "required": True}]

    async def get_item(self, item_id):
        return {"id": item_id, "name": "Старая", "price": 100, "status": "APPROVED"}


class _Factory:
    def __init__(self, required=True):
        self.required = required

    async def create(self, creds):
        return _RuleClient(creds, required_fields=self.required)


class RuleCatalogValidationTests(ServiceBase, IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.setUp()
        self.give(A, Plan.ULTRA, 30)
        self.secrets = EncryptedFileSecretStore(Path(self.tmp.name) / "sec", Fernet.generate_key().decode())
        self.factory = _Factory(required=False)
        self.mgr = ConnectionManager(self.repo, self.secrets, self.factory, self.config)
        self.svc = BotService(self.repo, self.perms, self.users, self.lic, self.mgr, self.config)
        ctx = self.perms.authorize_basic(A)
        self.cid = await self.mgr.add_connection_async(ctx, "rule-token")
        await self.mgr.connect(ctx, self.cid)
        self.config = dataclasses.replace(self.config, telegram_bot_token=TOKEN)
        self.client = TestClient(TestServer(create_app(self.config, self.svc)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    def payload(self, **changes):
        base = {"key": "rule-1", "name": "Ключ {n:03}", "category_id": "cat-1",
                "obtaining_id": "obt-1", "price": 100, "quantity": 1, "description": "",
                "publish": False, "interval_minutes": None, "max_runs": None}
        base.update(changes)
        return base

    async def test_preview_rejects_missing_required_category_field(self):
        self.factory.required = True
        self.mgr._clients.clear()
        with self.assertRaises(ValueError) as ctx:
            await self.svc.miniapp_listing_preview(A, self.payload())
        self.assertIn("Логин", str(ctx.exception))

    async def test_stale_confirmation_denied_before_catalog_revalidation_or_consumption(self):
        token = "legacy-confirmation-token"
        pending = {"user_id": self.perms.authorize_basic(A).user_id, "connection_id": self.cid,
                   "rule": self.payload(interval_minutes=60), "token": token, "expires_mono": 0}
        self.svc._miniapp_listing_pending[A] = deepcopy(pending)
        self.factory.required = True
        self.mgr._clients.clear()
        headers = {"Authorization": "tma " + signed_init_data(A),
                   "Origin": str(self.client.make_url("/").origin())}
        jobs = self.client.server.app[JOBS_KEY]
        with (patch.object(self.mgr, "get_client") as acquire,
              patch.object(self.svc, "_validate_listing_rule_catalog") as validate,
              patch.object(self.svc.listing_schedule, "apply") as apply,
              patch.object(jobs, "start") as start):
            with self.assertRaises(ListingPolicyError):
                await self.svc.miniapp_listing_confirm(A, token)
            response = await self.client.post("/api/listing-rules/confirm", headers=headers,
                                              json={"confirmation_token": token})
            self.assertEqual(response.status, 403)
            self.assertEqual(await response.json(), {"error": "access_denied", "message": LISTING_POLICY_NOTICE})
            for spy in (acquire, validate, apply, start):
                spy.assert_not_called()
        self.assertEqual(self.svc._miniapp_listing_pending[A], pending)
        self.assertEqual(self.scope(A).list_tasks(), [])

    async def test_preview_without_required_fields_is_read_only(self):
        headers = {"Authorization": "tma " + signed_init_data(A),
                   "Origin": str(self.client.make_url("/").origin())}
        response = await self.client.post("/api/listing-rules/preview", headers=headers, json=self.payload())
        self.assertEqual(response.status, 200)
        preview = await response.json()
        self.assertEqual(preview["sample_names"], ["Ключ 001"])
        self.assertFalse(preview["can_confirm"])
        self.assertNotIn("confirmation_token", preview)
        self.assertEqual(preview["message"], LISTING_POLICY_NOTICE)
        self.assertNotIn(A, self.svc._miniapp_listing_pending)
        self.assertEqual(self.scope(A).list_tasks(), [])

    async def test_http_preview_returns_400_not_200(self):
        self.factory.required = True
        self.mgr._clients.clear()
        headers = {"Authorization": "tma " + signed_init_data(A),
                   "Origin": str(self.client.make_url("/").origin())}
        response = await self.client.post("/api/listing-rules/preview",
                                         headers=headers, json=self.payload())
        self.assertEqual(response.status, 400, await response.text())