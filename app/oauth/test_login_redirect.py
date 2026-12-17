import datetime

from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from djangofiles.test_utils import TEST_PASSWORD
from oauth.models import CustomUser, UserInvites
from oauth.providers.helpers import consume_oauth_state, issue_oauth_state
from settings.managers import CACHE_KEY as SITE_SETTINGS_CACHE_KEY
from settings.models import SiteSettings


class _Session:
    def __init__(self, data=None):
        self._data = dict(data or {})
        self.modified = False

    def get(self, key, default=None):
        return self._data.get(key, default)

    def pop(self, key, default=None):
        self.modified = True
        return self._data.pop(key, default)

    def __getitem__(self, key):
        return self._data[key]

    def __setitem__(self, key, value):
        self.modified = True
        self._data[key] = value

    def __contains__(self, key):
        return key in self._data


class _Request:
    def __init__(self, state="", session=None, host="testserver", secure=False):
        self.GET = {"state": state} if state else {}
        self.session = session if session is not None else _Session()
        self._host = host
        self._secure = secure

    def get_host(self):
        return self._host

    def is_secure(self):
        return self._secure


class OauthStateTest(TestCase):
    def test_browser_state_must_match(self):
        session = _Session()
        request = _Request(session=session)
        issued = issue_oauth_state(request)
        session._data["oauth_claim_username"] = "victim"
        ok, native = consume_oauth_state(_Request(state="attacker", session=session))
        self.assertFalse(ok)
        self.assertFalse(native)
        self.assertNotIn("oauth_claim_username", session)
        self.assertNotEqual(issued, "attacker")

    def test_matching_state_is_accepted_once(self):
        session = _Session()
        issued = issue_oauth_state(_Request(session=session))
        ok, native = consume_oauth_state(_Request(state=issued, session=session))
        self.assertTrue(ok)
        self.assertFalse(native)
        ok_again, _native = consume_oauth_state(_Request(state=issued, session=session))
        self.assertFalse(ok_again)

    def test_bare_ios_state_is_rejected(self):
        session = _Session({"oauth_claim_username": "victim", "oauth_state": "nonce", "native_auth_state": "iOSApp"})
        ok, native = consume_oauth_state(_Request(state="iOSApp", session=session))
        self.assertFalse(ok)
        self.assertFalse(native)
        self.assertNotIn("oauth_claim_username", session)
        self.assertNotIn("native_auth_state", session)

    def test_native_nonce_is_accepted_and_clears_the_marker(self):
        session = _Session({"native_auth_state": "iOSApp"})
        issued = issue_oauth_state(_Request(session=session))
        self.assertTrue(issued.startswith("iOSApp."))
        ok, native = consume_oauth_state(_Request(state=issued, session=session))
        self.assertTrue(ok)
        self.assertTrue(native)
        self.assertNotIn("native_auth_state", session)

    def test_non_ascii_state_is_a_mismatch_not_an_error(self):
        session = _Session()
        issue_oauth_state(_Request(session=session))
        ok, native = consume_oauth_state(_Request(state="café", session=session))
        self.assertFalse(ok)
        self.assertFalse(native)


class InviteExpiryTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.owner = CustomUser.objects.create_user(username="inviter", password=TEST_PASSWORD)

    def _invite(self, expire, age):
        invite = UserInvites.objects.create(owner=self.owner, expire=expire, max_uses=0)
        invite.created_at = timezone.now() - age
        invite.save(update_fields=["created_at"])
        return invite

    def test_day_long_expiry_does_expire(self):
        invite = self._invite(86400, datetime.timedelta(days=2))
        self.assertFalse(invite.is_valid())

    def test_short_expiry_does_not_reset_after_a_day(self):
        invite = self._invite(60, datetime.timedelta(days=1, seconds=90))
        self.assertFalse(invite.is_valid())

    def test_unexpired_invite_stays_valid(self):
        invite = self._invite(86400, datetime.timedelta(seconds=30))
        self.assertTrue(invite.is_valid())


class LoginRedirectTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.user = CustomUser.objects.create_user(username="redirector", password=TEST_PASSWORD)

    def setUp(self):
        cache.delete(SITE_SETTINGS_CACHE_KEY)
        site = SiteSettings.objects.settings()
        site.show_setup = False
        site.save()
        self.client.force_login(self.user)

    def test_external_next_is_not_followed(self):
        response = self.client.get(reverse("oauth:login") + "?next=https://evil.example/phish")
        self.assertEqual(response.status_code, 302)
        self.assertNotIn("evil.example", response["Location"])
        self.assertEqual(response["Location"], reverse("home:index"))

    def test_relative_next_is_followed(self):
        response = self.client.get(reverse("oauth:login") + "?next=/files/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/files/")

    def test_provider_redirect_includes_state(self):
        response = self.client.get(reverse("oauth:github"))
        self.assertEqual(response.status_code, 302)
        self.assertIn("state=", response["Location"])
        self.assertIn("oauth_state", self.client.session)

    def test_callback_rejects_mismatched_state_without_linking(self):
        session = self.client.session
        session["oauth_state"] = "expected-nonce"
        session["oauth_claim_username"] = self.user.username
        session["oauth_provider"] = "github"
        session.save()
        response = self.client.get(
            reverse("oauth:callback", kwargs={"oauth_provider": "github"}),
            {"code": "attacker-code", "state": "nope"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertNotIn("oauth_claim_username", self.client.session)
        self.assertNotIn("oauth_state", self.client.session)
