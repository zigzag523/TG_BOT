import inspect
import unittest

from playerok import ports
from playerok.client import PlayerokClient


def _methods(proto) -> set[str]:
    return {n for n, v in vars(proto).items() if inspect.iscoroutinefunction(v)}


class PortsContractTests(unittest.TestCase):
    def test_real_client_implements_every_port_method(self):
        declared = _methods(ports.PlayerokReadPort) | _methods(ports.PlayerokWritePort)
        self.assertTrue(declared)
        self.assertEqual(sorted(m for m in declared if not hasattr(PlayerokClient, m)), [])

    def test_port_signatures_and_public_inventory(self):
        from playerok.mock import MockPlayerokClient
        declared = _methods(ports.PlayerokReadPort) | _methods(ports.PlayerokWritePort)
        public = {m for m in _methods(PlayerokClient) if not m.startswith("_")}
        self.assertEqual(public, declared | {"list_chats_raw", "run_deal_events"})
        for name in sorted(declared):
            params = inspect.signature(getattr(ports.PlayerokWritePort, name)).parameters
            for client in (PlayerokClient, MockPlayerokClient):
                with self.subTest(client=client.__name__, method=name):
                    inspect.signature(getattr(client, name)).bind(**dict.fromkeys(params))

    def test_mutations_do_not_retry(self):
        import ast
        tree = ast.parse(inspect.getsource(PlayerokClient))
        aliases = {"mark_chat_read", "report_deal_problem"}
        # Forbidden listing writes are not merely non-retryable: the real
        # adapter must never invoke them. Public port signatures remain intact.
        forbidden = {"self._account.items.create", "self._account.items.remove", "self._account.items.promote"}
        referenced = {ast.unparse(node) for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
        self.assertFalse(forbidden & referenced)
        writes = {"items.update", "items.publish", "chats.send", "deals.update"}
        found = set()
        for method in tree.body[0].body:
            if not isinstance(method, ast.AsyncFunctionDef):
                continue
            for call in ast.walk(method):
                if not isinstance(call, ast.Call) or ast.unparse(call.func) != "self._api_call":
                    continue
                self.assertNotEqual(method.name, "purchase_promotion")
                name = ast.unparse(call.args[0]).removeprefix("self._account.")
                if name == "method" and method.name in aliases:
                    name = method.name
                if name in writes | aliases:
                    found.add(name)
                    options = {kw.arg: kw.value for kw in call.keywords}
                    self.assertIs(ast.literal_eval(options["retry_on_rate_limit"]), False, method.name)
        self.assertEqual(found, writes | aliases)
