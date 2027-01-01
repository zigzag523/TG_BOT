"""Fixed-origin Merchant v2 transport, deliberately not registered in Mini App.

A future ordinary server checkout must pass an atomic durable claim callback
that checks seller consent, active audited operator and exact price, reserves
RUB and wins the provider operation. Never call the real transport in tests.
"""
from dataclasses import dataclass
import json
import re

import httpx

from plugins.order_contracts import require
from plugins.yupay_live_contract import Request, Pin, Observation, usd, created, reconcile, declined_without_charge, status_pin

ORIGIN = "https://api.yupay.uz"
MAX_BYTES = 2_000_000


def _unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "duplicate_json")
    return result


@dataclass(frozen=True)
class Submit:
    state: str
    pin: Pin | None = None


class YuPayMerchantTransport:
    def __init__(self, key, *, transport=None):
        require(type(key) is str and 8 <= len(key) <= 512 and key.startswith("ypk_")
                and not any(ch.isspace() for ch in key), "operator_key")
        require(transport is None or type(transport) is httpx.MockTransport, "test_transport_only")
        self._client = httpx.Client(base_url=ORIGIN, timeout=httpx.Timeout(8.0, connect=4.0),
                                   follow_redirects=False, trust_env=False, transport=transport,
                                   headers={"Authorization": "Bearer " + key, "Accept": "application/json",
                                            "Accept-Encoding": "identity"})

    def close(self):
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _call(self, method, path, body=None):
        # Callers only provide validated slug/order identifiers; no arbitrary URL.
        with self._client.stream(method, "/merchant/v2/" + path, **({"json": body} if body is not None else {})) as r:
            data = bytearray()
            for chunk in r.iter_bytes():
                require(len(data) + len(chunk) <= MAX_BYTES, "response_limit")
                data.extend(chunk)
            result = json.loads(data, object_pairs_hook=_unique)
            require(type(result) is dict, "invalid_response")
            return r.status_code, result

    def read_profile(self):
        """Documented Merchant v2 account identity and USD deposit, no provider write."""
        status,row=self._call("GET","me")
        merchant=row.get("merchant_id")
        require(status==200 and row.get("status")=="active"
                and type(merchant) is str and 0<len(merchant)<=128
                and merchant==merchant.strip() and merchant.isprintable(),"operator_not_confirmed")
        balance=usd(row.get("balance_usd"),allow_zero=True,cents=False)
        return {"merchant_id":merchant,"balance_usd":format(balance,"f")}

    def _profile(self, expected_merchant):
        row=self.read_profile()
        require(row["merchant_id"] == expected_merchant,"operator_not_confirmed")
        return usd(row["balance_usd"],allow_zero=True,cents=False)

    def brand(self, section, slug):
        require(section in ("topups", "vouchers") and isinstance(slug, str)
                and bool(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,119}", slug)) and slug not in ("orders", "check"), "brand")
        status, data = self._call("GET", f"{section}/{slug}")
        require(status == 200 and data.get("brand", {}).get("slug") == slug and type(data.get("skus")) is list,
                "catalog")
        return data

    def verify_player(self, slug, request):
        request.validate()
        require(request.section == "topups" and isinstance(slug,str) and bool(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,119}", slug)) and slug not in ("orders", "check"), "brand")
        status, result = self._call("POST", f"topups/{slug}/check", dict(request.recipient))
        return status == 200 and result.get("status") == "valid" and result.get("reason") is None and not result.get("suggested_brands")

    def submit_once(self, request: Request, *, expected_merchant, claim, before_submit=None, before_profile=None):
        """One create at most, only after durable external claim.

        claim(request, verified_deposit_usd) MUST atomically validate exact
        previously reviewed SKU/brand/recipient/quote and consent, reserve the
        user's RUB and claim the provider operation. False means do not send.
        This method does not retry. Once the claim wins, errors are UNKNOWN.
        """
        request.validate()
        require(type(expected_merchant) is str and 1 <= len(expected_merchant) <= 128 and callable(claim)
                and (before_submit is None or callable(before_submit))
                and (before_profile is None or callable(before_profile)), "operator")
        try:
            if before_profile is not None and before_profile() is not True:
                return Submit("not_started")
            balance = self._profile(expected_merchant)
            if before_profile is not None and before_profile() is not True:
                return Submit("not_started")
            if balance < usd(request.cap):
                return Submit("not_started")
        except (ValueError, TypeError, AttributeError, httpx.HTTPError, OSError):
            return Submit("not_started")
        if claim(request, format(balance, "f")) is not True:
            return Submit("not_started")
        # A revocation that wins after the durable claim but before the
        # provider dispatch causes a definitive local no-send, not UNKNOWN.
        # Once _call starts, every ambiguous failure is UNKNOWN and never retried.
        if before_submit is not None:
            try:
                if before_submit(request) is not True:
                    return Submit("not_sent")
            except Exception:
                return Submit("not_sent")
        try:
            status, row = self._call("POST", f"{request.section}/orders", request.body())
            if declined_without_charge(request, status, row):
                return Submit("declined")
            return Submit("pending", created(request, status, row))
        except (ValueError, TypeError, KeyError, AttributeError, httpx.HTTPError, OSError):
            return Submit("unknown")

    def read_private_delivery(self, request, pin, *, expected_merchant, before_read=None):
        # Do not silently read from a different operator account after key rotation.
        request.validate()
        try:
            if before_read is not None:
                before_read()
            self._profile(expected_merchant)
            if before_read is not None:
                before_read()
            status, row = self._call("GET", f"orders/{request.operation}")
            if before_read is not None:
                before_read()
            result = reconcile(request, pin, status, row)
            code = None
            if result.state == "delivered" and request.section == "vouchers":
                artifact = row["delivery"]["artifact"]
                code = artifact["code"] if "code" in artifact else artifact["codes"][0]
            return result, code
        except (ValueError, TypeError, KeyError, AttributeError, httpx.HTTPError, OSError):
            return Observation("unknown"), None

    def recover_private_delivery(self, request, *, expected_merchant, claimed_at, now, before_read=None):
        """Read only. A 404, malformed response or wrong merchant is never permission to retry POST."""
        request.validate()
        try:
            if before_read is not None:
                before_read()
            self._profile(expected_merchant)
            if before_read is not None:
                before_read()
            status, row = self._call("GET", f"orders/{request.operation}")
            if before_read is not None:
                before_read()
            pin = status_pin(request,status,row,claimed_at=claimed_at,now=now)
            obs = reconcile(request,pin,status,row)
            code = None
            if obs.state == "delivered" and request.section == "vouchers":
                artifact = row["delivery"]["artifact"]
                code = artifact["code"] if "code" in artifact else artifact["codes"][0]
            return pin, obs, code
        except (ValueError, TypeError, KeyError, AttributeError, httpx.HTTPError, OSError):
            return None, Observation("unknown"), None

    def read(self, request, pin, *, expected_merchant):
        return self.read_private_delivery(request, pin, expected_merchant=expected_merchant)[0]
