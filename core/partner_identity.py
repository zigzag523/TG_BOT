"""Stable, credential-specific identity for existing authenticated catalogue snapshots."""
import hashlib


def partner_cache_key(connection_key: str, secret_ref: str, game: str | None = None) -> str:
    identity = connection_key + ":" + secret_ref
    if game is not None:
        identity += ":" + game
    # Keep the existing on-disk key format; current verified revisions need no refresh.
    return "partner_" + hashlib.sha256(identity.encode()).hexdigest()[:32]
