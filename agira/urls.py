"""
URL configuration for agira project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static
from oauth2_provider import urls as oauth2_urls

from core import mcp_oauth

urlpatterns = [
    path('admin/', admin.site.urls),
    # OAuth 2.1 Authorization Server for the MCP server (core/mcp_oauth.py)
    path('oauth/register/', mcp_oauth.register_client, name='mcp_oauth_register'),
    path('oauth/', include((oauth2_urls.base_urlpatterns, 'oauth2_provider'), namespace='oauth2_provider')),
    path('.well-known/oauth-authorization-server', mcp_oauth.authorization_server_metadata),
    path('api/customgpt/', include('core.urls_api')),
    path('firstaid/', include('firstaid.urls')),
    path('', include('core.urls')),
]

# Serve media files in development
if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
