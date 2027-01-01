"""Seed synthetic FoxReload snapshots through the real credential guard."""
def save_fox(scope, payload):
    row = scope.get_plugin_connection("foxreload_rest")
    if not row:
        scope.save_plugin_connection("foxreload_rest", "a" * 32)
        row = scope.get_plugin_connection("foxreload_rest")
    return scope.save_provider_catalog_cache("foxreload_rest", payload, expected_ref=row["secret_ref"])
