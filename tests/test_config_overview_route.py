"""The configuration view is role-bound and never changes settings."""
import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock
from urllib.parse import parse_qs, urlparse

from veil.server.local_http import LocalRequestHandler


class ConfigOverviewRouteTests(TestCase):
    def setUp(self):
        self.models = Mock()
        self.models.public.return_value = {
            'use': {'peter': 'builtin:chat', 'dream': 'follow-chat'},
            'use_explicit': {'peter': True},
            'endpoints': [{'key_hint': 'fixture-secret-hint'}],
        }
        self.models.chosen.return_value = ('builtin:chat', 'Chat', {'model': 'fixture-chat'})
        self.memory = Mock(retrieval_settings={'stopwords_enabled': True, 'candidate_k': 20}, store=None)
        self.memory.association_status.return_value = {
            'available': True, 'recall_enabled': False, 'enabled': True,
            'effective_mode': 'disabled', 'persistence_path': 'fixture/recall-association.json',
        }
        hub = SimpleNamespace(chat=SimpleNamespace(
            cfg=SimpleNamespace(id='fixture', models=self.models, provider={'model': 'fixture-chat'},
                                memory={'enabled': True, 'recall': {'enabled': False}}),
            memory=self.memory,
        ))
        self.request = LocalRequestHandler.__new__(LocalRequestHandler)
        self.request.server = SimpleNamespace(hub=hub, token='fixture-token', gateway_token=None, server_address=('127.0.0.1', 65000))
        self.request.headers = {'Host': '127.0.0.1:65000', 'X-Token': 'fixture-token'}
        self.request.path = '/api/config/overview'

    def test_get_returns_scoped_safe_projection(self):
        response = self.request._get_config_overview(urlparse(self.request.path), parse_qs(urlparse(self.request.path).query))
        status, view = response.status_code, json.loads(response.body)
        self.assertEqual(200, status)
        self.assertEqual({'role_id': 'fixture'}, view['scope'])
        self.assertNotIn('fixture-secret-hint', str(view))
        by_key = {e['key']: e for e in view['entries']}
        self.assertEqual('builtin:chat', by_key['models.peter']['effective']['value'])
        self.assertEqual(('follow-chat', 'builtin:chat'),
                         (by_key['models.dream']['configured']['value'], by_key['models.dream']['effective']['value']))
        # Association overview reflects association_status(): saved True, effective False when recall disabled.
        assoc = by_key['memory.recall.association_enabled']
        self.assertEqual((assoc['configured']['value'], assoc['effective']['value']), (True, False))

    def test_unknown_role_selection_does_not_echo_unvalidated_text(self):
        self.models.public.return_value['use']['glance'] = 'fixture-private-value'
        response = self.request._get_config_overview(urlparse(self.request.path), {})
        self.assertNotIn(b'fixture-private-value', response.body)

    def test_cannot_select_another_role(self):
        self.request.path += '?role=another'
        response = self.request._get_config_overview(urlparse(self.request.path), parse_qs(urlparse(self.request.path).query))
        self.assertEqual(400, response.status_code)
        self.models.public.assert_not_called()

    def test_requires_existing_request_guard(self):
        del self.request.headers['X-Token']
        from starlette.applications import Starlette
        from starlette.testclient import TestClient
        app = Starlette(routes=type(self.request).routes(self.request.server))
        with TestClient(app, base_url='http://127.0.0.1:65000') as client:
            self.assertEqual(403, client.get(self.request.path).status_code)
        self.models.public.assert_not_called()
