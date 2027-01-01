"""Bounded manual refresh of read-only supplier snapshots for one comparison."""
from __future__ import annotations

import asyncio
import re
from dataclasses import replace
from datetime import datetime, timezone

from modules.partner_catalogs import PROVIDERS, manage_catalog, scoped_key, snapshot
from modules.platform_vouchers import BRANDS
from modules.provider_comparison import SUPPORTED_GAMES
from plugins.g2bulk_fields import catalog_deadline

LEGACY = {"g2bulk_public": "G2Bulk", "resellcodes_rest": "ReSellCodes",
          "foxreload_rest": "FoxReload", "yupay_reseller": "YuPay"}
MAX_CATEGORIES = 3
SOURCE_SECONDS = 15


def _recent(value, seconds):
    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(value)
        return age.total_seconds() < seconds
    except (TypeError, ValueError, OverflowError):
        return False


def _gamesdrop_quote_current(cache):
    rows = cache.get("payload", {}).get("rows", [])
    if not rows:
        return True
    # Quotes expire much sooner than the general catalogue snapshot.
    now = datetime.now(timezone.utc)
    for row in rows:
        try:
            if not row.get("preview") and datetime.fromisoformat(row["expires"]) > now:
                return True
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    return False


def _selection(payload, game, fox, chosen, *, discover=False):
    """Respect manual picks; otherwise discover bounded pages from the current game tree."""
    pages = payload.get("products_by_category" if fox else "offers_by_category", {})
    found = {}
    for tree in payload.get("categories_by_game", {}).values():
        for row in tree.get("categories", []):
            if row.get("game") != game:
                continue
            identifier = row.get("id" if fox else "category_id")
            family = "gift_cards" if row.get("fulfillment_type") == "gift_card_code" else "topups"
            key = identifier if fox else f"{family}:{identifier}"
            if not identifier or (game in BRANDS and family != "gift_cards"):
                continue
            if key in pages or key == chosen or (discover and chosen is None):
                # FoxReload root prices include descendants; avoid repeatedly
                # fetching every nested page when a root can cover that subtree.
                if discover and fox and chosen is None and row.get("depth", 0) != 0 and key not in pages:
                    continue
                found[key] = (identifier, family)
    # Prioritize the explicit selection, then rotate the oldest pages into the bounded batch.
    ordered = sorted(found, key=lambda k: (k != chosen, pages.get(k, {}).get("loaded_at") or ""))
    if not fox and game == "Roblox" and chosen is None and ordered:
        # Gift codes and direct top-ups are different product families. Reserve
        # one slot for the other family rather than starving it behind gift cards.
        other = next((k for k in ordered[1:] if found[k][1] != found[ordered[0]][1]), None)
        if other:
            ordered.remove(other)
            ordered.insert(1, other)
    return [found[k] for k in ordered[:MAX_CATEGORIES]], max(0, len(ordered) - MAX_CATEGORIES)


class _BoundCatalog:
    """Limit legacy reads and writes to the connection that started this refresh."""
    def __init__(self, scope, key, connection):
        self.scope, self.key, self.connection = scope, key, connection
        self.user_id, self.connection_id = scope.user_id, scope.connection_id
        self.log = scope.log

    def get_plugin_connection(self, key):
        if key != self.key or self.scope.get_plugin_connection(key) != self.connection:
            raise ValueError("connection_changed")
        return self.connection

    def _guard_catalog(self, key, expected_ref=None):
        if key != self.key and not (self.key == "yupay_reseller" and key.startswith("yupay_v2_")):
            raise ValueError("connection_changed")
        self.get_plugin_connection(self.key)
        if expected_ref is not None and expected_ref != self.connection["secret_ref"]:
            raise ValueError("connection_changed")

    def get_provider_catalog_cache(self, key):
        self._guard_catalog(key)
        return self.scope.get_provider_catalog_cache(key)

    def save_provider_catalog_cache(self, key, data, *, expected_ref=None):
        self._guard_catalog(key, expected_ref)
        return self.scope.save_provider_catalog_cache(key, data, expected_ref=self.connection["secret_ref"])

    def mark_provider_catalog_sync_error(self, key, code, *, expected_ref=None):
        self._guard_catalog(key, expected_ref)
        return self.scope.mark_provider_catalog_sync_error(key, code, expected_ref=self.connection["secret_ref"])


def _state(result):
    if result.get("stale") or result.get("sync", {}).get("status") == "error":
        return "error"
    return "cached" if result.get("cached") else "updated"


async def _source(service, actor, ctx, key, body, report):
    manager, game = service.plugin_manager, body["game"]
    current = service._plugin_ctx(actor)
    if (current.user_id, current.scope.connection_id) != (ctx.user_id, ctx.scope.connection_id):
        return "changed"
    if key == "g2bulk_public":
        cache = ctx.scope.get_provider_catalog_cache(key) or {}
        if cache.get("sync_status") == "error" and _recent(cache.get("last_attempt_at"), 60):
            return "limited"
        try:
            return _state(await manager.g2bulk_catalog(ctx))
        except asyncio.CancelledError:
            ctx.scope.mark_provider_catalog_sync_error(key, "refresh_cancelled")
            raise
    if game in BRANDS and key not in {"resellcodes_rest", "yupay_reseller", "reloadly"}:
        return "unsupported"
    if key in PROVIDERS:
        partner_key = scoped_key(ctx.scope, key)
        connection, cache = snapshot(ctx.scope, partner_key)
        if not connection:
            return "disconnected"
        if _recent(cache.get("last_attempt_at"), 900 if key == "digiflazz" else 60):
            _, selected = snapshot(ctx.scope, partner_key, game)
            if selected.get("sync_status") == "ok" and _recent(selected.get("last_success_at"), 1800):
                if key != "gamesdrop" or _gamesdrop_quote_current(selected):
                    return "cached"
            return "limited"
        await manage_catalog(ctx, manager.secrets, key, game, "refresh")
        return "updated"

    connection = ctx.scope.get_plugin_connection(key)
    if not connection or connection["status"] != "active":
        return "disconnected"
    ctx = replace(ctx, scope=_BoundCatalog(ctx.scope, key, connection))
    if key == "yupay_reseller":
        from modules.yupay_catalog import game_cache_key
        cache = ctx.scope.get_provider_catalog_cache(game_cache_key(game)) or {}
    else:
        cache = ctx.scope.get_provider_catalog_cache(key) or {}
    if cache.get("sync_status") == "error" and _recent(cache.get("last_attempt_at"), 60):
        return "limited"
    try:
        if key == "yupay_reseller":
            result = await manager.yupay_catalog(ctx, game=game)
            state = _state(result)
            if state != "error" and "complete" in result:
                report.update(complete=result["complete"], done=result["done"], total=result["total"],
                              rejected_skus=result["rejected_skus"])
                if result["partial"]:
                    return "partial"
            return state
        return await _categories(manager, ctx, key, game, cache, body, report)
    except asyncio.CancelledError:
        try:
            ctx.scope.mark_provider_catalog_sync_error(game_cache_key(game) if key == "yupay_reseller" else key, "refresh_cancelled")
        except ValueError:
            pass  # No longer our credential revision.
        raise


async def _categories(manager, ctx, key, game, cache, body, report):
    fox = key == "foxreload_rest"
    chosen = body.get("fox" if fox else "rsc")
    if chosen is None:
        # A seller need not manually open each supplier before comparing prices.
        # These methods serve cached trees when fresh, and discover only this game.
        if fox:
            catalog = await manager.foxreload_catalog(ctx, game=game)
            if _state(catalog) == "error":
                return "error"
        else:
            families = ("gift_cards", "topups") if game == "Roblox" else (
                ("gift_cards",) if game in BRANDS else ("topups",))
            for family in families:
                catalog = await manager.resellcodes_catalog(ctx, game=game, family=family)
                if _state(catalog) == "error":
                    return "error"
        cache = ctx.scope.get_provider_catalog_cache(key) or {}
    pages, skipped = _selection(cache.get("payload", {}), game, fox, chosen, discover=chosen is None)
    if not pages:
        return "choose"
    report.update(skipped=skipped, total=len(pages), done=0)
    states = []
    for identifier, family in pages:
        # These pages share one JSON snapshot. Serialize writes per supplier.
        if fox:
            result = await manager.foxreload_category_products(ctx, identifier)
        else:
            result = await manager.resellcodes_category_offers(ctx, identifier, family=family)
        status = _state(result)
        if status == "error":
            return "error"
        states.append(status)
        report["done"] += 1
    return "updated" if "updated" in states else "cached"


async def _run(service, actor, ctx, body):
    slots = asyncio.Semaphore(4)
    deadline = asyncio.get_running_loop().time() + 48

    async def one(key, title):
        report = {"provider": title}
        try:
            async with asyncio.timeout_at(deadline), slots, asyncio.timeout(SOURCE_SECONDS) as source:
                # Pass the actual enclosing budget through the fixed provider port.
                token = catalog_deadline.set(min(deadline, source.when())) if key == "g2bulk_public" else None
                try:
                    report["status"] = await _source(service, actor, ctx, key, body, report)
                finally:
                    if token is not None:
                        catalog_deadline.reset(token)
        except TimeoutError:
            report["status"] = "timeout"
        except Exception:
            # Provider exceptions can include credentials and request bodies.
            report["status"] = "error"
        report["checked_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        return report

    rows = await asyncio.gather(*(one(k, title) for k, title in {**LEGACY, **PROVIDERS}.items()))
    return {"game": body["game"], "shop": body["shop"], "results": rows}


async def refresh_prices(service, actor, body):
    ctx = service._plugin_ctx(actor)
    if (ctx.team_role is not None or ctx.scope.user_id != ctx.user_id or not isinstance(body, dict)
            or set(body) - {"game", "shop", "fox", "rsc"} or body.get("game") not in SUPPORTED_GAMES
            or body.get("shop") != str(ctx.scope.connection_id or 0)):
        raise ValueError("Обновите сравнение для своего магазина.")
    for field, prefix in (("fox", ""), ("rsc", "(?:gift_cards|topups):")):
        if field in body and (not isinstance(body[field], str)
                              or not re.fullmatch(prefix + r"[A-Za-z0-9._-]{1,120}", body[field])):
            raise ValueError("Проверьте выбранную категорию.")

    # Legacy catalogues are per owner. Never overlap their writes across shops/games.
    running = service.__dict__.setdefault("_comparison_refreshes", {})
    existing = running.get(ctx.user_id)
    if existing:
        previous, task = existing
        if previous != body:
            raise ValueError("Дождитесь окончания текущего обновления цен.")
        return await asyncio.shield(task)
    task = asyncio.create_task(_run(service, actor, ctx, body))
    running[ctx.user_id] = (body, task)
    try:
        return await task
    finally:
        running.pop(ctx.user_id, None)
