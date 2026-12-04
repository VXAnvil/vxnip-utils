import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch


def load(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class NetworkTests(unittest.TestCase):
    def test_tailscale_route_drives_mtu(self):
        network = load("vxnip-network")
        responses = [
            b'[{"dev":"tailscale0","prefsrc":"100.100.0.1"}]',
            b'[{"mtu":1280}]',
        ]
        with patch.object(network.subprocess, "check_output", side_effect=responses):
            result = network.path_mtu("100.100.0.2")
        self.assertEqual(result["podMTU"], 1180)
        self.assertEqual(result["source"], "100.100.0.1")


if __name__ == "__main__":
    unittest.main()
