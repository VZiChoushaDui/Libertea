import sys
import unittest
from pathlib import Path
from unittest import mock

import requests

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "panel" / "panel"))

import mullvad


RELAYS = [{
    'hostname': 'se-sto-wg-001',
    'fqdn': 'se-sto-wg-001.relays.mullvad.net',
    'country_code': 'se',
    'country_name': 'Sweden',
    'city_code': 'sto',
    'city_name': 'Stockholm',
    'ipv4': '1.2.3.4',
    'ipv6': '',
    'pubkey': 'peer-pub',
}]

CURRENT = {
    'mullvad_account': '1234 5678',
    'mullvad_countries': ['se'],
    'mullvad_hostname': 'de-fra-wg-005',
    'wg_private_key': 'old-priv',
    'wg_local_address': '10.64.0.1/32',
    'mullvad_device_id': 'dev-1',
    'mullvad_rotate_keys': True,
}


class RotateTests(unittest.TestCase):
    def test_http_match_still_changes_server_when_key_rotation_fails(self):
        with mock.patch.object(mullvad, 'fetch_relays', return_value=RELAYS), \
             mock.patch.object(
                 mullvad, '_register_or_rotate_keys',
                 side_effect=mullvad.MullvadDeviceLimitError('no free device slots'),
             ):
            fields = mullvad.rotate(CURRENT, CURRENT, rotate_keys=True, keep_keys_on_failure=True)
        self.assertEqual(fields['mullvad_hostname'], 'se-sto-wg-001')
        self.assertEqual(fields['server'], '1.2.3.4')
        self.assertEqual(fields['wg_private_key'], 'old-priv')
        self.assertEqual(fields['mullvad_device_id'], 'dev-1')
        self.assertNotEqual(fields['mullvad_hostname'], CURRENT['mullvad_hostname'])

    def test_key_failure_still_raises_when_there_is_no_key_to_keep(self):
        bare = dict(CURRENT)
        bare.pop('wg_private_key')
        with mock.patch.object(mullvad, 'fetch_relays', return_value=RELAYS), \
             mock.patch.object(
                 mullvad, '_register_or_rotate_keys',
                 side_effect=mullvad.MullvadError('api down'),
             ):
            with self.assertRaises(mullvad.MullvadError):
                mullvad.rotate(bare, bare, rotate_keys=True, keep_keys_on_failure=True)

    def test_form_save_does_not_silently_keep_a_failed_key_rotation(self):
        with mock.patch.object(mullvad, 'fetch_relays', return_value=RELAYS), \
             mock.patch.object(
                 mullvad, '_register_or_rotate_keys',
                 side_effect=mullvad.MullvadError('api down'),
             ):
            with self.assertRaises(mullvad.MullvadError):
                mullvad.rotate(CURRENT, CURRENT, rotate_keys=True)

    def test_api_request_retries_through_the_outbound(self):
        calls = []

        def fake(method, url, **kwargs):
            calls.append(kwargs.get('proxies'))
            if kwargs.get('proxies'):
                response = mock.Mock()
                response.status_code = 200
                return response
            raise requests.ConnectionError('connection reset')

        with mock.patch.object(mullvad.requests, 'request', side_effect=fake):
            with mullvad._via_outbound_proxy(mullvad._socks_proxies(13001)):
                response = mullvad._http('GET', mullvad.RELAYS_URL, timeout=1)
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(calls[0])
        self.assertEqual(calls[1]['https'], 'socks5h://127.0.0.1:13001')

    def test_missing_device_registers_a_replacement_instead_of_keeping_dead_keys(self):
        new_keys = {
            'wg_private_key': 'new-priv',
            'wg_local_address': '10.64.0.2/32',
            'mullvad_device_id': 'new-dev',
        }
        calls = []

        def fake(account, current, allow_new_device=True):
            calls.append(allow_new_device)
            if not allow_new_device:
                raise mullvad.MullvadDeviceMissingError('DEVICE_NOT_FOUND')
            return new_keys

        with mock.patch.object(mullvad, 'fetch_relays', return_value=RELAYS), \
             mock.patch.object(mullvad, '_register_or_rotate_keys', side_effect=fake):
            fields = mullvad.rotate(CURRENT, CURRENT, rotate_keys=True, keep_keys_on_failure=True)
        self.assertEqual(calls, [False, True])
        self.assertEqual(fields['wg_private_key'], 'new-priv')
        self.assertEqual(fields['mullvad_device_id'], 'new-dev')

    def test_full_account_frees_the_oldest_other_device(self):
        devices = [
            {'id': 'new', 'name': 'new', 'created': '2026-11-01T00:00:00+00:00'},
            {'id': 'old', 'name': 'eager lemur', 'created': '2026-08-14T00:00:00+00:00'},
        ]
        deleted = []

        def delete(account, device_id):
            deleted.append(device_id)
            return 'deleted'

        with mock.patch.object(mullvad, 'list_devices', return_value=devices), \
             mock.patch.object(mullvad, '_device_delete_status', side_effect=delete):
            mullvad._free_device_slot('1234', keep_ids=['new'])
        self.assertEqual(deleted, ['old'])

    def test_matching_status_is_the_only_http_trigger(self):
        ob = {'mullvad_http_code': 404}
        self.assertTrue(mullvad._http_should_rotate(ob, 404))
        self.assertFalse(mullvad._http_should_rotate(ob, 200))
        self.assertFalse(mullvad._http_should_rotate(ob, None))


if __name__ == '__main__':
    unittest.main()
