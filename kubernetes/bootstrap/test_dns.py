import unittest

from dns import desired_zone


class ZoneTest(unittest.TestCase):
    def test_access_is_limited_to_approved_nodes_and_records(self):
        scope = {'EXTERNAL_DNS_ZONE': 'lab.example.test', 'ECHO_HOST': 'echo.lab.example.test',
                 'BGP_NODES': ['192.0.2.21', '192.0.2.22']}
        options = desired_zone(scope, 'technis-lab')
        self.assertEqual(options['updateNetworkACL'], '192.0.2.21/32,192.0.2.22/32')
        self.assertEqual(options['zoneTransferNetworkACL'], options['updateNetworkACL'])
        self.assertEqual(options['updateSecurityPolicies'],
                         'technis-lab|echo.lab.example.test|A|technis-lab|technis-lab-a.echo.lab.example.test|TXT')

    def test_rejects_an_unrelated_hostname(self):
        with self.assertRaises(ValueError):
            desired_zone({'EXTERNAL_DNS_ZONE': 'lab.example.test', 'ECHO_HOST': 'outside.example.test',
                          'BGP_NODES': ['192.0.2.21']}, 'technis-lab')
