import dataclasses
import io
import unittest
from pathlib import Path
from unittest import IsolatedAsyncioTestCase

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer
from cryptography.fernet import Fernet
from openpyxl import load_workbook

from bot.miniapp.server import JOBS_KEY, create_app
from bot.service import BotService
from config import Config
from core.connections import ConnectionManager
from core.secret_store import EncryptedFileSecretStore
from database.models import Plan
from modules.excel import build_import_template_workbook
from tests.base import A
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN, signed_init_data


class _CatalogClient:
    """Каталог: категория и способ получения существуют, обязательных полей нет."""

    def __init__(self, creds):
        self.creds = creds

    async def whoami(self):
        return "catalog-account-2"

    async def close(self):
        pass

    async def get_catalog_obtaining_types(self, category_id):
        return [{"id": "obt-1", "name": "Способ 1"}]

    async def get_catalog_category(self, category_id):
        return {"id": category_id, "name": "Категория", "options": []}

    async def get_catalog_data_fields(self, category_id, obtaining_id):
        return []

    async def get_item(self, item_id):
        return {"id": item_id, "name": "Старая карточка", "price": 100, "status": "APPROVED"}


class _CatalogFactory:
    def __init__(self):
        self.clients = []

    async def create(self, creds):
        client = _CatalogClient(creds)
        self.clients.append(client)
        return client


def _workbook(*, recreate=False, prefill=None, row=None):
    raw = build_import_template_workbook(recreate=recreate, prefill=prefill or {})
    wb = load_workbook(io.BytesIO(raw))
    ws = wb["Импорт"]
    for (row_no, col_no), value in (row or {}).items():
        ws.cell(row_no, col_no, value)
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


class ListingUploadBytesTests(ServiceBase, IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.setUp()
        self.give(A, Plan.ULTRA, 30)
        self.secrets = EncryptedFileSecretStore(Path(self.tmp.name) / "sec", Fernet.generate_key().decode())
        self.factory = _CatalogFactory()
        self.mgr = ConnectionManager(self.repo, self.secrets, self.factory, self.config)
        self.svc = BotService(self.repo, self.perms, self.users, self.lic, self.mgr, self.config)
        self.cid = self.connect_test_account(A, "catalog-account")
        # Новое подключение через менеджер: секрет лежит в этом же хранилище.
        ctx = self.perms.authorize_basic(A)
        old_cid = self.cid
        self.cid = await self.mgr.add_connection_async(ctx, "catalog-token")
        await self.mgr.connect(ctx, self.cid)
        self.scope(A).set_connection_status(old_cid, "disabled")
        self.config = dataclasses.replace(self.config, telegram_bot_token=TOKEN)
        self.client = TestClient(TestServer(create_app(self.config, self.svc)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def _upload(self, mode, workbook):
        form = FormData()
        form.add_field("mode", mode)
        form.add_field("file", workbook, filename="items.xlsx",
                       content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        headers = {"Authorization": "tma " + signed_init_data(A),
                   "Origin": str(self.client.make_url("/").origin())}
        return await self.client.post("/api/listings/upload", headers=headers, data=form)

    async def test_create_valid_xlsx_returns_201_preview(self):
        workbook = _workbook(prefill={"category_id": "cat-1", "obtaining_id": "obt-1"},
                             row={(2, 3): "Новый товар", (2, 4): 100})
        response = await self._upload("create", workbook)
        self.assertEqual(response.status, 201, await response.text())
        body = await response.json()
        self.assertFalse(body["can_confirm"])
        self.assertNotIn("confirmation_token", body)
        self.assertIn("вручную", body["message"])
        self.assertEqual(body["count"], 1)
        self.assertFalse(self.scope(A).get_settings().get("excel_pending_confirmations"))

    async def test_recreate_valid_xlsx_returns_201_preview(self):
        workbook = _workbook(recreate=True, prefill={"category_id": "cat-1", "obtaining_id": "obt-1"},
                             row={(2, 1): "old-1", (2, 4): "Новая карточка", (2, 5): 100})
        response = await self._upload("recreate", workbook)
        self.assertEqual(response.status, 201, await response.text())
        body = await response.json()
        self.assertFalse(body["can_confirm"])
        self.assertNotIn("confirmation_token", body)
        self.assertIn("вручную", body["message"])
        self.assertEqual(body["count"], 1)
        self.assertFalse(self.scope(A).get_settings().get("excel_pending_confirmations"))

    async def test_signed_legacy_confirmations_denied_before_client_claim_and_job(self):
        from unittest.mock import patch
        ctx = self.perms.authorize_basic(A)
        headers = {"Authorization": "tma " + signed_init_data(A),
                   "Origin": str(self.client.make_url("/").origin())}
        jobs = self.client.server.app[JOBS_KEY]
        for mode in ("create", "recreate", "rules"):
            token = "legacy-token-" + mode
            await self.svc._excel_store_pending(ctx, token, {
                "mode": mode, "connection_id": ctx.scope.connection_id, "items": []})
            refs = ctx.scope.get_settings()["excel_pending_confirmations"]
            with (patch.object(self.mgr, "get_client") as acquire,
                  patch.object(type(ctx.scope), "claim_event") as claim,
                  patch.object(jobs, "start") as start):
                for path, value in (("/api/listings/confirm", token),
                                    ("/api/actions/recreate/confirm", "old-recreate-confirmation-token")):
                    response = await self.client.post(path, headers=headers, json={"confirmation_token": value})
                    self.assertEqual(response.status, 403, await response.text())
                    body = await response.json()
                    self.assertIn("вручную", body["message"])
                    self.assertNotIn(value, str(body))
                    self.assertNotIn("job_id", body)
                for spy in (acquire, claim, start):
                    spy.assert_not_called()
            self.assertEqual(ctx.scope.get_settings()["excel_pending_confirmations"], refs)
        self.assertEqual(jobs._jobs, {})
