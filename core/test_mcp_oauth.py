"""OAuth 2.1 Authorization Server for the MCP server (core/mcp_oauth.py).

OAuth is an additional way in: the personal MCP token must keep working.
"""
import base64
import hashlib
import json
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.test import Client, RequestFactory, TestCase, override_settings
from django.utils import timezone
from oauth2_provider.models import AccessToken, get_application_model

from core.models import User, UserRole
from core.views_api import resolve_mcp_user

CLAUDE_REDIRECT = 'https://claude.ai/api/mcp/auth_callback'
JEEVES_REDIRECT = 'https://jeeves.example.de/verbindungen/oauth/callback/'
API_SECRET = 'test-secret-123'


def pkce_pair(verifier='v' * 64):
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b'=').decode()


def make_access_token(user, scope='mcp', expires_in=3600, token='access-123', resource=None):
    Application = get_application_model()
    app = Application.objects.create(
        name='Test', client_type=Application.CLIENT_PUBLIC,
        authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
        redirect_uris=CLAUDE_REDIRECT,
    )
    return AccessToken.objects.create(
        user=user, application=app, token=token, scope=scope,
        expires=timezone.now() + timedelta(seconds=expires_in),
        resource=resource or [],
    )


@override_settings(MCP_OAUTH_ISSUER='https://agira.example.de')
class MetadataTests(TestCase):
    def test_authorization_server_metadata(self):
        data = self.client.get('/.well-known/oauth-authorization-server').json()
        self.assertEqual(data['issuer'], 'https://agira.example.de')
        self.assertEqual(data['authorization_endpoint'], 'https://agira.example.de/oauth/authorize/')
        self.assertEqual(data['token_endpoint'], 'https://agira.example.de/oauth/token/')
        self.assertEqual(data['registration_endpoint'], 'https://agira.example.de/oauth/register/')
        self.assertEqual(data['code_challenge_methods_supported'], ['S256'])
        self.assertEqual(data['token_endpoint_auth_methods_supported'], ['none'])
        self.assertEqual(data['scopes_supported'], ['mcp'])


@override_settings(MCP_OAUTH_ALLOWED_REDIRECT_URIS=[CLAUDE_REDIRECT, JEEVES_REDIRECT])
class RegistrationTests(TestCase):
    def _register(self, payload):
        return self.client.post('/oauth/register/', json.dumps(payload), content_type='application/json')

    def test_claude_and_configured_callbacks_are_accepted(self):
        for uri in (CLAUDE_REDIRECT, JEEVES_REDIRECT, 'http://localhost:53682/callback',
                    'http://127.0.0.1:9/callback'):
            response = self._register({'client_name': 'X', 'redirect_uris': [uri]})
            self.assertEqual(response.status_code, 201, uri)
            self.assertEqual(response.json()['token_endpoint_auth_method'], 'none')

    def test_foreign_redirect_uris_are_rejected(self):
        for uri in ('https://evil.example/cb', 'http://localhost:1/other',
                    'http://localhost:1/callback?x=1', 'https://claude.ai/api/mcp/auth_callback/x'):
            response = self._register({'redirect_uris': [uri]})
            self.assertEqual(response.status_code, 400, uri)
            self.assertEqual(response.json()['error'], 'invalid_redirect_uri')

    def test_invalid_body_is_rejected(self):
        response = self.client.post('/oauth/register/', 'nope', content_type='application/json')
        self.assertEqual(response.status_code, 400)


@patch.dict('os.environ', {'CUSTOMGPT_API_SECRET': API_SECRET})
@override_settings(MCP_OAUTH_ALLOWED_REDIRECT_URIS=[CLAUDE_REDIRECT])
class AuthorizationCodeFlowTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='christian', email='c@example.com', name='Christian',
            role=UserRole.AGENT, password='pw',
        )
        response = self.client.post(
            '/oauth/register/',
            json.dumps({'client_name': 'Claude', 'redirect_uris': [CLAUDE_REDIRECT]}),
            content_type='application/json',
        )
        self.client_id = response.json()['client_id']

    def _authorize_params(self, challenge, method='S256'):
        return {
            'response_type': 'code', 'client_id': self.client_id,
            'redirect_uri': CLAUDE_REDIRECT, 'scope': 'mcp', 'state': 's1',
            'code_challenge': challenge, 'code_challenge_method': method,
        }

    def test_anonymous_user_is_sent_to_agira_login(self):
        _, challenge = pkce_pair()
        response = self.client.get('/oauth/authorize/', self._authorize_params(challenge))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response['Location'].startswith('/login/?next='))

    def test_full_flow_issues_a_token_that_resolves_the_user(self):
        verifier, challenge = pkce_pair()
        self.client.force_login(self.user)
        params = self._authorize_params(challenge)
        page = self.client.get('/oauth/authorize/', params)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Zugriff auf Agira')
        self.assertContains(page, 'claude.ai')

        response = self.client.post('/oauth/authorize/', {**params, 'allow': 'Zulassen'})
        self.assertEqual(response.status_code, 302)
        query = parse_qs(urlsplit(response['Location']).query)
        self.assertEqual(query['state'], ['s1'])

        token_response = Client().post('/oauth/token/', {
            'grant_type': 'authorization_code', 'code': query['code'][0],
            'redirect_uri': CLAUDE_REDIRECT, 'client_id': self.client_id,
            'code_verifier': verifier,
        })
        self.assertEqual(token_response.status_code, 200)
        access_token = token_response.json()['access_token']

        info = Client().get(
            '/api/customgpt/oauth/token-info',
            HTTP_X_API_SECRET=API_SECRET, HTTP_X_AGIRA_OAUTH_TOKEN=access_token,
        ).json()
        self.assertTrue(info['active'])
        self.assertEqual(info['user_id'], self.user.id)

    def test_plain_pkce_is_rejected(self):
        self.client.force_login(self.user)
        params = self._authorize_params('x' * 64, method='plain')
        response = self.client.post('/oauth/authorize/', {**params, 'allow': 'Zulassen'})
        self.assertNotIn('code=', response.get('Location', ''))


@patch.dict('os.environ', {'CUSTOMGPT_API_SECRET': API_SECRET})
class TokenInfoTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='agent', email='a@example.com', name='Agent', role=UserRole.AGENT,
        )

    def _info(self, token, secret=API_SECRET):
        return self.client.get(
            '/api/customgpt/oauth/token-info',
            HTTP_X_API_SECRET=secret, HTTP_X_AGIRA_OAUTH_TOKEN=token,
        )

    def test_requires_the_api_secret(self):
        make_access_token(self.user)
        self.assertEqual(self._info('access-123', secret='wrong').status_code, 401)

    def test_valid_token(self):
        make_access_token(self.user)
        data = self._info('access-123').json()
        self.assertTrue(data['active'])
        self.assertGreater(data['expires_in'], 3500)
        self.assertNotIn('access-123', json.dumps(data))

    def test_resource_bound_token_needs_the_matching_mcp_url(self):
        """Claude/Jeeves bind tokens to the MCP URL (RFC 8707)."""
        make_access_token(self.user, token='bound', resource=['https://agiramcp.example.de/oauth/mcp'])

        def info(resource):
            extra = {'HTTP_X_AGIRA_OAUTH_RESOURCE': resource} if resource else {}
            return self.client.get(
                '/api/customgpt/oauth/token-info', HTTP_X_API_SECRET=API_SECRET,
                HTTP_X_AGIRA_OAUTH_TOKEN='bound', **extra,
            ).json()['active']

        self.assertTrue(info('https://agiramcp.example.de/oauth/mcp'))
        self.assertFalse(info('https://agiramcp.example.de/mcp'))
        self.assertFalse(info('https://other.example.de/oauth/mcp'))
        self.assertFalse(info(None))

    def test_unknown_expired_wrong_scope_and_inactive_are_not_active(self):
        self.assertFalse(self._info('unknown').json()['active'])
        make_access_token(self.user, expires_in=-10, token='expired')
        self.assertFalse(self._info('expired').json()['active'])
        make_access_token(self.user, scope='read', token='other-scope')
        self.assertFalse(self._info('other-scope').json()['active'])
        make_access_token(self.user, token='inactive')
        self.user.active = False
        self.user.save()
        self.assertFalse(self._info('inactive').json()['active'])


class ResolveUserWithOAuthTests(TestCase):
    """OAuth wins over the personal token; the personal token keeps working."""

    def setUp(self):
        self.factory = RequestFactory()
        self.oauth_user = User.objects.create_user(
            username='oauth', email='o@example.com', name='OAuth', role=UserRole.AGENT,
        )
        self.token_user = User.objects.create_user(
            username='legacy', email='l@example.com', name='Legacy', role=UserRole.AGENT,
            mcp_token='known-token',
        )
        make_access_token(self.oauth_user)

    def test_oauth_header_resolves_user(self):
        request = self.factory.get('/api/customgpt/projects', HTTP_X_AGIRA_OAUTH_TOKEN='access-123')
        self.assertEqual(resolve_mcp_user(request), self.oauth_user)

    def test_oauth_header_wins_over_personal_token(self):
        request = self.factory.get(
            '/api/customgpt/projects',
            HTTP_X_AGIRA_OAUTH_TOKEN='access-123', HTTP_X_AGIRA_USER_TOKEN='known-token',
        )
        self.assertEqual(resolve_mcp_user(request), self.oauth_user)

    def test_personal_token_still_works(self):
        request = self.factory.get('/api/customgpt/projects', {'token': 'known-token'})
        self.assertEqual(resolve_mcp_user(request), self.token_user)

    def test_invalid_oauth_token_stays_anonymous_and_warns(self):
        request = self.factory.get('/api/customgpt/projects', HTTP_X_AGIRA_OAUTH_TOKEN='nope')
        with self.assertLogs('core.views_api', level='WARNING') as logs:
            self.assertIsNone(resolve_mcp_user(request))
        self.assertIn('OAuth', '\n'.join(logs.output))


class LoginNextTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='u', email='u@example.com', name='U', password='pw',
        )

    def test_local_next_with_query_is_followed(self):
        next_url = '/oauth/authorize/?response_type=code&client_id=abc'
        response = self.client.post('/login/', {'username': 'u', 'password': 'pw', 'next': next_url})
        self.assertEqual(response['Location'], next_url)

    def test_external_next_is_ignored(self):
        response = self.client.post(
            '/login/', {'username': 'u', 'password': 'pw', 'next': 'https://evil.example/'}
        )
        self.assertNotIn('evil', response['Location'])

    @override_settings(AZURE_AD_ENABLED=True)
    def test_azure_link_keeps_the_whole_next_url(self):
        response = self.client.get('/login/', {'next': '/oauth/authorize/?a=1&b=2'})
        self.assertContains(response, 'next=/oauth/authorize/%3Fa%3D1%26b%3D2')
