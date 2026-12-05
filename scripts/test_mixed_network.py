"""Mixed network behavior using only fake routes, sockets and host inventory."""
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'skills/vxnip-cluster/scripts'))
import cluster
import connectivity


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT/'scripts'/name)
    result = importlib.util.module_from_spec(spec); spec.loader.exec_module(result)
    return result


network = load('node-network.py')
manager = load('manager-install.py')


class MixedNetworkTests(unittest.TestCase):
    def setUp(self):
        self.profile = {'schema': 1, 'networkMode': 'mixed', 'managerIP': '10.10.1.10',
                        'controlPlaneIP': '172.30.96.20', 'podCIDR': '10.220.0.0/16'}
        self.calls = []

    def routes(self, args):
        self.calls.append(args)
        if args[:4] == ['ip', '-j', 'link', 'show']:
            return json.dumps([{'mtu': 1280 if args[-1] == 'vpn0' else 1500}])
        address = args[5]
        return json.dumps([{'dev': 'vpn0' if address == self.profile['controlPlaneIP'] else 'eth0',
                            'gateway': '10.20.1.1', 'prefsrc': '10.20.1.20'}])

    def test_mixed_preserves_gateway_routes_and_uses_per_endpoint_interfaces(self):
        network.route(self.profile, self.routes)
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(all(c[:5] == ['ip','-j','-4','route','get'] for c in self.calls))

    def test_cgnat_does_not_imply_a_tailscale_binary_or_interface(self):
        self.profile['managerIP'] = '100.90.1.10'
        network.route(network.validate(self.profile), self.routes)
        self.assertFalse(any('tailscale' in c for c in self.calls))

    def test_mixed_preflight_binds_runtime_ip_and_reports_lowest_path_mtu(self):
        connect = MagicMock()
        mtu = network.check_mixed_paths(self.profile, self.routes, connect, source='10.20.1.20')
        self.assertEqual(mtu, 1180)
        self.assertEqual(connect.call_args_list[0].args, (('10.10.1.10',30441),))
        self.assertEqual(connect.call_args_list[1].kwargs['source_address'], ('10.20.1.20',0))
        self.assertTrue(all(c[-2:]==['from','10.20.1.20'] for c in self.calls if c[:5]==['ip','-j','-4','route','get']))
        self.assertTrue(all(c[0] == 'ip' for c in self.calls))

    def test_blocked_path_gives_network_action_without_changing_routes(self):
        with self.assertRaisesRegex(ValueError, 'routing/firewall.*no routes or VPN'):
            network.check_mixed_paths(self.profile, self.routes, Mock(side_effect=TimeoutError()))
        self.assertFalse(any('add' in c or 'replace' in c or 'set' in c for c in self.calls))

    def test_unusable_route_is_rejected_without_fallback(self):
        for route in [[], [{'dev':'lo'}], [{'dev':'vpn0','type':'blackhole'}]]:
            with self.subTest(route=route), self.assertRaises(ValueError):
                network.route(self.profile, lambda _: json.dumps(route))

    def test_invalid_mode_and_unknown_profile_fields_fail(self):
        for change in [{'networkMode':'anything'}, {'routes':['default']}]:
            with self.assertRaises(ValueError):
                network.validate(dict(self.profile, **change))

    def test_manager_on_cgnat_interface_does_not_need_tailscale_in_mixed_mode(self):
        def command(args, **kwargs):
            self.calls.append(args)
            return SimpleNamespace(stdout=json.dumps([{'ifname':'corp-vpn','addr_info':[{'local':'100.90.1.10'}]}]))
        with patch.object(manager.os,'geteuid',return_value=0), patch.object(manager.node,'ubuntu_version',return_value=(24,4)), \
             patch.object(manager.node,'preflight'), patch.object(manager.Path,'read_text',return_value='MemTotal: 16777216 kB\n'), \
             patch.object(manager.Path,'is_file',return_value=True), patch.object(manager.shutil,'disk_usage',return_value=SimpleNamespace(free=100*2**30)), \
             patch.object(manager,'command',side_effect=command):
            manager.fresh_host('100.90.1.10', network_mode='mixed')
        self.assertFalse(any(c[0] == 'tailscale' for c in self.calls))

    def test_skill_observes_paths_with_explicit_runtime_source_and_no_tailscale(self):
        settings = {'plan': {'network_mode':'mixed','manager':{'address':self.profile['managerIP']},
                            'networks':{'docker':'172.30.96.0/24'}}, 'node':{'address':'10.20.1.20'}}
        factory = MagicMock()
        result = connectivity.inspect(settings, lambda args, **kw: self.routes(args), factory)
        self.assertEqual(result['source'], '10.20.1.20')
        self.assertEqual(result['paths'][0]['podMTUBudget'], 1180)
        factory.return_value.__enter__.return_value.bind.assert_called_with(('10.20.1.20',0))
        self.assertTrue(all(c[0] == 'ip' for c in self.calls))


if __name__ == '__main__': unittest.main()
