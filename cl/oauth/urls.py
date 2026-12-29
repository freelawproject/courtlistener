"""URL routes for OAuth client registration, server metadata, and the OAuth and OIDC endpoints."""

from django.urls import include, path
from django.views.decorators.csp import csp_override
from oauth2_provider import views as oauth2_views
from oauth2_provider.urls import (
    app_name as oauth2_app_name,
)
from oauth2_provider.urls import (
    base_urlpatterns,
    oidc_urlpatterns,
)

from cl.lib.csp import CSP_ALLOWING_FOREIGN_REDIRECT
from cl.oauth import views

# Approving a client redirects the form to the client's own origin.
#
# Redeclared rather than wrapped in place: base_urlpatterns is a module-level
# list, so mutating its entries would follow every other importer.
authorize_urlpattern = path(
    "authorize/",
    csp_override(CSP_ALLOWING_FOREIGN_REDIRECT)(
        oauth2_views.AuthorizationView.as_view()
    ),
    name="authorize",
)

introspect_urlpattern = path(
    "introspect/", views.IntrospectTokenView.as_view(), name="introspect"
)

mcp_base_urlpatterns = [authorize_urlpattern, introspect_urlpattern] + [
    p
    for p in base_urlpatterns
    if not (p.name or "").startswith("device")
    and p.name not in ("authorize", "introspect")
]

mcp_oidc_urlpatterns = [
    p for p in oidc_urlpatterns if p.name != "rp-initiated-logout"
]

urlpatterns = [
    # RFC 8414 Authorization Server Metadata.
    path(
        ".well-known/oauth-authorization-server",
        views.OAuthMetadataView.as_view(),
        name="oauth2_metadata",
    ),
    # django-oauth-toolkit's OAuth 2.0 and OIDC routes.
    path(
        "o/",
        include(
            (mcp_base_urlpatterns + mcp_oidc_urlpatterns, oauth2_app_name)
        ),
    ),
]
