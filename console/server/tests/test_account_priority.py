"""Account routing priority read/write/batch API tests (offline)."""
from __future__ import annotations

import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from server import config, db, security
from server.routers import accounts
from server.services import accountcache, filelock, tencent, wb2api


class IsolatedRoutingTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.auth_dir = self.root / 'auths'
        self.auth_dir.mkdir()
        self.file = self.auth_dir / 'workbuddy-a.json'
        self.raw = {'account': {'uid': 'a'}, 'auth': {'accessToken': 'private-token'}, 'custom': 1}
        self.file.write_text(json.dumps(self.raw), encoding='utf-8')
        self.cfg = self.root / 'config.json'
        self.enterContext(mock.patch.multiple(
            config, DATA_DIR=self.root, AUTH_DIR=self.auth_dir, UPSTREAM_CONFIG=self.cfg,
            DB_PATH=self.root / 'isolated.db', USERS_FILE=self.root / 'users.json'))
        self.enterContext(mock.patch.object(db, '_conn', None))
        self.addCleanup(lambda: db._conn and db._conn.close())


class AccountPriorityApiTest(IsolatedRoutingTest):
    def setUp(self):
        super().setUp()
        self.app = FastAPI()
        self.app.include_router(accounts.router)
        self.app.dependency_overrides[security.current_user] = lambda: {'role': 'admin'}
        self.client = self.enterContext(TestClient(self.app))
        self.restart = self.enterContext(mock.patch.object(accounts.reload, 'request_restart'))
        self.enterContext(mock.patch.object(accounts.reload, 'request_reload_or_restart'))
        self.reload = self.enterContext(mock.patch.object(
            accounts.reload, 'proxy_routes_changed', return_value={'reload_scheduled': False}))
        self.audit = self.enterContext(mock.patch.object(security, 'audit'))
        self.enterContext(mock.patch.object(security, 'load_users', return_value={}))
        self.invalidate = self.enterContext(mock.patch.object(accountcache, 'invalidate'))
        self.url = f'/api/accounts/{self.file.name}/priority'
        self.batch = '/api/accounts/priorities'
        self.routing = '/api/accounts/routing'

    def test_admin_and_session_permissions(self):
        writes = [(self.url, {'priority': 8}),
                  (self.batch, {'items': [{'file': self.file.name, 'priority': 8}]}),
                  (self.routing, {'affinity': False})]
        self.app.dependency_overrides.clear()
        self.assertEqual(self.client.get(self.routing).status_code, 401)
        for uri, payload in writes:
            self.assertEqual(self.client.put(uri, json=payload).status_code, 401)
        self.app.dependency_overrides[security.current_user] = lambda: {'role': 'viewer'}
        self.assertEqual(self.client.get(self.routing).status_code, 200)
        for uri, payload in writes:
            self.assertEqual(self.client.put(uri, json=payload).status_code, 403)

        def token_user(request: Request):
            request.state.token_id = 7
            return {'role': 'admin'}

        self.app.dependency_overrides[security.current_user] = token_user
        self.assertEqual(self.client.put(self.routing, json={'affinity': False}).status_code, 403)
        self.audit.assert_not_called()
        self.assertEqual(json.loads(self.file.read_bytes()), self.raw)
        self.assertEqual(self.client.put(self.url, json={'priority': 8}).status_code, 200)

    def test_group_and_identity_checks_precede_any_mutation(self):
        other = self.root / 'group' / self.file.name
        other.parent.mkdir()
        other.write_bytes(self.file.read_bytes())
        groups = {2: {'id': 2, 'auth_dir': str(other.parent), 'name': '组'},
                  3: {'id': 3, 'auth_dir': '', 'name': '远端组'}}
        self.enterContext(mock.patch.object(accounts.upstreamsvc, 'get_upstream', side_effect=groups.get))
        entry = {'file': self.file.name, 'priority': -99, 'expected_uid': 'a', 'expected_realm': 'cn',
                 'expected_enterprise_id': ''}
        for wrong in ({'expected_uid': 'old-user'}, {'expected_realm': 'global'},
                      {'expected_enterprise_id': 'old-enterprise'}):
            r = self.client.put(self.batch, json={'upstream_id': 2, 'items': [{**entry, **wrong}]})
            self.assertFalse(r.json()['ok'])
            self.assertNotIn('private-', r.text)
            for field, value in (('priority', 5), ('weight', 5), ('disabled', True)):
                method = self.client.post if field == 'disabled' else self.client.put
                r = method(f'/api/accounts/{self.file.name}/{field}?upstream_id=2', json={field: value, **wrong})
                self.assertEqual(r.status_code, 409, r.text)
                self.assertNotIn('old-', r.text)
        self.assertEqual(other.read_bytes(), self.file.read_bytes())
        self.audit.assert_not_called()
        self.invalidate.assert_not_called()
        for group_id, status in ((3, 409), (4, 404)):
            r = self.client.put(self.batch, json={'upstream_id': group_id, 'items': [entry]})
            self.assertEqual(r.status_code, status)
        for changed in (True, False):
            r = self.client.put(self.batch, json={'upstream_id': '2', 'items': [entry]})
            self.assertEqual(r.json()['saved'], int(changed))
            self.assertEqual(r.json()['results'], [{'ok': True, 'file': self.file.name, 'uid': 'a',
                                                    'priority': -99, 'changed': changed}])
        self.assertEqual(json.loads(other.read_bytes())['priority'], -99)
        self.assertNotIn('priority', json.loads(self.file.read_bytes()))
        self.invalidate.assert_called_once_with(2)
        self.audit.assert_called_once()
        self.assertIn('upstream_id=2', str(self.audit.call_args))
        self.restart.assert_not_called()

    def test_bad_requests_cannot_clear_priority_or_use_the_default_group(self):
        self.file.write_text(json.dumps({**self.raw, 'priority': 11}), encoding='utf-8')
        before = self.file.read_bytes()
        items = [{'file': self.file.name, 'priority': 0}]
        for raw in (True, False, 0.0, 0.5, '1.0', -1, '', 2 ** 66):
            r = self.client.put(self.batch, json={'upstream_id': raw, 'items': items})
            self.assertEqual(r.status_code, 400, r.text)
        for url, payload in (
            (self.url, {}), (self.url, {'priority': 0, 'upstream_id': 2}),
            (self.url, {'priority': 0, 'expected_uid': None}),
            (self.url + '?upstream_id=2&upstream_id=0', {'priority': 0}),
            (self.batch + '?upstream_id=2', {'items': items}),
            (self.routing + '?upstream_id=2', {'affinity': False}),
            (self.routing, {'upstream_id': 2, 'affinity': False}),
            (self.routing, {}), (self.routing, {'unknown': True}),
        ):
            self.assertEqual(self.client.put(url, json=payload).status_code, 400, (url, payload))
        for url, raw in ((self.url, '{"priority":5,"priority":0}'),
                         (self.routing, '{"affinity":false,"affinity":true}'),
                         (self.batch, '{"upstream_id":2,"upstream_id":0,"items":[] }')):
            r = self.client.put(url, content=raw, headers={'content-type': 'application/json'})
            self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(self.file.read_bytes(), before)
        self.audit.assert_not_called()
        self.invalidate.assert_not_called()

    def test_partial_batch_including_refresh_conflict_and_duplicate_files(self):
        second = self.auth_dir / 'workbuddy-b.json'
        second.write_text(json.dumps({'uid': 'b', 'accessToken': 'private-t'}))
        with filelock.refresh_lock(self.file):
            r = self.client.put(self.batch, json={'items': [
                {'file': self.file.name, 'priority': 5},
                {'file': second.name, 'priority': 7, 'upstream_id': 2},
                {'file': second.name, 'priority': 8},
                {'file': second.name, 'priority': 9}, None, 5,
            ]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([i['ok'] for i in r.json()['results']], [False, False, True, False, False, False])
        self.assertEqual(r.json()['saved'], 1)
        self.assertEqual(json.loads(second.read_bytes())['priority'], 8)
        self.assertNotIn('priority', json.loads(self.file.read_bytes()))
        self.assertNotIn(str(self.root), r.text)
        self.assertNotIn('private-', r.text)
        self.invalidate.assert_called_once()
        self.restart.assert_not_called()

    def test_priority_and_weight_confirm_write_and_allow_hot_reload(self):
        weight_url = f'/api/accounts/{self.file.name}/weight'
        body = {'weight': 2, 'reload': False, 'expected_uid': 'a'}
        with mock.patch.object(tencent, '_atomic_write_json'):
            self.assertEqual(self.client.put(self.url, json={'priority': 9}).status_code, 409)
            self.assertEqual(self.client.put(weight_url, json=body).status_code, 409)
        self.audit.assert_not_called()
        self.invalidate.assert_not_called()
        self.assertTrue(self.client.put(weight_url, json=body).json()['changed'])
        self.assertFalse(self.client.put(weight_url, json=body).json()['changed'])
        self.invalidate.assert_called_once()
        self.restart.assert_not_called()
        self.client.put(weight_url, json={'weight': 0})
        self.restart.assert_called_once()

    def test_policy_status_and_reload_feedback(self):
        r = self.client.put(self.routing, json={'affinity': False})
        self.assertEqual(r.json(), dict(config.DEFAULT_ACCOUNT_ROUTING, affinity=False,
                                        mirrored=False, reload_scheduled=False))
        self.assertFalse(self.cfg.exists())
        self.assertFalse(self.client.get(self.routing).json()['affinity'])
        self.reload.assert_not_called()
        self.cfg.write_text('{"account_routing":{"affinity":true,"strategy":"round_robin"}}')
        self.assertTrue(self.client.get(self.routing).json()['affinity'])
        self.reload.return_value = {'reload_scheduled': False, 'reload_hint': 'manual'}
        r = self.client.put(self.routing, json={'affinity_ttl_seconds': 0})
        self.assertEqual(r.json(), dict(config.DEFAULT_ACCOUNT_ROUTING, affinity_ttl_seconds=0,
                                        strategy='round_robin', mirrored=True, reload_scheduled=False,
                                        reload_hint='manual'))
        self.client.put(self.routing, json={'affinity_ttl_seconds': 0})
        self.reload.assert_awaited_once()
        self.reload.side_effect = OSError('private-path')
        r = self.client.put(self.routing, json={'failover': 'fail_closed'})
        self.assertEqual(r.json()['reload_hint'], 'unknown')
        self.assertNotIn('private-', r.text)
        self.assertEqual(self.client.get(self.routing).json()['failover'], 'fail_closed')

    def test_invalid_existing_gateway_config_is_not_replaced_or_reported_as_success(self):
        for malformed in ('{', '[]', '{"account_routing":"private-path"}',
                          '{"account_routing":{"failover":"private-path"}}',
                          '{"account_routing":{},"account_routing":{}}',
                          '{"account_routing":{"Affinity":true}}',
                          '{"account_routing":{"affinity":true,"affinity":false}}'):
            self.cfg.write_text(malformed)
            for r in (self.client.get(self.routing), self.client.put(self.routing, json={'affinity': True})):
                self.assertEqual(r.status_code, 409, r.text)
                self.assertNotIn('private-', r.text)
            self.assertEqual(self.cfg.read_text(), malformed)
        self.assertIsNone(db.get_setting('account_routing'))
        self.reload.assert_not_called()
        self.audit.assert_not_called()

    def test_list_includes_priority_default_zero(self):
        rows = wb2api.list_auth_accounts(self.auth_dir)
        self.assertEqual(rows[0]['priority'], 0)

    def test_import_overwrite_preserves_or_explicitly_clears_priority(self):
        def upload(raw):
            r = self.client.post('/api/accounts/upload?overwrite=true',
                                 files={'files': ('multi.json', json.dumps({'accounts': [raw]}))})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertTrue(r.json()['ok'], r.text)
            return json.loads(self.file.read_bytes())

        self.assertEqual(upload({**self.raw, 'priority': -1000})['priority'], -1000)
        self.assertEqual(upload(self.raw)['priority'], -1000)
        self.assertNotIn('priority', upload({**self.raw, 'priority': 0}))

    def test_set_priority_roundtrip_and_clear(self):
        r = self.client.put(f'/api/accounts/{self.file.name}/priority', json={'priority': -20})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()['priority'], -20)
        self.assertEqual(json.loads(self.file.read_text())['priority'], -20)
        self.assertEqual(json.loads(self.file.read_text())['custom'], 1)
        self.restart.assert_not_called()
        self.assertFalse(r.json()['reload_triggered'])
        r = self.client.put(f'/api/accounts/{self.file.name}/priority', json={'priority': 0})
        self.assertEqual(r.status_code, 200)
        self.assertNotIn('priority', json.loads(self.file.read_text()))

    def test_invalid_priority_rejected_without_write(self):
        for value in (1001, -1001, True, 1.0, -0.0, 1.5, 'x', None):
            with self.subTest(value=value):
                r = self.client.put(f'/api/accounts/{self.file.name}/priority', json={'priority': value})
                self.assertEqual(r.status_code, 400)
                self.assertEqual(json.loads(self.file.read_text()), self.raw)

    def test_batch_save_partial_failure_keeps_success_and_draft_is_returned(self):
        second = self.auth_dir / 'workbuddy-b.json'
        second.write_text(json.dumps({'account': {'uid': 'b'}, 'auth': {'accessToken': 't'}}))
        r = self.client.put('/api/accounts/priorities', json={'items': [
            {'file': self.file.name, 'priority': 10},
            {'file': second.name, 'priority': -30},
            {'file': 'workbuddy-missing.json', 'priority': -20},
            {'file': second.name, 'priority': 5000},
        ]})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertFalse(body['ok'])
        self.assertEqual(body['saved'], 2)
        self.assertEqual([x['ok'] for x in body['results']], [True, True, False, False])
        self.assertEqual(json.loads(self.file.read_text())['priority'], 10)
        self.assertEqual(json.loads(second.read_text())['priority'], -30)

    def test_reload_rewrite_preserves_priority_and_weight(self):
        from server.routers import accounts
        self.file.write_text(json.dumps({**self.raw, 'priority': -20, 'weight': 3}))
        result = accounts._uploaded_account(json.loads(self.file.read_text()), self.file.name)
        self.assertEqual(result['priority'], -20)
        self.assertEqual(result['weight'], 3)

    def test_upload_rejects_out_of_range_priority(self):
        from server.routers import accounts
        with self.assertRaises(ValueError):
            accounts._uploaded_account({**self.raw, 'priority': 2000}, self.file.name)


class AccountPriorityServiceTest(IsolatedRoutingTest):
    def test_ambiguous_priority_uses_go_read_order_but_is_never_silently_rewritten(self):
        for suffix, expected in (('"priority":2,"Priority":3', 3),
                                 ('"priority":2,"Priority":3,"priority":4', 4),
                                 ('"priority":2,"priority":0', 0)):
            original = json.dumps(self.raw)[:-1] + ',' + suffix + '}'
            self.file.write_text(original, encoding='utf-8')
            self.assertEqual(wb2api.list_auth_accounts()[0]['priority'], expected)
            with self.assertRaises(ValueError):
                wb2api.set_account_priority(self.file.name, 0)
            with self.assertRaises(ValueError):
                accounts._uploaded_account(wb2api.read_account_file(self.file.name), self.file.name)
            with self.assertRaises(ValueError):
                tencent.write_auth_file({'uid': 'a', 'access_token': 'new', 'expires_at': 0})
            self.assertEqual(self.file.read_text(), original)
        self.file.write_text(json.dumps({**self.raw, 'Priority': -20}), encoding='utf-8')
        wb2api.set_account_priority(self.file.name, 0)
        self.assertEqual(json.loads(self.file.read_bytes()), self.raw)

    def test_strict_priority_grammar_and_runtime_status(self):
        for raw, effective in ((' +002 ', 2), (' -0 ', 0), ('-1200', -1000), (1500, 1000),
                               (2.0, 0), (True, 0), ('1_2', 0), ('１２', 0), (2**63, 0),
                               ('1' * 5000, 0), ('0' * 20 + '1', 0), ([], 0)):
            self.assertEqual(wb2api._priority_of({'priority': raw}), effective)
        row = {'uid': 'a', 'priority': 10}
        for value in (2, 0, -1000, 12.0, True, '1', None, -1001):
            wb2api.merge_pool_status([row], {'accounts': [{'uid': 'a', 'priority': value}]})
            self.assertEqual(row['priority'], 10)
            if type(value) is int and abs(value) <= 1000:
                self.assertEqual(row.get('active_priority'), value)
            else:
                self.assertNotIn('active_priority', row)
        wb2api.merge_pool_status([row], {'accounts': [{'uid': 'a'}]})
        self.assertNotIn('active_priority', row)

    def test_priority_retry_preserves_credentials_and_rejects_conflicting_edits(self):
        def edit(_fd):
            if sync.call_count == 1:
                self.file.write_text(json.dumps(external), encoding='utf-8')

        for update in ({'account': {'uid': 'another'}}, {'priority': 8}, {'weight': 4, 'credit_reserve': 9}):
            self.file.write_text(json.dumps(self.raw), encoding='utf-8')
            external = {**self.raw, 'auth': {'accessToken': 'fresh-private-token'}, **update}
            with mock.patch.object(tencent.os, 'fsync', side_effect=edit) as sync:
                if 'account' in update or 'priority' in update:
                    with self.assertRaises(tencent.AuthFileChangedError):
                        wb2api.set_account_priority(self.file.name, 5)
                else:
                    wb2api.set_account_priority(self.file.name, 5)
                    external['priority'] = 5
            self.assertEqual(json.loads(self.file.read_bytes()), external)
        self.assertFalse(list(self.auth_dir.glob('*.tmp')))

    def test_relogin_and_refresh_preserve_renamed_disabled_flat_file(self):
        disabled = self.file.with_name('workbuddy-custom.json.disabled')
        self.file.rename(disabled)
        disabled.write_text(json.dumps({'uid': 'a', 'accessToken': 'old', 'priority': ' -8 ',
                                        'weight': 3, 'credit_reserve': 9}))
        tencent.update_auth_tokens(disabled.name, {'access_token': 'new'}, self.auth_dir)
        self.assertEqual(json.loads(disabled.read_bytes())['priority'], ' -8 ')
        login = {'uid': 'a', 'access_token': 'rotated', 'expires_at': 0}
        self.assertEqual(tencent.write_auth_file(login, self.auth_dir), (disabled.name, True))
        saved = json.loads(disabled.read_bytes())
        self.assertEqual((saved['priority'], saved['weight'], saved['credit_reserve']), (-8, 3, 9))
        self.assertFalse(list(self.auth_dir.glob('workbuddy*.json')))

    def test_concurrent_policy_patches_merge_without_losing_gateway_fields(self):
        self.cfg.write_text(json.dumps({'api_key': 'private-key', 'account_routing': {
            'strategy': ' ROUND_ROBIN ', 'future': {'enabled': True}}}))
        db.set_setting('account_routing', {'strategy': 'priority_fill'})
        self.assertEqual(config.account_routing_config()['strategy'], 'round_robin')
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(config.save_account_routing_config, (
                {'affinity': False}, {'affinity_ttl_seconds': 0}, {'failover': 'fail_closed'})))
        expected = {'strategy': 'round_robin', 'affinity': False,
                    'affinity_ttl_seconds': 0, 'failover': 'fail_closed'}
        self.assertEqual(db.get_setting('account_routing'), expected)
        self.assertEqual(config.account_routing_config(), expected)
        self.assertEqual(json.loads(self.cfg.read_bytes()), {
            'api_key': 'private-key', 'account_routing': {**expected, 'future': {'enabled': True}}})

    def test_sql_failure_rolls_back_only_our_own_gateway_write(self):
        initial = {'api_key': 'private', 'account_routing': {'strategy': 'round_robin'}}
        self.cfg.write_text(json.dumps(initial))
        db.set_setting('account_routing', initial['account_routing'])
        db.connect().execute("""
            CREATE TEMP TRIGGER fail_policy BEFORE INSERT ON settings
            WHEN NEW.key='account_routing'
            BEGIN SELECT RAISE(FAIL, 'private-error'); END
        """)
        with self.assertRaises(config.AccountRoutingError):
            config.save_account_routing_config({'affinity': False})
        self.assertEqual(json.loads(self.cfg.read_bytes()), initial)
        self.assertEqual(db.get_setting('account_routing'), initial['account_routing'])

        def external_save(key, update, default):
            update(default)
            self.cfg.write_text('{"external":true}')
            raise RuntimeError('commit failed')

        with mock.patch.object(db, 'update_setting', side_effect=external_save):
            with self.assertRaisesRegex(config.AccountRoutingError, '核对两端'):
                config.save_account_routing_config({'affinity': False})
        self.assertEqual(json.loads(self.cfg.read_bytes()), {'external': True})

    def test_external_edit_during_file_write_aborts_transaction(self):
        self.cfg.write_text('{"account_routing":{"failover":"fail_closed"}}')
        db.connect()

        def change(_fd):
            self.cfg.write_text('{"external":true}')

        with mock.patch.object(tencent.os, 'fsync', side_effect=change):
            with self.assertRaises(config.AccountRoutingError):
                config.save_account_routing_config({'affinity': False})
        self.assertEqual(json.loads(self.cfg.read_bytes()), {'external': True})
        self.assertIsNone(db.get_setting('account_routing'))

    def test_priority_read_write_and_clear(self):
        self.assertEqual(wb2api.list_auth_accounts(self.auth_dir)[0]['priority'], 0)
        wb2api.set_account_priority(self.file.name, -20, self.auth_dir)
        self.assertEqual(json.loads(self.file.read_text())['priority'], -20)
        self.assertEqual(wb2api.list_auth_accounts(self.auth_dir)[0]['priority'], -20)
        wb2api.set_account_priority(self.file.name, 0, self.auth_dir)
        self.assertNotIn('priority', json.loads(self.file.read_text()))

    def test_batch_priorities_partial_failure_preserves_success(self):
        second = self.auth_dir / 'workbuddy-b.json'
        second.write_text(json.dumps({'account': {'uid': 'b'}, 'auth': {'accessToken': 't'}}))
        out = wb2api.save_account_priorities([
            {'file': self.file.name, 'priority': 10},
            {'file': second.name, 'priority': -30},
            {'file': 'workbuddy-missing.json', 'priority': -20},
            {'file': second.name, 'priority': 5000},
        ], self.auth_dir)
        self.assertEqual([x['ok'] for x in out], [True, True, False, False])
        self.assertEqual(json.loads(self.file.read_text())['priority'], 10)
        self.assertEqual(json.loads(second.read_text())['priority'], -30)

    def test_write_auth_file_preserves_and_clears_priority(self):
        from server.services import tencent
        base = {'uid': 'u1', 'access_token': 'tok', 'refresh_token': '', 'expires_at': 0,
                'domain': '', 'realm': 'cn', 'enterprise_id': '', 'nickname': 'n',
                'device_token': '', 'proxy': ''}
        name, existed = tencent.write_auth_file(base, self.auth_dir)
        self.assertFalse(existed)
        path = self.auth_dir / name
        self.assertNotIn('priority', json.loads(path.read_text()))
        raw = json.loads(path.read_text())
        raw['priority'] = -20
        path.write_text(json.dumps(raw))
        # Re-login/overwrite without priority preserves old value.
        name2, existed2 = tencent.write_auth_file({**base, 'refresh_succeeded_at': 1}, self.auth_dir)
        self.assertTrue(existed2)
        self.assertEqual(json.loads((self.auth_dir / name2).read_text())['priority'], -20)
        # Explicit 0 clears; explicit value overrides.
        tencent.write_auth_file({**base, 'priority': 0}, self.auth_dir)
        self.assertNotIn('priority', json.loads((self.auth_dir / name2).read_text()))
        tencent.write_auth_file({**base, 'priority': 30}, self.auth_dir)
        self.assertEqual(json.loads((self.auth_dir / name2).read_text())['priority'], 30)

    def test_routing_policy_validates_and_mirrors_to_upstream_config(self):
        upstream_cfg = self.root / 'upstream-config.json'
        upstream_cfg.write_text(json.dumps({'api_key': 'keep', 'proxies': {'px-a': 'http://a:1'}}))
        from server import db
        with mock.patch.object(config, 'UPSTREAM_CONFIG', upstream_cfg):
            default = config.account_routing_config()
            self.assertEqual(default['failover'], 'tier_fallback')
            saved = config.save_account_routing_config({
                'strategy': 'priority_fill', 'affinity': False,
                'affinity_ttl_seconds': 120, 'failover': 'fail_closed',
            })
            self.assertEqual(saved['strategy'], 'priority_fill')
            self.assertFalse(saved['affinity'])
            mirrored = json.loads(upstream_cfg.read_text())
            self.assertEqual(mirrored['account_routing'], saved)
            self.assertEqual(mirrored['api_key'], 'keep')
            self.assertEqual(mirrored['proxies'], {'px-a': 'http://a:1'})
            self.assertEqual(db.get_setting('account_routing'), saved)
            for bad in ({'strategy': 'x'}, {'affinity': 'no'}, {'failover': 'x'},
                        {'affinity_ttl_seconds': 90000}, {'affinity_ttl_seconds': True},
                        {'affinity_ttl_seconds': 12.5}, {'affinity_ttl_seconds': '30'},
                        {'affinity_ttl_seconds': float('nan')}):
                with self.assertRaises(ValueError, msg=repr(bad)):
                    config.save_account_routing_config(bad)
            # 整数值的 float 仍按整数接受（JSON 数字序列化可能给 120.0）。
            saved_float = config.save_account_routing_config({'affinity_ttl_seconds': 120.0})
            self.assertEqual(saved_float['affinity_ttl_seconds'], 120)
