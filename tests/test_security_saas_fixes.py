from __future__ import annotations

import asyncio
import unittest

from bot.service import BotService
from core.permissions import AccessDenied, Feature
from database.models import Plan
from tests.base import A, B, Base


class TestTeamInviteConsent(Base):
    """P0-1: team invitations require explicit consent and never shadow a personal seller."""

    def _service(self):
        service = object.__new__(BotService)
        service.perms = self.perms
        service.users = self.users
        service.repo = self.repo
        service.config = self.config
        return service

    def test_pending_invite_does_not_grant_access_until_member_accepts(self):
        self.give(A, Plan.ULTRA)
        connection_id = self.connect_test_account(A, "invite-owner")
        owner_ctx = self.perms.authorize(A, Feature.SALES_STATS).for_connection(connection_id)
        invite = owner_ctx.scope.team_member_add(771200, "operator")
        self.assertEqual(invite["consent_status"], "pending")

        # Not registered and not accepted -> no tenant access.
        with self.assertRaises(AccessDenied):
            self.perms.authorize_basic(771200)
        invites = self.repo.pending_team_invites(771200)
        self.assertEqual(len(invites), 1)

        accepted = self.repo.respond_team_invite(771200, invites[0]["invite_token"], True)
        self.assertEqual(accepted["consent_status"], "accepted")
        ctx = self.perms.authorize_basic(771200)
        self.assertEqual(ctx.user_id, owner_ctx.user_id)
        self.assertEqual(ctx.team_role, "operator")

    def test_pending_invite_is_denied_for_accounts_that_open_the_bot(self):
        """Opening the bot auto-registers an empty personal row; it must not bypass consent."""
        self.give(A, Plan.ULTRA)
        owner_ctx = self.perms.authorize_basic(A)
        owner_ctx.scope.team_member_add(771201, "analyst")
        # Simulates the first /start before the invite was sent or after it was sent.
        self.users.register(771201)
        ctx = self.perms.authorize_basic(771201)
        self.assertEqual(ctx.user_id, self.repo.find_user_by_telegram_id(771201).id)
        self.assertIsNone(ctx.team_role)
        self._service().team_invite_respond(771201, self.repo.pending_team_invites(771201)[0]["invite_token"], True)
        accepted_ctx = self.perms.authorize_basic(771201)
        self.assertEqual(accepted_ctx.user_id, owner_ctx.user_id)
        self.assertEqual(accepted_ctx.team_role, "analyst")

    def test_declined_invite_never_grants_access(self):
        self.give(A, Plan.ULTRA)
        owner_ctx = self.perms.authorize_basic(A)
        owner_ctx.scope.team_member_add(771202, "operator")
        invite_token = self.repo.pending_team_invites(771202)[0]["invite_token"]
        declined = self.repo.respond_team_invite(771202, invite_token, False)
        self.assertEqual(declined["consent_status"], "declined")
        self.assertIsNone(self.repo.find_team_member_by_telegram_id(771202))
        with self.assertRaises(AccessDenied):
            self.perms.authorize_basic(771202)

    def test_other_telegram_account_cannot_accept_or_decline_invite(self):
        self.give(A, Plan.ULTRA)
        owner_ctx = self.perms.authorize_basic(A)
        owner_ctx.scope.team_member_add(771203, "operator")
        invite_token = self.repo.pending_team_invites(771203)[0]["invite_token"]
        self.assertIsNone(self.repo.respond_team_invite(771204, invite_token, True))
        self.assertEqual(len(self.repo.pending_team_invites(771203)), 1)

    def test_existing_seller_cannot_be_invited_and_legacy_accepted_row_is_not_shadowing(self):
        self.give(A, Plan.ULTRA)
        self.give(B, Plan.PRO)
        victim_connection = self.connect_test_account(B, "victim-own-account")
        owner_ctx = self.perms.authorize_basic(A)
        with self.assertRaises(ValueError):
            owner_ctx.scope.team_member_add(B, "operator")

        # Simulate a legacy/unconsented accepted row created manually (old database or bug).
        owner_id = self.repo.find_user_by_telegram_id(A).id
        victim_user_id = self.repo.find_user_by_telegram_id(B).id
        with self.db.tx() as conn:
            conn.execute(
                "INSERT INTO team_members(owner_user_id,member_telegram_id,role,consent_status,"
                "accepted_at,created_at,updated_at) VALUES (?,?,?,'accepted',?,?,?)",
                (owner_id, B, "operator", "2026-01-01T00:00:00Z",
                 "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
            )
        ctx = self.perms.authorize_basic(B)
        self.assertEqual(ctx.user_id, victim_user_id)
        self.assertIsNone(ctx.team_role)
        self.assertIsNone(self.perms.team_role_for(B))
        self.assertEqual([row.id for row in ctx.scope.list_connections()], [victim_connection])
        added = ctx.scope.add_connection("victim-second-secret", 3)
        self.assertIsNotNone(self.repo.scope(victim_user_id).get_connection(added.id))
        self.assertIsNone(self.repo.scope(owner_id).get_connection(added.id))

    def test_legacy_rows_migrate_as_pending_by_default(self):
        self.give(A, Plan.ULTRA)
        owner_id = self.repo.find_user_by_telegram_id(A).id
        # Insert without consent_status, like a pre-migration row.
        with self.db.tx() as conn:
            conn.execute(
                "INSERT INTO team_members(owner_user_id,member_telegram_id,role,created_at,updated_at) "
                "VALUES (?,?,?,?,?)",
                (owner_id, 771205, "operator", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
            )
            status = conn.execute(
                "SELECT consent_status FROM team_members WHERE member_telegram_id=?", (771205,)
            ).fetchone()["consent_status"]
        self.assertEqual(status, "pending")
        self.assertIsNone(self.repo.find_team_member_by_telegram_id(771205))

    def test_stale_invite_token_rejected_after_owner_replacement(self):
        self.give(A, Plan.ULTRA)
        self.give(B, Plan.ULTRA)
        owner_a = self.perms.authorize_basic(A)
        owner_b = self.perms.authorize_basic(B)
        owner_a.scope.team_member_add(771210, "operator")
        token_a = self.repo.pending_team_invites(771210)[0]["invite_token"]
        self.assertRegex(token_a, r"^[a-f0-9]{32}$")

        # Invitation A is replaced by invitation B without acceptance.
        owner_b.scope.team_member_add(771210, "operator")
        invites = self.repo.pending_team_invites(771210)
        self.assertEqual(len(invites), 1)
        token_b = invites[0]["invite_token"]
        self.assertNotEqual(token_b, token_a)
        self.assertEqual(int(invites[0]["owner_user_id"]), owner_b.user_id)

        service = self._service()
        stale = service.team_invite_respond(771210, token_a, True)
        self.assertIn("🚫", stale.text)
        self.assertIsNone(self.repo.find_team_member_by_telegram_id(771210))
        accepted = service.team_invite_respond(771210, token_b, True)
        self.assertIn("✅", accepted.text)
        ctx = self.perms.authorize_basic(771210)
        self.assertEqual(ctx.user_id, owner_b.user_id)
        self.assertEqual(ctx.team_role, "operator")

    def test_stale_invite_token_rejected_after_role_change(self):
        self.give(A, Plan.ULTRA)
        owner = self.perms.authorize_basic(A)
        owner.scope.team_member_add(771211, "analyst")
        token_analyst = self.repo.pending_team_invites(771211)[0]["invite_token"]
        owner.scope.team_member_add(771211, "operator")
        invites = self.repo.pending_team_invites(771211)
        self.assertEqual(len(invites), 1)
        token_operator = invites[0]["invite_token"]
        self.assertNotEqual(token_analyst, token_operator)
        self.assertEqual(invites[0]["role"], "operator")

        service = self._service()
        old_click = service.team_invite_respond(771211, token_analyst, True)
        self.assertIn("🚫", old_click.text)
        self.assertIsNone(self.repo.find_team_member_by_telegram_id(771211))
        new_click = service.team_invite_respond(771211, token_operator, True)
        self.assertIn("✅", new_click.text)
        self.assertEqual(self.perms.authorize_basic(771211).team_role, "operator")

    def test_invite_token_is_single_use_and_decline_clears_it(self):
        self.give(A, Plan.ULTRA)
        owner = self.perms.authorize_basic(A)
        owner.scope.team_member_add(771212, "operator")
        token = self.repo.pending_team_invites(771212)[0]["invite_token"]
        accepted = self.repo.respond_team_invite(771212, token, True)
        self.assertEqual(accepted["consent_status"], "accepted")
        self.assertIsNone(self.repo.respond_team_invite(771212, token, True))
        self.assertEqual(self.repo.pending_team_invites(771212), [])
        self.assertEqual(self.perms.authorize_basic(771212).team_role, "operator")

        owner.scope.team_member_add(771213, "analyst")
        decline_token = self.repo.pending_team_invites(771213)[0]["invite_token"]
        declined = self.repo.respond_team_invite(771213, decline_token, False)
        self.assertEqual(declined["consent_status"], "declined")
        self.assertIsNone(self.repo.respond_team_invite(771213, decline_token, True))
        self.assertIsNone(self.repo.find_team_member_by_telegram_id(771213))
        # Re-inviting creates a brand-new token, never the declined one.
        owner.scope.team_member_add(771213, "operator")
        fresh = self.repo.pending_team_invites(771213)[0]["invite_token"]
        self.assertNotEqual(fresh, decline_token)
        self.assertIn("✅", self._service().team_invite_respond(771213, fresh, True).text)

    def test_team_role_for_matches_personal_account_precedence(self):
        self.give(A, Plan.ULTRA)
        owner = self.perms.authorize_basic(A)
        owner.scope.team_member_add(771214, "analyst")
        self.accept_team_invite(771214, owner.user_id)
        self.assertEqual(self.perms.team_role_for(771214), "analyst")

        # Once the invited user becomes a real seller, their personal account wins and
        # middleware must not keep treating them as an analyst of someone else's shop.
        self.give(771214, Plan.PRO)
        self.assertIsNone(self.perms.team_role_for(771214))
        ctx = self.perms.authorize_basic(771214)
        self.assertEqual(ctx.user_id, self.repo.find_user_by_telegram_id(771214).id)
        self.assertIsNone(ctx.team_role)
        self.assertIsNone(self.perms.team_role_for(999999))

    def test_bot_team_invite_reply_and_owner_flow(self):
        self.give(A, Plan.ULTRA)
        service = self._service()
        result = service.miniapp_team_add(A, 771206, "operator")
        self.assertEqual(result["member"]["consent_status"], "pending")
        invites = service.miniapp_team_invites(771206)["invites"]
        self.assertEqual(len(invites), 1)
        service.miniapp_team_invite_respond(771206, invites[0]["invite_token"], True)
        self.assertEqual(self.perms.authorize_basic(771206).team_role, "operator")


class TestRoleAndTariffGuards(Base):
    """P2-1: read-only analyst and missing SALES_STATS cannot change shared settings."""

    def _service(self):
        service = object.__new__(BotService)
        service.perms = self.perms
        service.users = self.users
        service.repo = self.repo
        service.config = self.config
        service._ctx = lambda telegram_id: self.perms.authorize_basic(telegram_id)
        return service

    def test_analyst_cannot_change_digest_or_notification_settings(self):
        self.give(A, Plan.ULTRA)
        owner = self.perms.authorize_basic(A)
        owner.scope.team_member_add(771300, "analyst")
        self.accept_team_invite(771300, owner.user_id)
        service = self._service()
        before = self.scope(A).get_settings()

        reply = asyncio.run(service.digest_set(771300, "off"))
        self.assertIn("🚫", reply.text)
        self.assertIn("только владельцу", reply.text)
        with self.assertRaises(AccessDenied) as denied:
            asyncio.run(service.miniapp_update_notification_settings(771300, {"radar": False}))
        self.assertEqual(denied.exception.code, "team_role_restricted")
        self.assertEqual(self.scope(A).get_settings(), before)

    def test_timezone_requires_sales_stats_tariff(self):
        self.users.register(771301)  # active personal row, no subscription / no SALES_STATS
        service = self._service()
        with self.assertRaises(AccessDenied) as denied:
            asyncio.run(service.miniapp_update_notification_settings(
                771301, {"timezone": "Asia/Bishkek"}))
        self.assertEqual(denied.exception.code, "no_subscription")
        reply = asyncio.run(service.digest_set(771301, "off"))
        self.assertIn("🚫", reply.text)
        self.assertNotIn("stats_timezone", self.repo.scope(
            self.repo.find_user_by_telegram_id(771301).id).get_settings())


if __name__ == "__main__":
    unittest.main()
