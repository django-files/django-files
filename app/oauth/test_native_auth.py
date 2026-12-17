from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.contrib.sessions.backends.cache import SessionStore
from django.core.cache import cache
from django.core.management import call_command
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from djangofiles.test_utils import TEST_PASSWORD
from oauth.models import ApiToken, CustomUser, Github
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
