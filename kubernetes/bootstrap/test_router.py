import unittest

from router import BGP, CLIENTS, DNS, NETWORKS, ROUTES, STATIONS, RouterError, configure, desired_bgp


SETTINGS = {
    'LAN_CIDR': '10.23.0.0/24',
    'BGP_VIP': '10.24.0.50',
    'BGP_ROUTER': '10.23.0.1',
    'BGP_LOCAL_ASN': '64512',
    'BGP_PEER_ASN': '64513',
    'BGP_NODES': ['10.23.0.3', '10.23.0.2'],
}


class Controller:
    def __init__(self, existing=()):
        self.rows = {
            BGP: list(existing),
            NETWORKS: [{'ip_subnet': '10.23.0.1/24', 'dhcpd_enabled': True,
                        'dhcpd_start': '10.23.0.100', 'dhcpd_stop': '10.23.0.200'}],
            ROUTES: [], CLIENTS: [], STATIONS: [], DNS: [],
        }
        self.writes = []

    def get(self, path):
        return self.rows[path]

    def post(self, path, value):
        self.writes.append((path, value))
        self.rows[path] = [{'_id': 'example', **value}]


class RouterTest(unittest.TestCase):
    def test_only_exact_peers_and_one_imported_route(self):
        config = desired_bgp(SETTINGS).payload['frr_bgpd_config']
        self.assertEqual([line.strip() for line in config.splitlines() if 'remote-as' in line], [
            'neighbor 10.23.0.2 remote-as 64512', 'neighbor 10.23.0.3 remote-as 64512',
        ])
        self.assertIn('router bgp 64513\n', config)
        self.assertIn('ip prefix-list CILIUM-VIP seq 10 permit 10.24.0.50/32\n', config)
        for peer in ('10.23.0.2', '10.23.0.3'):
            self.assertIn(f'neighbor {peer} route-map CILIUM-IN in\n', config)
            self.assertIn(f'neighbor {peer} route-map CILIUM-OUT out\n', config)
        self.assertIn('route-map CILIUM-OUT deny 10\n', config)
        self.assertNotIn('redistribute', config)
        self.assertNotIn('listen range', config)

    def test_rejects_unsafe_input_before_reading_controller(self):
        for change in (
            {'BGP_VIP': '8.8.8.8'}, {'BGP_VIP': '10.23.0.50'},
            {'BGP_NODES': ['10.24.0.10']}, {'BGP_NODES': ['10.23.0.2', '10.23.0.2']},
            {'BGP_NODES': ['10.23.0.1']}, {'BGP_NODES': []},
            {'BGP_ROUTER': '10.23.0.255'}, {'BGP_LOCAL_ASN': '64513'},
            {'BGP_PEER_ASN': '1'}, {'BGP_LOCAL_ASN': '64512\nrouter bgp 1'},
        ):
            with self.subTest(change=change), self.assertRaises(RouterError):
                desired_bgp({**SETTINGS, **change})

    def test_plan_is_read_only_and_apply_is_idempotent(self):
        controller = Controller()
        desired = desired_bgp(SETTINGS)
        self.assertEqual(configure(controller, desired, apply=False), 'create')
        self.assertEqual(controller.writes, [])
        self.assertEqual(configure(controller, desired, apply=True), 'created')
        self.assertEqual(configure(controller, desired, apply=True), 'unchanged')
        self.assertEqual(controller.writes, [(BGP, desired.payload)])

    def test_existing_configuration_is_preserved(self):
        original = {'enabled': True, 'frr_bgpd_config': 'different config'}
        controller = Controller([original])
        with self.assertRaisesRegex(RouterError, 'already has a different BGP configuration'):
            configure(controller, desired_bgp(SETTINGS), apply=True)
        self.assertEqual(controller.get(BGP), [original])
        self.assertEqual(controller.writes, [])

    def test_refuses_vip_collisions_and_wrong_router(self):
        for endpoint, row in (
            (NETWORKS, {'ip_subnet': '10.24.0.1/24'}),
            (NETWORKS, {'dhcpd_enabled': True, 'dhcpd_start': '10.24.0.50',
                        'dhcpd_stop': '10.24.0.200'}),
            (ROUTES, {'enabled': True, 'static-route_network': '10.24.0.0/24'}),
            (CLIENTS, {'fixed_ip': '10.24.0.50'}),
            (CLIENTS, {'last_ip': '10.24.0.50'}),
            (STATIONS, {'ip': '10.24.0.50'}),
            (DNS, {'enabled': True, 'record_type': 'A', 'value': '10.24.0.50'}),
        ):
            with self.subTest(endpoint=endpoint, row=row):
                controller = Controller()
                controller.rows[endpoint].append(row)
                with self.assertRaises(RouterError):
                    configure(controller, desired_bgp(SETTINGS), apply=True)
                self.assertEqual(controller.writes, [])
        controller = Controller()
        with self.assertRaisesRegex(RouterError, 'does not match a UniFi gateway network'):
            configure(controller, desired_bgp({**SETTINGS, 'BGP_ROUTER': '10.23.0.4'}), apply=True)
        self.assertEqual(controller.writes, [])

    def test_requires_readback_confirmation(self):
        class DelayedController(Controller):
            def post(self, path, value):
                pass

        with self.assertRaisesRegex(RouterError, 'did not confirm'):
            configure(DelayedController(), desired_bgp(SETTINGS), apply=True)
