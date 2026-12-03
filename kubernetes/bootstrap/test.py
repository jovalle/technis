import unittest

from run import flannel_stopped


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
