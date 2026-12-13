"""
OAuth 2.1 for the Agira MCP server — Agira is the Authorization Server.

The MCP server (``agira_mcp/``) runs under its own host and is the resource
server. A client (Claude, Jeeves) finds Agira through the MCP server's
protected resource metadata (RFC 9728), registers itself here (RFC 7591),
lets the user log in to Agira and approve, and gets a bearer token with scope
``mcp`` (authorization code + PKCE S256, django-oauth-toolkit under /oauth/).

The MCP server never sees a database: it forwards the bearer token to the
CustomGPT API as ``x-agira-oauth-token`` (next to the shared x-api-secret).
Agira resolves the acting user from it (``resolve_mcp_user``) and answers the
MCP server's validity check (``api_oauth_token_info``).

This is an *additional* way in. The personal ``mcp_token`` (``?token=`` /
``x-agira-user-token``) keeps working unchanged; nobody has to switch.
"""
import json
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

from django.conf import settings
from django.http import JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST
from oauth2_provider.models import get_application_model
from oauth2_provider.oauth2_validators import OAuth2Validator
from oauthlib.oauth2 import InvalidRequestError

SCOPE = 'mcp'
LOOPBACK_HOSTS = ('localhost', '127.0.0.1')
LOOPBACK_CALLBACK_PATH = '/callback'


# --------------------------------------------------------------------------
# Redirect URIs
# --------------------------------------------------------------------------
def is_loopback_uri(uri):
    parts = urlsplit(uri)
    return parts.scheme == 'http' and parts.hostname in LOOPBACK_HOSTS


def loopback_uris_match(uri, registered):
    """Compare two loopback URIs, ignoring the port (RFC 8252 §7.3)."""
    a, b = urlsplit(uri), urlsplit(registered)
    return (
        is_loopback_uri(uri) and is_loopback_uri(registered)
        and a.hostname == b.hostname
        and a.path == b.path
        and a.query == b.query
        and not a.fragment
        and '@' not in a.netloc
    )


def redirect_uri_allowed(uri):
    """Fixed allow-list from settings, plus loopback ``/callback`` on any port."""
    if not isinstance(uri, str):
        return False
    if uri in settings.MCP_OAUTH_ALLOWED_REDIRECT_URIS:
        return True
    parts = urlsplit(uri)
    try:
        parts.port  # raises ValueError for an invalid port
    except ValueError:
        return False
    return (
        is_loopback_uri(uri)
        and parts.path == LOOPBACK_CALLBACK_PATH
        and not parts.query and not parts.fragment
        and '@' not in parts.netloc
    )


class AgiraOAuth2Validator(OAuth2Validator):
    """Loopback redirect URIs match without port; only PKCE S256 is accepted."""

    def validate_redirect_uri(self, client_id, redirect_uri, request, *args, **kwargs):
        if super().validate_redirect_uri(client_id, redirect_uri, request, *args, **kwargs):
            return True
        if not is_loopback_uri(redirect_uri):
            return False
        return any(
            loopback_uris_match(redirect_uri, registered)
            for registered in request.client.redirect_uris.split()
        )

    def save_authorization_code(self, client_id, code, request, *args, **kwargs):
        if request.code_challenge_method != 'S256':
            raise InvalidRequestError(
                description='PKCE with code_challenge_method=S256 is required.',
                request=request,
            )
        return super().save_authorization_code(client_id, code, request, *args, **kwargs)


# --------------------------------------------------------------------------
# Access tokens
# --------------------------------------------------------------------------
def resolve_access_token(token, resource=''):
    """Return ``(user, expires_in_seconds)`` for a valid MCP access token, else None.

    Valid means: exists, not expired, carries scope ``mcp`` and belongs to an
    active Agira user. A token bound to a resource (RFC 8707 ``resource``
    parameter, sent by Claude and Jeeves) is only valid for that resource:
    ``resource`` is the public MCP URL the MCP server was called on and is
    prefix-matched by django-oauth-toolkit; without it such a token fails
    closed. Synchronous (touches the database).
    """
    if not token:
        return None
    oauth_request = SimpleNamespace(user=None, uri=resource or '', access_token=None)
    if not OAuth2Validator().validate_bearer_token(token, [SCOPE], oauth_request):
        return None
    user = getattr(oauth_request, 'user', None)
    if user is None or not user.active:
        return None
    access_token = getattr(oauth_request, 'access_token', None)
    expires_in = 0
    if access_token is not None and access_token.expires:
        expires_in = max(0, int((access_token.expires - timezone.now()).total_seconds()))
    return user, expires_in


# --------------------------------------------------------------------------
# Views: dynamic client registration and discovery
# --------------------------------------------------------------------------
def _error(error, description, status=400):
    return JsonResponse({'error': error, 'error_description': description}, status=status)


@csrf_exempt
@require_POST
def register_client(request):
    """Dynamic Client Registration (RFC 7591) for public clients with PKCE."""
    try:
        metadata = json.loads(request.body.decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        return _error('invalid_client_metadata', 'Body must be valid JSON.')
    if not isinstance(metadata, dict):
        return _error('invalid_client_metadata', 'Body must be a JSON object.')

    redirect_uris = metadata.get('redirect_uris')
    if (
        not isinstance(redirect_uris, list) or not redirect_uris
        or not all(redirect_uri_allowed(uri) for uri in redirect_uris)
    ):
        return _error('invalid_redirect_uri', 'redirect_uris contains a URI that is not allowed.')

    client_name = metadata.get('client_name')
    if not isinstance(client_name, str) or not client_name.strip():
        client_name = 'MCP-Client'
    client_name = client_name.strip()[:255]

    Application = get_application_model()
    application = Application.objects.create(
        name=client_name,
        user=None,
        client_type=Application.CLIENT_PUBLIC,
        authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
        redirect_uris=' '.join(redirect_uris),
        skip_authorization=False,
    )
    return JsonResponse({
        'client_id': application.client_id,
        'client_id_issued_at': int(time.time()),
        'client_name': application.name,
        'redirect_uris': redirect_uris,
        'grant_types': ['authorization_code', 'refresh_token'],
        'response_types': ['code'],
        'token_endpoint_auth_method': 'none',
    }, status=201)


@require_GET
def authorization_server_metadata(request):
    """Authorization server metadata (RFC 8414)."""
    issuer = settings.MCP_OAUTH_ISSUER
    return JsonResponse({
        'issuer': issuer,
        'authorization_endpoint': issuer + reverse('oauth2_provider:authorize'),
        'token_endpoint': issuer + reverse('oauth2_provider:token'),
        'registration_endpoint': issuer + reverse('mcp_oauth_register'),
        'revocation_endpoint': issuer + reverse('oauth2_provider:revoke-token'),
        'response_types_supported': ['code'],
        'grant_types_supported': ['authorization_code', 'refresh_token'],
        'code_challenge_methods_supported': ['S256'],
        'token_endpoint_auth_methods_supported': ['none'],
        'scopes_supported': [SCOPE],
    })
