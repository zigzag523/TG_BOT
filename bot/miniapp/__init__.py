"""Telegram Mini App adapter. The browser is a presentation layer only."""

from .auth import MiniAppAuthError, TelegramWebAppIdentity, validate_init_data

__all__ = ["MiniAppAuthError", "TelegramWebAppIdentity", "validate_init_data"]
