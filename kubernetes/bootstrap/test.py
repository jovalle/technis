import unittest

from run import echo_network, flannel_stopped


class EchoNetworkTest(unittest.TestCase):
    def test_renders_only_lan_configuration(self):
        settings = {'ECHO_IP': '10.23.0.50', 'LAN_CIDR': '10.23.0.0/24',
                    'LAN_INTERFACE': '^(eno1|eno2)$'}
        result = echo_network(settings)
        self.assertEqual(result['metadata']['name'], 'lan-echo')
        self.assertEqual(result['metadata']['namespace'], 'flux-system')
        self.assertEqual(result['stringData'], settings)

    def test_rejects_public_address_and_unscoped_interface(self):
        for address, cidr, interface in (
            ('8.8.8.8', '8.8.8.0/24', '^eno1$'),
            ('10.23.1.50', '10.23.0.0/24', '^eno1$'),
            ('10.23.0.50', '10.23.0.0/24', '.*'),
            ('10.23.0.50', '10.23.0.0/24', '^eno1|eno2$'),
            ('10.23.0.50', '10.23.0.0/24', '^(eno1$'),
        ):
            with self.subTest(interface=interface, address=address):
                with self.assertRaises(ValueError):
                    echo_network({'ECHO_IP': address, 'LAN_CIDR': cidr, 'LAN_INTERFACE': interface})

class FlannelStopTest(unittest.TestCase):
    def test_requires_observed_suspension_and_no_owned_pods(self):
        daemon = {'metadata': {'uid': 'flannel', 'generation': 2},
                  'status': {'observedGeneration': 1}}
        stale_pod = {'metadata': {'ownerReferences': [{'uid': 'flannel'}]}}
        other_pod = {'metadata': {'ownerReferences': [{'uid': 'another'}]}}
        self.assertFalse(flannel_stopped(daemon, []))
        daemon['status']['observedGeneration'] = 2
        self.assertFalse(flannel_stopped(daemon, [stale_pod]))
        self.assertTrue(flannel_stopped(daemon, [other_pod]))
