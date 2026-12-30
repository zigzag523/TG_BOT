import dataclasses
import unittest
from pathlib import Path
from unittest import IsolatedAsyncioTestCase

from aiohttp.test_utils import TestClient, TestServer
from cryptography.fernet import Fernet

from bot.miniapp.server import create_app
from bot.service import BotService
from config import Config
from core.connections import ClientForbidden, ConnectionManager
from core.secret_store import EncryptedFileSecretStore
from database.models import Plan
from tests.base import A
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN, signed_init_data


class _ForbiddenClient:
    def __init__(self, creds, *, forbidden=True):
        self.creds = creds
        self.forbidden = forbidden
        self.sent = []

    async def whoami(self):
        return "chat-account-2"

    async def close(self):
        pass

    async def get_chat(self, chat_id):
        return {"id": chat_id, "texting_allowed": True, "user_ids": ["seller", "buyer"]}

    async def send_message(self, chat_id, text):
        if self.forbidden:
            raise ClientForbidden("ForbiddenError status=403 (нет доступа к операции)", source="chats_send")
        self.sent.append((chat_id, text))
        return {"ok": True}

    async def send_message_with_image(self, chat_id, image_bytes, text=None):
        if self.forbidden:
            raise ClientForbidden("ForbiddenError status=403 (нет доступа к операции)", source="chats_send_image")
        self.sent.append((chat_id, text))
        return {"ok": True}


class _Factory:
    def __init__(self, forbidden=True):
        self.forbidden = forbidden

    async def create(self, creds):
        return _ForbiddenClient(creds, forbidden=self.forbidden)


class ChatRefusalTests(ServiceBase, IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.setUp()
        self.give(A, Plan.PRO, 30)
        self.secrets = EncryptedFileSecretStore(Path(self.tmp.name) / "sec", Fernet.generate_key().decode())
        self.factory = _Factory(forbidden=True)
        self.mgr = ConnectionManager(self.repo, self.secrets, self.factory, self.config)
        self.svc = BotService(self.repo, self.perms, self.users, self.lic, self.mgr, self.config)
        self.cid = self.connect_test_account(A, "chat-account")
        ctx = self.perms.authorize_basic(A)
        old_cid = self.cid
        self.cid = await self.mgr.add_connection_async(ctx, "chat-token")
        await self.mgr.connect(ctx, self.cid)
        self.scope(A).set_connection_status(old_cid, "disabled")
        self.chat_id = "chat-1"
        self.config = dataclasses.replace(self.config, telegram_bot_token=TOKEN)
        self.client = TestClient(TestServer(create_app(self.config, self.svc)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def _send(self, text="Привет", request_id="request-id-000001"):
        headers = {"Authorization": "tma " + signed_init_data(A),
                   "Origin": str(self.client.make_url("/").origin())}
        return await self.client.post(f"/api/chats/{self.chat_id}/messages",
                                     headers=headers, json={"text": text, "request_id": request_id})

    async def test_service_reports_explicit_refusal_not_unknown(self):
        result = await self.svc.miniapp_chat_send(A, self.chat_id, "Привет", "request-id-000002")
        self.assertEqual(result["status"], "refused")
        self.assertIn("запретил", result["message"])

    async def test_http_maps_refusal_to_403_not_202(self):
        response = await self._send()
        self.assertEqual(response.status, 403, await response.text())
        body = await response.json()
        self.assertEqual(body["status"], "refused")

    async def test_image_refusal_releases_claim_for_retry(self):
        result = await self.svc.miniapp_chat_send_image(
            A, self.chat_id, b"\x89PNG\r\n\x1a\n", "image/png", "привет", "request-id-000009")
        self.assertEqual(result["status"], "refused")
        client = await self.mgr.get_client(self.perms.authorize_basic(A), self.cid)
        client.forbidden = False
        result = await self.svc.miniapp_chat_send_image(
            A, self.chat_id, b"\x89PNG\r\n\x1a\n", "image/png", "привет", "request-id-000009")
        self.assertEqual(result["status"], "sent")
        self.assertEqual(client.sent, [(self.chat_id, "привет")])

    async def test_unknown_failure_stays_unknown_and_202(self):
        self.factory.forbidden = False
        self.mgr._clients.clear()
        # Клиент без запрета: сбой имитируем подменой метода.
        client = await self.mgr.get_client(self.perms.authorize_basic(A), self.cid)
        client.send_message = _raise_timeout(client.send_message)
        response = await self._send("Привет", "request-id-000003")
        self.assertEqual(response.status, 202)
        self.assertEqual((await response.json())["status"], "unknown")


def _raise_timeout(original):
    async def send_message(chat_id, text):
        raise TimeoutError("ambiguous")
    return send_message