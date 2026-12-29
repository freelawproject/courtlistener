"""Content Security Policies for views that need something other than ``SECURE_CSP``."""

from django.conf import settings

# Chrome checks form-action against every redirect a form submission leads to,
# not just the POST itself. Authorizing an OAuth client posts to us and then
# redirects to its redirect_uri, which is by definition another origin, so the
# site-wide "form-action: 'self'" blocks the whole flow. (Firefox does not
# enforce the directive across redirects, so this breaks in only some browsers.
# See https://github.com/w3c/webappsec-csp/issues/8.)
#
# Dropping the directive costs these views nothing: form-action is there to
# stop forms hidden in the third-party HTML we publish from posting elsewhere,
# so only use this on a page that renders none of that.
CSP_ALLOWING_FOREIGN_REDIRECT = {
    directive: sources
    for directive, sources in settings.SECURE_CSP.items()
    if directive != "form-action"
}
