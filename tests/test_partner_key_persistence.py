"""A failed read, migration or process restart must not erase saved partner credentials."""
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet
from core.permissions import Feature
from core.secret_store import EncryptedFileSecretStore
from database.engine import Database
from database.repository import Repository
from modules.partner_catalogs import manage_catalog, scoped_key
from tests.base import Base, OWNER


class TestPartnerKeyPersistence(Base):
    def test_failed_read_then_reopen_preserves_keys(self):
        ctx = self.perms.authorize_basic(OWNER)
        directory = Path(self.tmp.name) / "secret_store"
        key = Fernet.generate_key()
        store = EncryptedFileSecretStore(directory, key)
        fixtures = {"ogpixelpay": ("fixture-opaque-ogpp", ""),
                    "reloadly": ("fixture-client-id", "fixture-client-secret")}
        refs = {}
        for provider, (token, secret) in fixtures.items():
            asyncio.run(manage_catalog(ctx, store, provider, "Roblox", "connect", token, secret,
                reauthorize=lambda: self.perms.authorize(OWNER, Feature.PLUGINS, audit=False)))
            row = ctx.scope.get_plugin_connection(scoped_key(ctx.scope, provider))
            refs[provider] = (row["secret_ref"], store.get(row["secret_ref"], ctx.user_id))
            with patch.dict("modules.partner_catalogs._READERS", {provider: AsyncMock(side_effect=ValueError("fixture unavailable"))}):
                with self.assertRaisesRegex(ValueError, "Каталог недоступен"):
                    asyncio.run(manage_catalog(ctx, store, provider, "Roblox", "refresh"))
        before = {p.name: p.read_bytes() for p in directory.glob("*.secret")}
        db = Database(self.db.path)
        db.migrate()
        scope = Repository(db).scope(ctx.user_id, ctx.scope.connection_id)
        reopened = EncryptedFileSecretStore(directory, key)
        for provider, (ref, value) in refs.items():
            row = scope.get_plugin_connection(scoped_key(scope, provider))
            self.assertEqual(row["secret_ref"], ref)
            self.assertEqual(reopened.get(ref, ctx.user_id), value)
        self.assertEqual(before, {p.name: p.read_bytes() for p in directory.glob("*.secret")})
