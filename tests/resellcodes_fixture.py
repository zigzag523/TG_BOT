"""Seed synthetic ReSellCodes prices through the same revision guard as a refresh."""


def save_rsc(scope, payload):
    row = scope.get_plugin_connection("resellcodes_rest")
    if not row:
        scope.save_plugin_connection("resellcodes_rest", "a" * 32)
        row = scope.get_plugin_connection("resellcodes_rest")
    return scope.save_provider_catalog_cache("resellcodes_rest", payload, expected_ref=row["secret_ref"])
