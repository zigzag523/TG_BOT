"""Bounded read-only product projection from the existing credential-scoped comparison snapshots."""
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
import json
import re

from core.permissions import AccessDenied, Feature
from modules.partner_catalogs import scoped_key, snapshot
from modules.provider_comparison import MOBILE_GAMES, SUPPORTED_GAMES, compare_cached_provider_catalogs
from modules.dynamic_connected_catalogue import LOADED, DYNAMIC_ID, snapshot as dynamic_snapshot, project as dynamic_project

SOURCES = (
    ("ReSellCodes", "resellcodes_rest", False),
    ("FoxReload", "foxreload_rest", False),
    ("Topix", "topix", False),
    ("Game TopUp Distribution", "gtd", False),
    ("Bulk Epin", "bulkepin", False),
    ("G2Bulk", "g2bulk_public", True),
)
PARTNER_KEYS = {"topix", "gtd", "bulkepin"}
PAGE_SIZE, PER_SOURCE_LIMIT, FRESH_SECONDS = 20, 1000, 600
STATUSES = {"all", "available", "out", "unknown", "reference"}
_REF = re.compile(r"v1-[a-f0-9]{64}\Z")
_CURRENCY = re.compile(r"[A-Z]{3,8}\Z")
_PRICE = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,10})?\Z")


def _scope_identity(ctx):
    if ctx.team_role is not None or ctx.scope.user_id != ctx.user_id or Feature.PLUGINS not in ctx.enabled_features:
        raise AccessDenied("owner_required", "Каталог подключённых поставщиков доступен владельцу магазина.")
    cid = ctx.scope.connection_id
    store = ctx.scope.get_connection(cid) if cid is not None else None
    if (not store or store.user_id != ctx.user_id or store.status != "active"
            or not store.playerok_account_id or not store.credentials_ref):
        raise AccessDenied("connection_scope", "Выберите подтверждённый магазин.")
    return (ctx.telegram_id, ctx.user_id, cid, store.playerok_account_id, store.credentials_ref)


def _digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _source_bindings(scope, game):
    """Read compact fingerprints, never retain multiple potentially large raw caches."""
    values = {}
    for name, key, public in SOURCES:
        if public:
            connection = None
            cache = scope.get_provider_catalog_cache(key) or {}
        elif key in PARTNER_KEYS:
            connection, cache = snapshot(scope, scoped_key(scope, key), game)
        else:
            connection = scope.get_plugin_connection(key)
            cache = (scope.get_provider_catalog_cache(key) or {}) if connection and connection.get("status") == "active" else {}
        values[name] = _digest((connection, cache))
    return values


def _timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp if stamp.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _fresh(offer, now):
    stamp = _timestamp(offer.get("cache_loaded_at"))
    if not stamp or not 0 <= (now-stamp).total_seconds() < FRESH_SECONDS:
        return False
    expiry = offer.get("expires_at")
    if expiry:
        expiry = _timestamp(expiry)
        if not expiry or now >= expiry:
            return False
    return offer.get("cache_fresh") is True and not offer.get("cache_refresh_failed")


def _text(value, limit=240):
    return value[:limit] if isinstance(value, str) and value.strip() and value.isprintable() else None


def _row(provider, offer, stats, public, game, now, *, reference_only=False):
    source_id = _text(offer.get("source_id"), 120)
    catalogue_id = _text(offer.get("catalog_id"), 120)
    region, delivery, platform = (_text(offer.get(key), 120) for key in ("region", "delivery", "platform"))
    title = _text(offer.get("title"))
    if title is None:
        return None
    currency = offer.get("currency")
    currency = currency if isinstance(currency, str) and _CURRENCY.fullmatch(currency) else None
    price = offer.get("price")
    price = price if isinstance(price, str) and _PRICE.fullmatch(price) and price.strip("0.") else None
    ref = offer.get("link_ref")
    stable = bool(not reference_only and not public and stats.get("credential_verified") is True and source_id
                  and (provider not in {"FoxReload", "ReSellCodes"} or catalogue_id)
                  and isinstance(ref, str) and _REF.fullmatch(ref) and region and delivery
                  and offer.get("quantity") and offer.get("unit")
                  and (platform or game not in MOBILE_GAMES))
    reason = None
    if public:
        reason = "public_reference"
    elif not stable or offer.get("preview") or offer.get("credential_unverified") or offer.get("currency_assumed"):
        reason = "identity_or_terms_unverified"
    elif not price or not currency:
        reason = "price_or_currency_unverified"
    elif stats.get("sync_status") != "ok" or not _fresh(offer, now):
        reason = "price_stale"
    elif (offer.get("country_compatibility") == "blocked"
          or offer.get("activation_country") and offer.get("country_compatibility") != "allowed"):
        reason = "activation_unverified"
    if reason:
        status = "reference"
    elif offer.get("stock_known") is not True or offer.get("stock_mode") == "on_demand":
        status, reason = "unknown", "stock_unverified"
    elif offer.get("available") is not True:
        status, reason = "out", "out_of_stock"
    else:
        status = "available"
    return dict(provider=provider,game=game,sku_id=source_id,catalogue_id=catalogue_id,title=title,
        category=_text(offer.get("category"),160),unit=_text(offer.get("unit"),40),
        quantity=_text(offer.get("quantity"),60),region=region,fulfillment=delivery,platform=platform,
        variant=_text(offer.get("variant"),60),activation_country=_text(offer.get("activation_country"),8),
        price=price,currency=currency,observed_at=_text(offer.get("cache_loaded_at"),64),
        status=status,reason=reason,source_ref=ref if stable and status=="available" else None,stable_sku=stable,
        stock=_text(offer.get("stock_value"),48),connected=stats.get("connected") is True,
        public=public,can_submit=False)


def _display_identity(row):
    """Only avoid a duplicate already represented by the exact same named record."""
    return tuple(row.get(k) for k in ("provider","sku_id","title","category","region","fulfillment",
                                     "price","currency","observed_at","variant"))


def _peer_coverage(rows, groups):
    """Project only existing comparator-confirmed peers, never infer or rank a price.

    Every candidate must also survive the connected catalogue's stricter fresh
    credential, stock and unique reference filters. A public reference or an
    incomplete group must never be promoted into a comparable alternative.
    """
    by_ref = {}
    counts = Counter(r["source_ref"] for r in rows if r["source_ref"])
    for row in rows:
        ref = row["source_ref"]
        if (ref and counts[ref] == 1 and row["status"] == "available"
                and row["connected"] is True and row["public"] is False):
            by_ref[ref] = row
    memberships = {}
    for group in groups:
        if not all(group.get(key) is True for key in ("confirmed", "identity_confirmed", "prices_fresh")):
            continue
        refs = tuple(sorted({offer.get("link_ref") for offer in group.get("offers", [])
                             if offer.get("link_ref") in by_ref}))
        if len(refs) < 2 or len({by_ref[ref]["provider"] for ref in refs}) != len(refs):
            continue
        for ref in refs:
            memberships.setdefault(ref, set()).add(refs)
    for row in rows:
        ref = row["source_ref"]
        peers = []
        if ref not in by_ref:
            reason = "reference_or_unavailable"
        elif len(memberships.get(ref, ())) > 1:
            reason = "ambiguous_peer_group"
        elif ref not in memberships:
            reason = "no_confirmed_exact_peer"
        else:
            # Do not compare through an ambiguous peer, either.
            group = next(iter(memberships[ref]))
            peers = [{"provider": by_ref[peer]["provider"], "source_ref": peer,
                      "title": by_ref[peer].get("title"), "price": by_ref[peer].get("price"),
                      "currency": by_ref[peer].get("currency"), "observed_at": by_ref[peer].get("observed_at")}
                     for peer in group if peer != ref
                     and by_ref[peer]["provider"] != row["provider"]
                     and len(memberships.get(peer, ())) == 1]
            reason = "landed_cost_unverified" if peers else "no_confirmed_exact_peer"
        row["peer_comparison"] = dict(connected_exact_peers=peers, peer_count=len(peers),
                                      reason=reason, coverage="observed_only", coverage_complete=False, can_rank=False)


def _rows_and_coverage(data, game, now):
    groups = data.get("groups", [])
    standalone = data.get("standalone_offers", [])
    unmatched = data.get("unmatched", {})
    output, coverage = [], []
    for provider, key, public in SOURCES:
        info = data.get("stats", {}).get(provider, {})
        connected = info.get("connected") is True
        verified = connected and info.get("credential_verified") is True and not public
        supported = game in MOBILE_GAMES or key in {"resellcodes_rest","g2bulk_public"}
        complete_rows, seen_refs, identities, dropped = [], set(), Counter(), 0
        if supported and (verified or public):
            # Comparator refs are the existing proven supplier-specific identity;
            # no pair is manufactured from shared names or nominal.
            offers = [offer for group in groups for offer in group.get("offers", [])
                      if offer.get("provider")==provider]
            offers += [offer for offer in standalone if offer.get("provider")==provider]
            for offer in offers:
                row = _row(provider,offer,info,public,game,now)
                if row is None:
                    dropped += 1
                    continue
                ref = row["source_ref"]
                if ref and ref in seen_refs:
                    continue
                if len(complete_rows) >= PER_SOURCE_LIMIT:
                    dropped += 1
                    continue
                if ref:
                    seen_refs.add(ref)
                identities[_display_identity(row)] += 1
                complete_rows.append(row)
            for offer in unmatched.get(provider, []):
                row = _row(provider,offer,info,public,game,now,reference_only=True)
                if row is None:
                    dropped += 1
                    continue
                identity = _display_identity(row)
                # Unmatched is capped and omits route identity; never collapse
                # ambiguous entries. Only subtract a visible identical record once.
                if identities[identity]:
                    identities[identity] -= 1
                    continue
                if len(complete_rows)>=PER_SOURCE_LIMIT:
                    dropped += 1
                    continue
                complete_rows.append(row)
        source_counts = Counter(row["status"] for row in complete_rows)
        raw = info.get("raw_offers",0)
        candidates = info.get("candidates",0)
        omitted_reference = max(0, info.get("unpaired_candidates",0)-len(unmatched.get(provider,[])))
        coverage.append(dict(provider=provider,connected=connected,credential_verified=verified,public=public,
            supported_game=supported,coverage="partial" if supported and (verified or public) and info.get("loaded") else "unknown",
            reason=("game_not_supported" if not supported else "public_reference" if public else
                    "not_connected" if not connected else "snapshot_unverified" if not verified else
                    "game_limited_cache"),
            sync_status=info.get("sync_status","never"),source_observed_at=info.get("last_success_at"),
            source_game=info.get("snapshot_game"),raw_seen=raw,normalized_candidates=candidates,
            invalid_or_unparsed=max(0,raw-candidates),projected=len(complete_rows),dropped=dropped,
            reference_cap_omitted=omitted_reference,projection_gap=max(0,candidates-len(complete_rows)),
            truncated=bool(dropped or omitted_reference or candidates>len(complete_rows)),
            counts={status:source_counts[status] for status in ("available","out","unknown","reference")}))
        output.extend(complete_rows)
    _peer_coverage(output, groups)
    return output, coverage


def _search_match(row, terms):
    """Search observed display metadata, never infer SKU equivalence from words."""
    searchable = " ".join(str(row.get(key) or "") for key in (
        "provider", "title", "category", "sku_id", "catalogue_id", "region",
        "fulfillment", "quantity", "unit", "platform", "variant", "activation_country",
    )).casefold()
    return all(term in searchable for term in terms)


def connected_catalogue(ctx, *, shop, game, status="all", search="", page=1, reauthorize, now=None):
    if (not isinstance(shop,str) or not re.fullmatch(r"[1-9][0-9]{0,15}",shop)
            or not isinstance(game,str) or (game not in SUPPORTED_GAMES and game != LOADED and not DYNAMIC_ID.fullmatch(game))
            or not isinstance(status,str) or status not in STATUSES
            or not isinstance(search,str) or len(search)>100 or search and not search.isprintable()
            or type(page) is not int or not 1 <= page <= 300):
        raise ValueError("Некорректные параметры каталога.")
    identity = _scope_identity(ctx)
    if str(identity[2]) != shop or _scope_identity(reauthorize()) != identity:
        raise AccessDenied("connection_scope", "Выбранный магазин изменился.")
    now = now or datetime.now(timezone.utc)
    if game == LOADED or DYNAMIC_ID.fullmatch(game):
        before = dynamic_snapshot(ctx.scope)
        choices, rows, meta = dynamic_project(before, game)
        coverage = [dict(provider="YuPay", connected=meta["connected"], credential_verified=meta["verified"],
            public=False, supported_game=False, coverage="partial" if rows else "unknown", reason=meta["reason"],
            projected=len(rows), truncated=meta["truncated"], counts={"reference":len(rows)})]
        if dynamic_snapshot(ctx.scope) != before or _scope_identity(reauthorize()) != identity:
            raise ValueError("Подключение или снимок изменились. Обновите каталог.")
    else:
        before = _source_bindings(ctx.scope,game)
        compared = compare_cached_provider_catalogs(ctx,game)
        if compared.get("shop") != shop or compared.get("game") != game:
            raise ValueError("Каталог изменился. Обновите раздел.")
        rows, coverage = _rows_and_coverage(compared,game,now)
        if _source_bindings(ctx.scope,game) != before or _scope_identity(reauthorize()) != identity:
            raise ValueError("Подключение или снимок изменились. Обновите каталог.")
        choices = []
    terms = search.casefold().split()
    matched = [row for row in rows if (status=="all" or row["status"]==status)
               and _search_match(row, terms)]
    matched.sort(key=lambda row:(row["title"].casefold(),row["provider"],row["sku_id"] or "",row["catalogue_id"] or ""))
    offset=(page-1)*PAGE_SIZE
    return dict(shop=shop,game=game,rows=matched[offset:offset+PAGE_SIZE],coverage=coverage,
                game_choices=choices, page=page,page_size=PAGE_SIZE,matched_loaded=len(matched),has_more=offset+PAGE_SIZE<len(matched),
                coverage_complete=False,can_submit=False,freshness_seconds=FRESH_SECONDS)
