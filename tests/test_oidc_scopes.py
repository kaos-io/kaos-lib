"""kaos_lib.oidc.scopes_for: the scopes `kaosctl login` asks Zitadel for."""
import urllib.parse

from kaos_lib import oidc

AUD = "urn:zitadel:iam:org:project:id:321:aud"
ROLES = "urn:zitadel:iam:org:projects:roles"


def test_audience_login_requests_role_claims_and_keeps_the_rest():
    scopes = oidc.scopes_for("321").split()
    assert scopes == ["openid", "profile", "offline_access", AUD, ROLES]


def test_login_without_audience_is_unchanged():
    assert oidc.scopes_for(None).split() == ["openid", "profile", "offline_access"]


def test_authorize_url_carries_the_roles_scope():
    url = oidc.build_authorize_url("https://z.test/authorize", "c", "http://127.0.0.1/cb", "ch", "st", "321")
    scope = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["scope"][0].split()
    assert ROLES in scope and AUD in scope
