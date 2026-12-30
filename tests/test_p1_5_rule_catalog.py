import dataclasses
import unittest
from pathlib import Path
from unittest import IsolatedAsyncioTestCase

from aiohttp.test_utils import TestClient, TestServer
from cryptography.fernet import Fernet

from bot.miniapp.server import create_app
from bot.service import BotService
from config import Config
from core.connections import ConnectionManager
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

    async def test_confirm_rejects_when_required_field_appeared(self):
        preview = await self.svc.miniapp_listing_preview(A, self.payload())
        token = preview["confirmation_token"]
        self.factory.required = True
        self.mgr._clients.clear()
        with self.assertRaises(ValueError) as ctx:
            await self.svc.miniapp_listing_confirm(A, token)
        self.assertIn("Логин", str(ctx.exception))

    async def test_preview_and_confirm_saved_for_category_without_required_fields(self):
        preview = await self.svc.miniapp_listing_preview(A, self.payload())
        self.assertTrue(preview["confirmation_token"])
        result = await self.svc.miniapp_listing_confirm(A, preview["confirmation_token"])
        self.assertTrue(result["created"])

    async def test_http_preview_returns_400_not_200(self):
        self.factory.required = True
        self.mgr._clients.clear()
        headers = {"Authorization": "tma " + signed_init_data(A),
                   "Origin": str(self.client.make_url("/").origin())}
        response = await self.client.post("/api/listing-rules/preview",
                                         headers=headers, json=self.payload())
        self.assertEqual(response.status, 400, await response.text())