import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import oci
import provision as p


def instance(**kwargs):
    return NS(id='instance-1', shape=p.SHAPE, freeform_tags={}, lifecycle_state='RUNNING', **kwargs)


class GuardTests(unittest.TestCase):
    def test_retry_wait_is_capped_including_jitter(self):
        with patch.object(p.time, 'sleep') as sleep, patch.object(p.random, 'uniform', return_value=30):
            for attempt in (0, 1, 2, 4, 20):
                p.delay(attempt, 300)
                self.assertLessEqual(sleep.call_args.args[0], 900)
            self.assertEqual(sleep.call_args.args[0], 900)

    def test_explicit_server_retry_after_is_respected(self):
        error = NS(headers={'retry-after': '1200'})
        with patch.object(p.time, 'sleep') as sleep:
            p.delay(20, 300, error)
        sleep.assert_called_once_with(1200.0)

    def test_requested_4_24_is_blocked_without_fallback(self):
        with self.assertRaises(p.Halt):
            p.select_shape([[4, 24]])

    def test_stopped_and_terminating_a1_still_block(self):
        for status in ('STOPPED', 'STOPPING', 'TERMINATING', 'PROVISIONING', 'RUNNING'):
            vm = instance()
            vm.lifecycle_state = status
            with self.assertRaises(p.Halt):
                p.check_allocation([vm], 50, 2, 12, 'new-job')

    def test_storage_counts_boot_disk(self):
        with self.assertRaises(p.Halt):
            p.check_allocation([], 151, 2, 12, 'job')
        self.assertIsNone(p.check_allocation([], 150, 2, 12, 'job'))

    def test_recover_same_job_before_free_allocation_check(self):
        vm = instance()
        vm.freeform_tags = {'capacity-worker': 'job'}
        self.assertIs(p.check_allocation([vm], 200, 2, 12, 'job'), vm)

    def test_terminated_worker_never_recreated(self):
        vm = instance()
        vm.freeform_tags = {'capacity-worker': 'job'}
        vm.lifecycle_state = 'TERMINATED'
        with self.assertRaises(p.Halt):
            p.check_allocation([vm], 0, 2, 12, 'job')

    def test_capacity_rate_and_uncertain_errors(self):
        for status, message, expected in [(500, 'Out of host capacity.', 'capacity'),
                                          (429, 'Too many requests', 'rate'),
                                          (500, 'Internal error', 'uncertain'),
                                          (401, 'Unauthorized', 'fatal'),
                                          (400, 'Out of capacity', 'fatal')]:
            error = oci.exceptions.ServiceError(status, 'test', {}, message)
            self.assertEqual(p.classify(error), expected)

    def test_launch_body_uses_oci_wire_keys(self):
        client = oci.core.ComputeClient({'region': 'eu-stockholm-1', 'user': 'ocid1.user.oc1..example', 'fingerprint': ':'.join(['ab'] * 16), 'tenancy': 'ocid1.tenancy.oc1..example', 'key_file': '/unused'}, signer=Mock())
        model = oci.core.models.LaunchInstanceDetails(
            compartment_id='compartment', shape=p.SHAPE, availability_domain='AD-1',
            shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(ocpus=2, memory_in_gbs=12))
        body = client.base_client.sanitize_for_serialization(model)
        self.assertEqual(body['shapeConfig']['memoryInGBs'], 12)
        self.assertEqual(body['compartmentId'], 'compartment')

    def test_state_atomic_and_private(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            p.save_state(path, {'pending': True})
            self.assertTrue(json.loads(path.read_text())['pending'])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_blocked_size_never_contacts_cloud_or_telegram(self):
        with patch.object(p, 'Cloud') as cloud, patch.object(p, 'telegram') as telegram:
            with self.assertRaises(p.Halt):
                p.run({'shape_preferences': [[4, 24]]}, Path('unused'), True)
            cloud.assert_not_called()
            telegram.assert_not_called()

    def test_uncertain_launch_reuses_token_and_body(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            settings = {'shape_preferences': [[2, 12]], 'region': 'eu-stockholm-1'}
            cloud = Mock()
            cloud.inventory.return_value = ([], 0, [])
            cloud.discover.return_value = {'shape': p.SHAPE}
            cloud.compute.launch_instance.side_effect = [TimeoutError(), KeyboardInterrupt()]
            with (patch.object(p, 'Cloud', return_value=cloud), patch.object(p, 'telegram'),
                  patch.object(p, 'delay'), self.assertRaises(KeyboardInterrupt)):
                p.run(settings, path, True)
            calls = cloud.compute.launch_instance.call_args_list
            self.assertEqual(calls[0], calls[1])
            self.assertTrue(json.loads(path.read_text())['pending'])
            cloud.discover.assert_called_once()

    def test_expired_uncertain_launch_stops(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            settings = {'shape_preferences': [[2, 12]]}
            p.save_state(path, {'config_hash': p.hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest(),
                                'job': 'job', 'pending': True, 'token_created': 0, 'details': {}})
            cloud = Mock()
            cloud.inventory.return_value = ([], 0, [])
            with (patch.object(p, 'Cloud', return_value=cloud), patch.object(p, 'telegram'),
                  self.assertRaisesRegex(p.Halt, 'expiry')):
                p.run(settings, path, True)
            cloud.compute.launch_instance.assert_not_called()

    def test_telegram_failure_never_relaunches(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            settings = {'shape_preferences': [[2, 12]], 'region': 'eu-stockholm-1'}
            cloud = Mock()
            cloud.inventory.return_value = ([], 0, [])
            cloud.discover.return_value = {'shape': p.SHAPE}
            vm = instance(display_name='test')
            cloud.compute.launch_instance.return_value.data = vm
            cloud.compute.get_instance.return_value.data = vm
            with (patch.object(p, 'Cloud', return_value=cloud), patch.object(p, 'all_pages', return_value=[]),
                  patch.object(p, 'telegram', side_effect=[{}, p.Halt('send failed'), {}]),
                  patch.object(p.time, 'sleep')):
                p.run(settings, path, True)
            cloud.compute.launch_instance.assert_called_once()
            self.assertTrue(json.loads(path.read_text())['notified'])


if __name__ == '__main__':
    unittest.main()
