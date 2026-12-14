import tempfile
import unittest
from pathlib import Path

from bootstrap_env import parse_env
from telegram_bootstrap import create_validated_bot


class FakeUnauthorized(Exception):
    pass


class FakeTokenValidation(Exception):
    pass


class FakeSession:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


class FakeBot:
    def __init__(self, token, accepted):
        self.token = token
        self.accepted = accepted
        self.session = FakeSession()
        self.checked = False

    async def get_me(self):
        self.checked = True
        if self.token not in self.accepted:
            raise FakeUnauthorized()
        return object()


class BotFactory:
    def __init__(self, accepted):
        self.accepted = accepted
        self.created = []

    def __call__(self, token):
        if token == "malformed-token":
            raise FakeTokenValidation()
        bot = FakeBot(token, self.accepted)
        self.created.append(bot)
        return bot


class TestTelegramBootstrap(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_saved_token_prompts_and_persists_valid_replacement(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text("# keep me\nOWNER_TELEGRAM_ID=42\nTG_BOT_TOKEN=old-token-that-is-long-enough:AAAA\n", encoding="utf-8")
            env = {"TG_BOT_TOKEN": "old-token-that-is-long-enough:AAAA"}
            factory = BotFactory({"new-token-that-is-long-enough:BBBB"})
            prompts = iter(["new-token-that-is-long-enough:BBBB"])

            bot = await create_validated_bot(
                env["TG_BOT_TOKEN"], env_path=path, interactive=True, bot_factory=factory,
                invalid_token_errors=(FakeUnauthorized, FakeTokenValidation),
                prompt_secret=lambda _prompt: next(prompts), environ=env,
            )

            self.assertEqual(bot.token, "new-token-that-is-long-enough:BBBB")
            self.assertTrue(factory.created[0].session.closed)
            saved = parse_env(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["TG_BOT_TOKEN"], bot.token)
            self.assertEqual(saved["OWNER_TELEGRAM_ID"], "42")
            self.assertIn("# keep me", path.read_text(encoding="utf-8"))
            self.assertEqual(env["TG_BOT_TOKEN"], bot.token)

    async def test_non_interactive_invalid_token_has_actionable_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            factory = BotFactory(set())
            with self.assertRaisesRegex(RuntimeError, "Обновите токен в .env"):
                await create_validated_bot(
                    "invalid-token-that-is-long-enough:AAAA", env_path=Path(tmp) / ".env",
                    interactive=False, bot_factory=factory,
                    invalid_token_errors=(FakeUnauthorized, FakeTokenValidation),
                    prompt_secret=lambda _prompt: self.fail("не должен запрашивать токен"),
                    environ={},
                )
            self.assertTrue(factory.created[0].session.closed)

    async def test_valid_token_does_not_modify_env_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text("TG_BOT_TOKEN=valid-token-that-is-long-enough:CCCC\n", encoding="utf-8")
            before = path.read_text(encoding="utf-8")
            factory = BotFactory({"valid-token-that-is-long-enough:CCCC"})
            bot = await create_validated_bot(
                "valid-token-that-is-long-enough:CCCC", env_path=path, interactive=True,
                bot_factory=factory, invalid_token_errors=(FakeUnauthorized, FakeTokenValidation),
                environ={},
            )
            self.assertEqual(bot.token, "valid-token-that-is-long-enough:CCCC")
            self.assertEqual(path.read_text(encoding="utf-8"), before)

    async def test_retry_limit_does_not_persist_bad_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            factory = BotFactory(set())
            prompts = iter(["bad-token-that-is-long-enough:AAAA", "bad-token-that-is-long-enough:BBBB"])
            with self.assertRaisesRegex(RuntimeError, "нескольких попыток"):
                await create_validated_bot(
                    "old-token-that-is-long-enough:ZZZZ", env_path=path, interactive=True,
                    bot_factory=factory, invalid_token_errors=(FakeUnauthorized, FakeTokenValidation),
                    prompt_secret=lambda _prompt: next(prompts), environ={}, max_attempts=2,
                )
            self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
