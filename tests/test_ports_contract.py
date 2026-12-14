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
