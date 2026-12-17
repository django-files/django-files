import json
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.contrib.sessions.backends.cache import SessionStore
from django.core.cache import cache
from django.core.management import call_command
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from djangofiles.test_utils import TEST_PASSWORD, WRONG_PASSWORD
from oauth.models import ApiToken, CustomUser, Github, PasskeyCredential, UserInvites
from oauth.views import post_login
from settings.managers import CACHE_KEY as SITE_SETTINGS_CACHE_KEY
from settings.models import SiteSettings

MARKER = "native_auth_state"
NATIVE_LOGIN_PAGE = "/oauth/?state=iOSApp"
BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Version/17.0 Safari/605.1.15"
)
APP_UA = "DjangoFiles iOS/1.0"
WEB_AGE = 3600
MOBILE_AGE = 7200


def _stub_provider_account(provider_id="4242"):
    """Stands in for the provider token exchange + profile fetch."""
    return SimpleNamespace(
        id=provider_id,
        username="nativeuser",
        first_name="Native",
        process_login=lambda site_settings: None,
        update_profile=lambda user: None,
    )


class _NativeAuthCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        # oauth_show only renders the login page once an admin exists.
        CustomUser.objects.create_superuser(username="nativeadmin", password=TEST_PASSWORD)  # nosec  # NOSONAR
        cls.user = CustomUser.objects.create_user(username="nativeuser", password=TEST_PASSWORD)  # nosec  # NOSONAR
        Github.objects.create(user=cls.user, id="4242")

    def setUp(self):
        # SiteSettings.objects.settings() caches in Redis, which survives the
        # per-test DB rollback; clear it so each test sees its own values.
        cache.delete(SITE_SETTINGS_CACHE_KEY)
        site = SiteSettings.objects.settings()
        site.show_setup = False
        site.github_client_id = "gh-client"
        site.google_client_id = "google-client"
        site.passkey_auth = True
        site.save()
        cache.delete(SITE_SETTINGS_CACHE_KEY)
        patcher = patch("oauth.views.dispatch_webhook_event")
        patcher.start()
        self.addCleanup(patcher.stop)

    def provider_state(self, path):
        """Hit a provider entry point and return the state it sends to the provider."""
        response = self.client.get(path)
        self.assertEqual(response.status_code, 302)
        return parse_qs(urlsplit(response["Location"]).query)["state"][0]

    def callback(self, state, user_agent=BROWSER_UA, account=None):
        with patch("oauth.views.route_callback", return_value=account or _stub_provider_account()):
            return self.client.get(
                reverse("oauth:callback", kwargs={"oauth_provider": "github"}),
                {"code": "provider-code", "state": state},
                HTTP_USER_AGENT=user_agent,
            )


@override_settings(SESSION_COOKIE_AGE=WEB_AGE, SESSION_MOBILE_AGE=MOBILE_AGE)
class OauthCallbackSessionTest(_NativeAuthCase):
    """The callback URL carries the CSRF nonce as ?state=; it must not be read as a client name."""

    def test_web_callback_uses_browser_label_and_normal_age(self):
        nonce = self.provider_state(reverse("oauth:github"))
        response = self.callback(nonce)
        self.assertEqual(response.status_code, 302)
        self.assertFalse(response["Location"].startswith("djangofiles://"))
        session = self.client.session
        self.assertEqual(session["_auth_user_id"], str(self.user.pk))
        self.assertNotIn(nonce, session["user_agent"])
        self.assertNotIn("Application", session["user_agent"])
        self.assertIn("Safari", session["user_agent"])
        self.assertEqual(session.get_expiry_age(), WEB_AGE)

    def test_native_callback_is_labelled_ios_app_with_mobile_age(self):
        state = self.provider_state(reverse("oauth:github") + "?state=iOSApp")
        self.assertTrue(state.startswith("iOSApp."))
        response = self.callback(state)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("djangofiles://oauth/callback?token="))
        session = self.client.session
        self.assertEqual(session["user_agent"], "iOSApp Application")
        self.assertEqual(session.get_expiry_age(), MOBILE_AGE)
        self.assertEqual(ApiToken.objects.filter(user=self.user).count(), 1)

    def test_web_callback_from_the_app_webview_is_still_a_mobile_session(self):
        nonce = self.provider_state(reverse("oauth:github"))
        self.callback(nonce, user_agent=APP_UA)
        session = self.client.session
        self.assertEqual(session["user_agent"], "iOS Application")
        self.assertNotIn(nonce, session["user_agent"])
        self.assertEqual(session.get_expiry_age(), MOBILE_AGE)

    def test_other_post_login_callers_still_read_state_from_the_request(self):
        def run(query):
            request = RequestFactory().get("/anywhere/", query, HTTP_USER_AGENT=BROWSER_UA)
            request.user = self.user
            request.session = SessionStore()
            post_login(request)
            return request.session

        native = run({"state": "iOSApp"})
        self.assertEqual(native["user_agent"], "iOSApp Application")
        self.assertEqual(native.get_expiry_age(), MOBILE_AGE)
        plain = run({})
        self.assertIn("Safari", plain["user_agent"])
        self.assertEqual(plain.get_expiry_age(), WEB_AGE)


class NativeMarkerTest(_NativeAuthCase):
    """native_auth_state must describe only the current entry request."""

    def marker(self):
        return self.client.session.get(MARKER)

    def test_native_login_page_sets_exactly_the_marker(self):
        self.client.get(NATIVE_LOGIN_PAGE)
        self.assertEqual(self.marker(), "iOSApp")

    def test_arbitrary_state_is_not_stored(self):
        self.client.get("/oauth/?state=foo")
        self.assertIsNone(self.marker())

    def test_plain_or_unknown_login_page_clears_a_stale_marker(self):
        for query in ("", "?state=foo"):
            with self.subTest(query=query):
                self.client.get(NATIVE_LOGIN_PAGE)
                self.assertEqual(self.marker(), "iOSApp")
                self.client.get("/oauth/" + query)
                self.assertIsNone(self.marker())

    def test_plain_provider_hit_clears_a_stale_marker(self):
        for provider in ("github", "google", "discord"):
            with self.subTest(provider=provider):
                self.client.get(NATIVE_LOGIN_PAGE)
                self.assertEqual(self.marker(), "iOSApp")
                state = self.provider_state(reverse(f"oauth:{provider}"))
                self.assertIsNone(self.marker())
                self.assertFalse(state.startswith("iOSApp."))

    def test_native_provider_hit_issues_a_native_nonce_then_plain_hit_does_not(self):
        native_state = self.provider_state(reverse("oauth:github") + "?state=iOSApp")
        self.assertTrue(native_state.startswith("iOSApp."))
        self.assertEqual(self.marker(), "iOSApp")
        plain_state = self.provider_state(reverse("oauth:github"))
        self.assertFalse(plain_state.startswith("iOSApp."))
        self.assertEqual(self.client.session["oauth_state"], plain_state)
        self.assertIsNone(self.marker())

    def test_webhook_authorization_ignores_a_stale_marker(self):
        self.client.get(NATIVE_LOGIN_PAGE)
        response = self.client.get(reverse("oauth:webhook"))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(parse_qs(urlsplit(response["Location"]).query)["state"][0].startswith("iOSApp."))
        self.assertIsNone(self.marker())

    def test_invite_signup_ignores_a_stale_marker(self):
        # Marker left behind by a crafted /oauth/?state=iOSApp link, then a
        # visitor follows a real invite link. Invite signups are never native.
        invite = UserInvites.objects.create(owner=self.user)
        self.client.get(NATIVE_LOGIN_PAGE)
        self.assertEqual(self.marker(), "iOSApp")
        invite_url = reverse("home:invite-oauth", kwargs={"invite": invite.invite, "provider": "github"})
        state = self.provider_state(invite_url)
        self.assertFalse(state.startswith("iOSApp."))
        self.assertIsNone(self.marker())
        self.assertEqual(self.client.session["oauth_invite"], invite.invite)

        # The new account lands on the web username step, not on a
        # djangofiles:// handoff with a freshly minted API token.
        response = self.callback(state, account=_stub_provider_account("7777"))
        self.assertEqual(response["Location"], reverse("oauth:username"))
        self.assertEqual(ApiToken.objects.count(), 0)

    def test_invite_link_cannot_start_a_native_flow(self):
        # Unlike /oauth/<provider>/, the invite entry point has no native form:
        # ?state=iOSApp on it must not mark the flow native either.
        invite = UserInvites.objects.create(owner=self.user)
        invite_url = reverse("home:invite-oauth", kwargs={"invite": invite.invite, "provider": "github"})
        state = self.provider_state(invite_url + "?state=iOSApp")
        self.assertFalse(state.startswith("iOSApp."))
        self.assertIsNone(self.marker())

    def test_password_login_clears_the_marker(self):
        self.client.get(NATIVE_LOGIN_PAGE)
        self.assertEqual(self.marker(), "iOSApp")
        response = self.client.post(reverse("oauth:login"), {"username": "nativeuser", "password": TEST_PASSWORD})
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(self.marker())

    def test_failed_password_attempt_keeps_the_marker_for_the_passkey_fallback(self):
        self.client.get(NATIVE_LOGIN_PAGE)
        response = self.client.post(reverse("oauth:login"), {"username": "nativeuser", "password": WRONG_PASSWORD})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.marker(), "iOSApp")

    def test_stale_marker_does_not_turn_the_settings_link_flow_into_a_native_login(self):
        # Marker left behind by a crafted /oauth/?state=iOSApp link, then the
        # signed-in user presses "Link GitHub" on the settings page.
        self.client.force_login(self.user)
        session = self.client.session
        session[MARKER] = "iOSApp"
        session.save()
        state = self.provider_state(reverse("oauth:github") + "?next=/settings/user/")
        self.assertFalse(state.startswith("iOSApp."))
        self.assertEqual(self.client.session["oauth_claim_username"], self.user.username)

        # An unlinked provider identity must be claimed by the signed-in user,
        # not logged in as (or registered as) a separate account.
        response = self.callback(state, account=_stub_provider_account("9999"))
        self.assertFalse(response["Location"].startswith("djangofiles://"))
        self.assertEqual(self.client.session["_auth_user_id"], str(self.user.pk))
        self.assertEqual(ApiToken.objects.filter(user=self.user).count(), 0)


class LoginPageProviderLinksTest(_NativeAuthCase):
    def login_page(self, query=""):
        response = self.client.get("/oauth/" + query, HTTP_USER_AGENT=BROWSER_UA)
        self.assertEqual(response.status_code, 200)
        return response

    def test_provider_links_carry_the_native_marker_when_the_page_was_opened_with_it(self):
        response = self.login_page("?state=iOSApp")
        for provider in ("discord", "github", "google"):
            self.assertContains(response, f'href="/oauth/{provider}/?next=/oauth/&amp;state=iOSApp"')

    def test_provider_links_stay_plain_otherwise(self):
        for query in ("", "?state=foo", "?next=/files/"):
            with self.subTest(query=query):
                response = self.login_page(query)
                self.assertNotContains(response, "state=iOSApp")
                for provider in ("discord", "github", "google"):
                    self.assertContains(response, f'href="/oauth/{provider}/?next=/oauth/"')

    def test_marker_does_not_outlive_the_page_that_set_it(self):
        self.login_page("?state=iOSApp")
        response = self.login_page()
        self.assertNotContains(response, "state=iOSApp")

    def test_native_links_start_a_native_flow_end_to_end(self):
        self.login_page("?state=iOSApp")
        self.assertEqual(self.client.session.get(MARKER), "iOSApp")
        state = self.provider_state("/oauth/github/?next=/oauth/&state=iOSApp")
        self.assertTrue(state.startswith("iOSApp."))
        response = self.callback(state)
        self.assertTrue(response["Location"].startswith("djangofiles://oauth/callback?token="))


class NativePasskeyFlowTest(_NativeAuthCase):
    """?state=iOSApp&autopasskey=1 must survive the AJAX ceremony until auth/complete."""

    def setUp(self):
        super().setUp()
        PasskeyCredential.objects.create(user=self.user, credential_id="native-cred", public_key="pk")

    def complete(self):
        verified = SimpleNamespace(new_sign_count=1)
        with patch("oauth.views.passkeys.finish_authentication", return_value=verified):
            return self.client.post(
                reverse("oauth:passkey-auth-complete"),
                data=json.dumps({"id": "native-cred"}),
                content_type="application/json",
            )

    def test_native_passkey_login_still_hands_off_with_a_token(self):
        self.client.get(NATIVE_LOGIN_PAGE + "&autopasskey=1")
        self.assertEqual(self.client.session.get(MARKER), "iOSApp")
        begin = self.client.post(reverse("oauth:passkey-auth-begin"))
        self.assertEqual(begin.status_code, 200)
        self.assertEqual(self.client.session.get(MARKER), "iOSApp")
        response = self.complete()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["redirect"].startswith("djangofiles://oauth/callback?token="))
        self.assertIsNone(self.client.session.get(MARKER))
        self.assertEqual(ApiToken.objects.filter(user=self.user).count(), 1)

    def test_web_passkey_login_is_not_a_native_handoff(self):
        self.client.get("/oauth/")
        self.client.post(reverse("oauth:passkey-auth-begin"))
        response = self.complete()
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["redirect"].startswith("djangofiles://"))
        self.assertEqual(ApiToken.objects.filter(user=self.user).count(), 0)
