"""Telegram Stars checkout for PA digital subscription plans (currency XTR)."""
from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass

from database.models import Plan


@dataclass(frozen=True)
class StarsInvoice:
    plan: Plan
    duration_days: int
    amount: int
    payload: str
    title: str
    description: str


class TelegramStarsPayments:
    def __init__(self, repo, pepper: str, prices: dict[Plan, int], duration_days: int = 30):
        self.repo = repo
        self.pepper = str(pepper).encode("utf-8")
        self.prices = {Plan(plan): int(amount) for plan, amount in prices.items()}
        self.duration_days = max(1, min(int(duration_days), 3660))

    def price(self, plan: Plan) -> int:
        amount = int(self.prices.get(Plan(plan), 0))
        if amount < 1:
            raise ValueError("Покупка этого тарифа через Telegram Stars не настроена.")
        return amount

    def create_invoice(self, telegram_id: int, plan: Plan) -> StarsInvoice:
        user = self.repo.find_user_by_telegram_id(int(telegram_id))
        if user is None or user.status != "active":
            raise PermissionError("Пользователь не зарегистрирован или заблокирован.")
        plan = Plan(plan)
        amount = self.price(plan)
        nonce = secrets.token_hex(8)
        raw = f"pa-stars-v1|{int(telegram_id)}|{plan.value}|{self.duration_days}|{amount}|{nonce}"
        sig = hmac.new(self.pepper, raw.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
        payload = f"{raw}|{sig}"
        return StarsInvoice(plan, self.duration_days, amount, payload,
                            f"Playerok Assistant {plan.value}",
                            f"Подписка {plan.value} на {self.duration_days} дней")

    def parse_payload(self, payload: str) -> tuple[int, Plan, int, int] | None:
        parts = str(payload or "").split("|")
        if len(parts) != 7 or parts[0] != "pa-stars-v1":
            return None
        raw = "|".join(parts[:6])
        expected = hmac.new(self.pepper, raw.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(expected, parts[6]):
            return None
        try:
            telegram_id, plan, days, amount = int(parts[1]), Plan(parts[2]), int(parts[3]), int(parts[4])
        except (ValueError, TypeError):
            return None
        if telegram_id <= 0 or not 1 <= days <= 3660 or not 1 <= amount <= 1_000_000:
            return None
        return telegram_id, plan, days, amount

    def validate_pre_checkout(self, telegram_id: int, payload: str, currency: str, amount: int) -> bool:
        parsed = self.parse_payload(payload)
        if parsed is None:
            return False
        expected_user, _plan, _days, expected_amount = parsed
        user = self.repo.find_user_by_telegram_id(int(telegram_id))
        return bool(user and user.status == "active" and expected_user == int(telegram_id)
                    and currency == "XTR" and int(amount) == expected_amount)

    def process_successful_payment(self, telegram_id: int, payload: str, charge_id: str,
                                   currency: str, amount: int) -> bool:
        parsed = self.parse_payload(payload)
        if parsed is None:
            return False
        expected_user, plan, days, expected_amount = parsed
        if expected_user != int(telegram_id) or currency != "XTR" or int(amount) != expected_amount:
            return False
        user = self.repo.find_user_by_telegram_id(int(telegram_id))
        if user is None or user.status != "active":
            return False
        return self.repo.record_telegram_star_payment(user.id, str(charge_id), plan, days, expected_amount)
