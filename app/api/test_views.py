import json
import logging
import os
import tempfile
from datetime import timedelta

from django.core.exceptions import SuspiciousFileOperation
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils.timezone import now
from djangofiles.test_utils import TEST_PASSWORD, WRONG_PASSWORD
from home.consumers import HomeConsumer
from home.models import Albums, Files, ShortURLs, Stream
from home.util.auth import create_api_token, hash_token
from home.util.storage import file_rename
from home.util.urls import remote_url_error
from oauth.models import ApiToken, CustomUser, UserInvites
from settings.models import SiteSettings

log = logging.getLogger("app")


class UserApiTestCase(TestCase):
    """Test User API endpoints - Simple version to avoid timeouts"""

    @classmethod
    def setUpTestData(cls):
        """Set up test environment"""
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)

        cls.superuser = CustomUser.objects.create_superuser(
            username="superuser",
            email="super@test.com",
            password=TEST_PASSWORD,  # nosec  # NOSONAR
        )
        cls.superuser_token = create_api_token(cls.superuser, name="Test Token")

        cls.regular_user = CustomUser.objects.create_user(
            username="regularuser",
            email="regular@test.com",
            password=TEST_PASSWORD,  # nosec  # NOSONAR
        )
        cls.regular_token = create_api_token(cls.regular_user, name="Test Token")

    def test_current_user_get_with_auth(self):
        """Test GET /api/user/ with valid authorization"""
        response = self.client.get(reverse("api:current-user"), HTTP_AUTHORIZATION=f"Bearer {self.regular_token}")
        self.assertEqual(response.status_code, 200)

    def test_current_user_get_without_auth(self):
        """Test GET /api/user/ without authorization"""
        response = self.client.get(reverse("api:current-user"))
        self.assertEqual(response.status_code, 401)

    def test_current_user_get_with_hash_rejected(self):
        """Presenting the stored hash directly must be rejected (hash-of-hash mismatch)."""
        # Get the token hash from the ApiToken object
        token_obj = ApiToken.objects.filter(user=self.regular_user).first()
        if token_obj:
            response = self.client.get(
                reverse("api:current-user"), HTTP_AUTHORIZATION=f"Bearer {token_obj.token_hash}"
            )
            self.assertEqual(response.status_code, 401)

    def test_users_list_as_superuser(self):
        """Test GET /api/users/ as superuser"""
        response = self.client.get(reverse("api:users"), HTTP_AUTHORIZATION=f"Bearer {self.superuser_token}")
        self.assertEqual(response.status_code, 200)

    def test_users_list_as_regular_user_denied(self):
        """Test GET /api/users/ as regular user (should be denied)"""
        response = self.client.get(reverse("api:users"), HTTP_AUTHORIZATION=f"Bearer {self.regular_token}")
        self.assertEqual(response.status_code, 403)


class OrderingApiTestCase(TestCase):
    """Validate the ?ordering= query param on paginated list endpoints."""

    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.user = CustomUser.objects.create_user(
            username="orderuser",
            email="order@test.com",
            password=TEST_PASSWORD,  # nosec  # NOSONAR
        )
        cls.auth = create_api_token(cls.user, name="Test Token")

        # Albums: names "bravo", "alpha", "charlie"; backdate to give them
        # distinct created times since `date` is auto_now_add.
        cls.album_alpha = Albums.objects.create(user=cls.user, name="alpha")
        cls.album_bravo = Albums.objects.create(user=cls.user, name="bravo")
        cls.album_charlie = Albums.objects.create(user=cls.user, name="charlie")
        # Force a known creation ordering: charlie newest, bravo middle, alpha oldest.
        for offset, album in enumerate([cls.album_alpha, cls.album_bravo, cls.album_charlie]):
            Albums.objects.filter(pk=album.pk).update(date=now() - timedelta(days=10 - offset))

        # Shorts
        ShortURLs.objects.create(url="https://example.com/a", short="zzz", user=cls.user, views=5)
        ShortURLs.objects.create(url="https://example.com/b", short="aaa", user=cls.user, views=42)
        ShortURLs.objects.create(url="https://example.com/c", short="mmm", user=cls.user, views=1)

        # Streams
        Stream.objects.create(name="zeta", title="z", user=cls.user, unique_views=7)
        Stream.objects.create(name="alpha", title="a", user=cls.user, unique_views=99)
        Stream.objects.create(name="mike", title="m", user=cls.user, unique_views=3)

    def _get(self, url):
        return self.client.get(url, HTTP_AUTHORIZATION=f"Bearer {self.auth}")

    # ----- albums -----

    def test_albums_default_order_is_newest_first(self):
        r = self._get(reverse("api:albums-amount", kwargs={"page": 1, "count": 100}))
        self.assertEqual(r.status_code, 200)
        names = [a["name"] for a in r.json()["albums"]]
        self.assertEqual(names, ["charlie", "bravo", "alpha"])

    def test_albums_ordering_by_name_asc(self):
        r = self._get(reverse("api:albums-amount", kwargs={"page": 1, "count": 100}) + "?ordering=name")
        names = [a["name"] for a in r.json()["albums"]]
        self.assertEqual(names, ["alpha", "bravo", "charlie"])

    def test_albums_ordering_by_name_desc(self):
        r = self._get(reverse("api:albums-amount", kwargs={"page": 1, "count": 100}) + "?ordering=-name")
        names = [a["name"] for a in r.json()["albums"]]
        self.assertEqual(names, ["charlie", "bravo", "alpha"])

    def test_albums_unknown_ordering_falls_back_to_default(self):
        r = self._get(reverse("api:albums-amount", kwargs={"page": 1, "count": 100}) + "?ordering=password")
        names = [a["name"] for a in r.json()["albums"]]
        self.assertEqual(names, ["charlie", "bravo", "alpha"])

    # ----- shorts -----

    def test_shorts_ordering_by_name(self):
        r = self._get(reverse("api:shorts-amount", kwargs={"page": 1, "count": 100}) + "?ordering=name")
        slugs = [s["short"] for s in r.json()["shorts"]]
        self.assertEqual(slugs, ["aaa", "mmm", "zzz"])

    def test_shorts_ordering_by_views_desc(self):
        r = self._get(reverse("api:shorts-amount", kwargs={"page": 1, "count": 100}) + "?ordering=-views")
        slugs = [s["short"] for s in r.json()["shorts"]]
        self.assertEqual(slugs, ["aaa", "zzz", "mmm"])

    # ----- streams -----

    def test_streams_ordering_by_name(self):
        r = self._get(reverse("api:streams-amount", kwargs={"page": 1, "count": 100}) + "?ordering=name")
        names = [s["name"] for s in r.json()["streams"]]
        self.assertEqual(names, ["alpha", "mike", "zeta"])

    def test_streams_ordering_by_views_desc(self):
        r = self._get(reverse("api:streams-amount", kwargs={"page": 1, "count": 100}) + "?ordering=-views")
        names = [s["name"] for s in r.json()["streams"]]
        self.assertEqual(names, ["alpha", "zeta", "mike"])


class StreamLifecycleTestCase(TestCase):
    """View stream list, create a stream, open the stream page."""

    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.user = CustomUser.objects.create_user(
            username="streamuser",
            email="stream@test.com",
            password=TEST_PASSWORD,  # nosec  # NOSONAR
        )
        cls.auth = create_api_token(cls.user, name="Test Token")

    def _get(self, url):
        return self.client.get(url, HTTP_AUTHORIZATION=f"Bearer {self.auth}")

    def test_stream_list_empty(self):
        r = self._get(reverse("api:streams"))
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertIn("streams", data)
        self.assertEqual(data["streams"], [])

    def test_create_stream(self):
        self.client.login(username="streamuser", password=TEST_PASSWORD)  # nosec  # NOSONAR
        r = self.client.post(
            reverse("api:stream-create"),
            data={"name": "teststream", "title": "Test Stream"},
        )
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertEqual(data["name"], "teststream")
        self.assertIn("stream_token", data)

    def test_create_stream_idempotent(self):
        self.client.login(username="streamuser", password=TEST_PASSWORD)  # nosec  # NOSONAR
        self.client.post(reverse("api:stream-create"), data={"name": "mystream", "title": "My Stream"})
        r = self.client.post(reverse("api:stream-create"), data={"name": "mystream", "title": "My Stream"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["name"], "mystream")

    def test_create_stream_missing_name(self):
        self.client.login(username="streamuser", password=TEST_PASSWORD)  # nosec  # NOSONAR
        r = self.client.post(reverse("api:stream-create"), data={"title": "No Name"})
        self.assertEqual(r.status_code, 400)

    def test_stream_list_after_create(self):
        Stream.objects.create(name="listed", title="Listed", user=self.user, public=True)
        r = self._get(reverse("api:streams"))
        self.assertEqual(r.status_code, 200)
        names = [s["name"] for s in r.json()["streams"]]
        self.assertIn("listed", names)

    def test_open_public_stream_page(self):
        Stream.objects.create(name="publicstream", title="Public", user=self.user, public=True)
        r = self.client.get(reverse("home:live", kwargs={"key": "publicstream"}))
        self.assertEqual(r.status_code, 200)

    def test_open_private_stream_page_unauthenticated(self):
        Stream.objects.create(name="privatestream", title="Private", user=self.user, public=False)
        r = self.client.get(reverse("home:live", kwargs={"key": "privatestream"}))
        self.assertEqual(r.status_code, 404)

    def test_open_private_stream_page_authenticated(self):
        Stream.objects.create(name="mystream", title="Mine", user=self.user, public=False)
        self.client.login(username="streamuser", password=TEST_PASSWORD)  # nosec  # NOSONAR
        r = self.client.get(reverse("home:live", kwargs={"key": "mystream"}))
        self.assertEqual(r.status_code, 200)


class HlsAuthRequestTestCase(TestCase):
    """
    Covers the nginx auth_request gate (GET /api/stream/hls-auth/) which decides
    every /hls/ request. Each test exercises one of the three accepted auth
    bundles or one of the rejection paths.
    """

    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.user = CustomUser.objects.create_user(
            username="hlsuser",
            email="hls@test.com",
            password=TEST_PASSWORD,  # nosec  # NOSONAR
        )
        cls.public_stream = Stream.objects.create(name="pub", title="Pub", user=cls.user, public=True)
        cls.private_stream = Stream.objects.create(name="priv", title="Priv", user=cls.user, public=False)
        cls.password_stream = Stream.objects.create(
            name="locked", title="Locked", user=cls.user, public=True, password="hunter2"  # nosec  # NOSONAR
        )

    def _auth(self, **params):
        return self.client.get(reverse("api:stream-hls-auth"), params)

    def test_public_stream_allowed_anonymously(self):
        r = self._auth(name="pub")
        self.assertEqual(r.status_code, 204)

    def test_missing_name_rejected(self):
        r = self._auth()
        self.assertEqual(r.status_code, 403)

    def test_unknown_stream_rejected(self):
        r = self._auth(name="does-not-exist")
        self.assertEqual(r.status_code, 403)

    def test_private_stream_rejects_anonymous(self):
        r = self._auth(name="priv")
        self.assertEqual(r.status_code, 403)

    def test_password_protected_public_stream_rejects_bare_request(self):
        # Public + password must NOT be allowed by the "public" shortcut.
        r = self._auth(name="locked")
        self.assertEqual(r.status_code, 403)

    def test_valid_token_allows_private_stream(self):
        self.private_stream.playback_token = "tok-abc"  # nosec B105
        self.private_stream.save(update_fields=["playback_token"])
        r = self._auth(name="priv", token="tok-abc")  # nosec B106
        self.assertEqual(r.status_code, 204)

    def test_wrong_token_rejected(self):
        self.private_stream.playback_token = "tok-abc"  # nosec B105
        self.private_stream.save(update_fields=["playback_token"])
        r = self._auth(name="priv", token="tok-xyz")  # nosec B106
        self.assertEqual(r.status_code, 403)

    def test_empty_token_does_not_match_disabled_stream(self):
        # private_stream.playback_token defaults to "" — empty must not match empty.
        r = self._auth(name="priv", token="")  # nosec B106
        self.assertEqual(r.status_code, 403)

    def test_valid_cookie_allows_private_stream(self):
        from home.util.nginx import sign_hls_cookie

        sig, exp = sign_hls_cookie("priv")
        r = self._auth(name="priv", sig=sig, exp=str(exp))
        self.assertEqual(r.status_code, 204)

    def test_cookie_for_other_stream_rejected(self):
        from home.util.nginx import sign_hls_cookie

        sig, exp = sign_hls_cookie("pub")
        r = self._auth(name="priv", sig=sig, exp=str(exp))
        self.assertEqual(r.status_code, 403)

    def test_valid_cookie_bypasses_password_gate(self):
        # Cookie issuance at live_view implies the password gate was passed.
        from home.util.nginx import sign_hls_cookie

        sig, exp = sign_hls_cookie("locked")
        r = self._auth(name="locked", sig=sig, exp=str(exp))
        self.assertEqual(r.status_code, 204)


# ---------------------------------------------------------------------------
# Auth endpoint tests
# ---------------------------------------------------------------------------


class BearerTokenAuthTestCase(TestCase):
    """Tests for the hashed-at-rest Bearer token authentication scheme."""

    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.user = CustomUser.objects.create_user(
            username="authuser",
            email="auth@test.com",
            password=TEST_PASSWORD,
        )
        cls.token = create_api_token(cls.user, name="Test Token")

    # --- basic Bearer auth ---

    def test_valid_bearer_token_authenticates(self):
        r = self.client.get(reverse("api:current-user"), HTTP_AUTHORIZATION=f"Bearer {self.token}")
        self.assertEqual(r.status_code, 200)

    def test_missing_auth_header_returns_401(self):
        r = self.client.get(reverse("api:current-user"))
        self.assertEqual(r.status_code, 401)

    def test_wrong_token_returns_401(self):
        r = self.client.get(reverse("api:current-user"), HTTP_AUTHORIZATION="Bearer wrongtoken")
        self.assertEqual(r.status_code, 401)

    def test_stored_hash_presented_as_bearer_is_rejected(self):
        """The DB stores HMAC(token); presenting the hash itself must fail."""
        token_obj = ApiToken.objects.filter(user=self.user).first()
        if token_obj:
            r = self.client.get(
                reverse("api:current-user"),
                HTTP_AUTHORIZATION=f"Bearer {token_obj.token_hash}",
            )
            self.assertEqual(r.status_code, 401)

    def test_token_auth_without_bearer_prefix_accepted(self):
        # Older iOS clients send the raw token as the Authorization value
        # without the Bearer prefix; server accepts this for backward compat.
        r = self.client.get(reverse("api:current-user"), HTTP_AUTHORIZATION=self.token)
        self.assertEqual(r.status_code, 200)

    # --- hash storage sanity ---

    def test_token_hash_is_not_plaintext(self):
        """The stored token_hash value must differ from the plaintext token."""
        token_obj = ApiToken.objects.filter(user=self.user).first()
        if token_obj:
            self.assertNotEqual(token_obj.token_hash, self.token)

    def test_token_hash_is_64_chars(self):
        """HMAC-SHA256 hex digest is always 64 characters."""
        token_obj = ApiToken.objects.filter(user=self.user).first()
        if token_obj:
            self.assertEqual(len(token_obj.token_hash), 64)

    def test_hash_is_hmac_of_plaintext(self):
        expected = hash_token(self.token)
        token_obj = ApiToken.objects.filter(user=self.user).first()
        if token_obj:
            self.assertEqual(token_obj.token_hash, expected)


class TokenRotationTestCase(TestCase):
    """Tests for POST /api/token/ token creation endpoint."""

    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.user = CustomUser.objects.create_user(
            username="rotateuser",
            email="rotate@test.com",
            password=TEST_PASSWORD,  # nosec  # NOSONAR
        )
        cls.token = create_api_token(cls.user, name="Test Token")

    def test_create_via_session_returns_new_plaintext(self):
        self.client.login(username="rotateuser", password=TEST_PASSWORD)  # nosec  # NOSONAR
        r = self.client.post(reverse("api:token"), HTTP_X_CSRFTOKEN=self.client.cookies.get("csrftoken", ""))
        self.assertEqual(r.status_code, 200)
        new_token = r.json()["token"]
        self.assertNotEqual(new_token, self.token)
        self.assertEqual(len(new_token), 32)

    def test_create_new_token_does_not_invalidate_old(self):
        self.client.login(username="rotateuser", password=TEST_PASSWORD)  # nosec  # NOSONAR
        initial_count = ApiToken.objects.filter(user=self.user).count()
        self.client.post(reverse("api:token"))
        # Fresh client: no session, only Bearer auth is tested.
        from django.test import Client

        c = Client()
        r = c.get(reverse("api:current-user"), HTTP_AUTHORIZATION=f"Bearer {self.token}")
        self.assertEqual(r.status_code, 200)
        # Verify that a new token was created
        new_count = ApiToken.objects.filter(user=self.user).count()
        self.assertEqual(new_count, initial_count + 1)

    def test_create_new_token_authenticates(self):
        self.client.login(username="rotateuser", password=TEST_PASSWORD)  # nosec  # NOSONAR
        r = self.client.post(reverse("api:token"))
        new_token = r.json()["token"]
        # Use a fresh client to ensure no session carries the auth.
        from django.test import Client

        c = Client()
        r2 = c.get(reverse("api:current-user"), HTTP_AUTHORIZATION=f"Bearer {new_token}")
        self.assertEqual(r2.status_code, 200)

    def test_create_unauthenticated_redirects_or_rejects(self):
        r = self.client.post(reverse("api:token"))
        self.assertIn(r.status_code, [302, 401, 403])

    def test_create_adds_new_api_token(self):
        initial_count = ApiToken.objects.filter(user=self.user).count()
        self.client.login(username="rotateuser", password=TEST_PASSWORD)  # nosec  # NOSONAR
        self.client.post(reverse("api:token"))
        self.user.refresh_from_db()
        new_count = ApiToken.objects.filter(user=self.user).count()
        self.assertEqual(new_count, initial_count + 1)


class LocalAuthForNativeClientTestCase(TestCase):
    """Tests for POST /api/auth/token/ — the native-client login endpoint."""

    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.user = CustomUser.objects.create_user(
            username="nativeuser",
            email="native@test.com",
            password=TEST_PASSWORD,  # nosec  # NOSONAR
        )

    def setUp(self):
        from django.core.cache import cache as _cache

        # Clear rate-limit counters so each test starts with a clean slate.
        _cache.clear()

    def test_login_with_valid_credentials_returns_token(self):
        r = self.client.post(
            reverse("api:auth-token"),
            data=json.dumps({"username": "nativeuser", "password": TEST_PASSWORD}),  # nosec  # NOSONAR
            content_type="application/json",
        )
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertIn("token", data)
        token = data["token"]
        self.assertEqual(len(token), 32)

    def test_returned_token_authenticates_api(self):
        r = self.client.post(
            reverse("api:auth-token"),
            data=json.dumps({"username": "nativeuser", "password": TEST_PASSWORD}),  # nosec  # NOSONAR
            content_type="application/json",
        )
        token = r.json()["token"]
        from django.test import Client

        c = Client()
        r2 = c.get(reverse("api:current-user"), HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(r2.status_code, 200)

    def test_wrong_password_returns_401(self):
        r = self.client.post(
            reverse("api:auth-token"),
            data=json.dumps({"username": "nativeuser", "password": WRONG_PASSWORD}),  # nosec  # NOSONAR
            content_type="application/json",
        )
        self.assertEqual(r.status_code, 401)

    def test_login_token_is_not_the_stored_hash(self):
        """The returned plaintext must differ from what is stored in the DB."""
        r = self.client.post(
            reverse("api:auth-token"),
            data=json.dumps({"username": "nativeuser", "password": TEST_PASSWORD}),  # nosec  # NOSONAR
            content_type="application/json",
        )
        token = r.json()["token"]
        token_obj = ApiToken.objects.filter(user=self.user).first()
        if token_obj:
            self.assertNotEqual(token, token_obj.token_hash)

    def test_session_based_call_returns_token_without_rotating(self):
        """When called with an active session and api_token set, token is stable."""
        login_r = self.client.post(
            reverse("api:auth-token"),
            data=json.dumps({"username": "nativeuser", "password": TEST_PASSWORD}),  # nosec  # NOSONAR
            content_type="application/json",
        )
        first_token = login_r.json()["token"]

        # Second call with same session (Android reAuthenticate pattern).
        r2 = self.client.post(
            reverse("api:auth-token"),
            data=json.dumps({"username": "nativeuser", "password": TEST_PASSWORD}),  # nosec  # NOSONAR
            content_type="application/json",
        )
        # Session already authenticated; returns from session, no rotation.
        second_token = r2.json()["token"]
        self.assertEqual(first_token, second_token)


class AuthSessionTestCase(TestCase):
    """Tests for POST /api/auth/session/ — Bearer token → session cookie exchange."""

    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.user = CustomUser.objects.create_user(
            username="sessionuser",
            email="session@test.com",
            password=TEST_PASSWORD,  # nosec  # NOSONAR
        )
        cls.token = create_api_token(cls.user, name="Test Token")

    def test_bearer_token_exchanges_for_session_cookie(self):
        r = self.client.post(
            reverse("api:auth-session"),
            HTTP_AUTHORIZATION=f"Bearer {self.token}",
        )
        self.assertEqual(r.status_code, 204)
        self.assertIn("sessionid", self.client.cookies)

    def test_session_after_exchange_allows_web_access(self):
        self.client.post(
            reverse("api:auth-session"),
            HTTP_AUTHORIZATION=f"Bearer {self.token}",
        )
        r = self.client.get(reverse("home:index"))
        self.assertEqual(r.status_code, 200)

    def test_invalid_token_rejected(self):
        r = self.client.post(
            reverse("api:auth-session"),
            HTTP_AUTHORIZATION="Bearer badtoken",
        )
        self.assertEqual(r.status_code, 401)

    def test_no_auth_header_rejected(self):
        r = self.client.post(reverse("api:auth-session"))
        self.assertEqual(r.status_code, 401)


class LogoutTokenRotationTestCase(TestCase):
    """Logout must NOT touch ApiToken rows — only the session is flushed."""

    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.user = CustomUser.objects.create_user(
            username="logoutuser",
            email="logout@test.com",
            password=TEST_PASSWORD,  # nosec  # NOSONAR
        )
        cls.token = create_api_token(cls.user, name="Test Token")

    def test_token_remains_active_after_logout(self):
        """Logout must leave ApiToken rows untouched."""
        self.client.login(username="logoutuser", password=TEST_PASSWORD)  # nosec  # NOSONAR
        self.client.post(reverse("oauth:logout"))

        token_obj = ApiToken.objects.filter(user=self.user).first()
        self.assertIsNotNone(token_obj)
        self.assertTrue(token_obj.is_active)

    def test_bearer_token_still_works_after_logout(self):
        """A Bearer token must remain valid after its owner logs out of the web session."""
        self.client.login(username="logoutuser", password=TEST_PASSWORD)  # nosec  # NOSONAR
        self.client.post(reverse("oauth:logout"))

        from django.test import Client

        c = Client()
        r = c.get(reverse("api:current-user"), HTTP_AUTHORIZATION=f"Bearer {self.token}")
        self.assertEqual(r.status_code, 200)


class SessionManagementTestCase(TestCase):
    """DELETE /api/session/:id"""

    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.user_a = CustomUser.objects.create_user(
            username="sessionusera",
            email="sessiona@test.com",
            password=TEST_PASSWORD,  # nosec  # NOSONAR
        )
        cls.user_b = CustomUser.objects.create_user(
            username="sessionuserb",
            email="sessionb@test.com",
            password=TEST_PASSWORD,  # nosec  # NOSONAR
        )
        cls.superuser = CustomUser.objects.create_superuser(
            username="sessionadmin",
            email="sessionadmin@test.com",
            password=TEST_PASSWORD,  # nosec  # NOSONAR
        )

    def setUp(self):
        # sessions live in Redis, not the DB, so TestCase's rollback won't clear them
        from django.core.cache import cache

        cache.clear()

    @staticmethod
    def _login(username):
        from django.test import Client

        client = Client()
        client.login(username=username, password=TEST_PASSWORD)  # nosec  # NOSONAR
        return client

    def test_user_can_delete_own_other_session(self):
        primary = self._login("sessionusera")
        other = self._login("sessionusera")
        response = primary.delete(reverse("api:session", kwargs={"sessionid": other.session.session_key}))
        self.assertEqual(response.status_code, 201)
        self.assertEqual(other.get(reverse("api:current-user")).status_code, 401)

    def test_user_cannot_delete_own_current_session_by_id(self):
        primary = self._login("sessionusera")
        response = primary.delete(reverse("api:session", kwargs={"sessionid": primary.session.session_key}))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(primary.get(reverse("api:current-user")).status_code, 200)

    def test_user_cannot_delete_others_session(self):
        client_a = self._login("sessionusera")
        client_b = self._login("sessionuserb")
        response = client_a.delete(reverse("api:session", kwargs={"sessionid": client_b.session.session_key}))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(client_b.get(reverse("api:current-user")).status_code, 200)

    def test_user_all_only_deletes_own_other_sessions(self):
        primary = self._login("sessionusera")
        secondary = self._login("sessionusera")
        other_user = self._login("sessionuserb")
        response = primary.delete(reverse("api:session", kwargs={"sessionid": "all"}))
        self.assertEqual(response.status_code, 201)
        self.assertEqual(secondary.get(reverse("api:current-user")).status_code, 401)
        self.assertEqual(other_user.get(reverse("api:current-user")).status_code, 200)

    def test_superuser_can_delete_any_users_session(self):
        admin = self._login("sessionadmin")
        client_a = self._login("sessionusera")
        response = admin.delete(reverse("api:session", kwargs={"sessionid": client_a.session.session_key}))
        self.assertEqual(response.status_code, 201)
        self.assertEqual(client_a.get(reverse("api:current-user")).status_code, 401)

    def test_superuser_all_deletes_every_other_session_site_wide(self):
        admin = self._login("sessionadmin")
        client_a = self._login("sessionusera")
        client_b = self._login("sessionuserb")
        response = admin.delete(reverse("api:session", kwargs={"sessionid": "all"}))
        self.assertEqual(response.status_code, 201)
        self.assertEqual(client_a.get(reverse("api:current-user")).status_code, 401)
        self.assertEqual(client_b.get(reverse("api:current-user")).status_code, 401)

    def test_delete_nonexistent_session_returns_404(self):
        client_a = self._login("sessionusera")
        response = client_a.delete(reverse("api:session", kwargs={"sessionid": "doesnotexist1234567890"}))
        self.assertEqual(response.status_code, 404)

    def test_glob_wildcard_sessionid_cannot_match_others_session(self):
        """A crafted sessionid can't use Redis glob syntax to reach another user's key."""
        client_a = self._login("sessionusera")
        client_b = self._login("sessionuserb")
        crafted = f"*{client_b.session.session_key}"
        response = client_a.delete(reverse("api:session", kwargs={"sessionid": crafted}))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(client_b.get(reverse("api:current-user")).status_code, 200)

    def test_malformed_glob_sessionid_returns_404_not_500(self):
        client_a = self._login("sessionusera")
        response = client_a.delete(reverse("api:session", kwargs={"sessionid": "["}))
        self.assertEqual(response.status_code, 404)

    def test_unauthenticated_request_rejected(self):
        from django.test import Client

        response = Client().delete(reverse("api:session", kwargs={"sessionid": "all"}))
        self.assertEqual(response.status_code, 302)


class ApiTokenListCreateTestCase(TestCase):
    """GET /api/token/ and POST /api/token/"""

    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.user = CustomUser.objects.create_user(username="tokenuser", password=TEST_PASSWORD)  # nosec  # NOSONAR

    def setUp(self):
        self.client.login(username="tokenuser", password=TEST_PASSWORD)  # nosec  # NOSONAR

    def test_list_tokens_empty(self):
        response = self.client.get("/api/token/")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["tokens"], [])
        self.assertEqual(data["count"], 0)

    def test_list_tokens_returns_user_tokens(self):
        ApiToken.objects.create(user=self.user, token_hash=hash_token("tok1"), name="Token 1")
        ApiToken.objects.create(user=self.user, token_hash=hash_token("tok2"), name="Token 2")
        response = self.client.get("/api/token/")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["count"], 2)

    def test_list_tokens_excludes_other_users(self):
        other = CustomUser.objects.create_user(username="other", password=TEST_PASSWORD)  # nosec  # NOSONAR
        ApiToken.objects.create(user=other, token_hash=hash_token("othertoken"), name="Other")
        response = self.client.get("/api/token/")
        data = response.json()
        self.assertEqual(data["count"], 0)

    def test_create_token(self):
        response = self.client.post(
            "/api/token/",
            data='{"name": "My Device"}',
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("token", data)
        self.assertTrue(ApiToken.objects.filter(user=self.user).exists())

    def test_create_token_does_not_invalidate_existing(self):
        ApiToken.objects.create(user=self.user, token_hash=hash_token("existing"), name="Existing")
        self.client.post(
            "/api/token/",
            data='{"name": "New Token"}',
            content_type="application/json",
        )
        self.assertEqual(ApiToken.objects.filter(user=self.user).count(), 2)

    def test_create_requires_login(self):
        self.client.logout()
        response = self.client.post("/api/token/", data="{}", content_type="application/json")
        self.assertIn(response.status_code, [302, 401, 403])


class ApiTokenDeleteTestCase(TestCase):
    """DELETE /api/token/<uuid>/"""

    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.user = CustomUser.objects.create_user(username="deluser", password=TEST_PASSWORD)  # nosec  # NOSONAR
        cls.token = ApiToken.objects.create(user=cls.user, token_hash=hash_token("mytoken"), name="My Token")

    def setUp(self):
        self.client.login(username="deluser", password=TEST_PASSWORD)  # nosec  # NOSONAR

    def test_delete_token(self):
        response = self.client.delete(f"/api/token/{self.token.pk}/")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(ApiToken.objects.filter(pk=self.token.pk).exists())

    def test_disable_token(self):
        response = self.client.patch(f"/api/token/{self.token.pk}/")
        self.assertEqual(response.status_code, 200)
        self.token.refresh_from_db()
        self.assertFalse(self.token.is_active)

    def test_cannot_disable_other_users_token(self):
        other = CustomUser.objects.create_user(username="other2", password=TEST_PASSWORD)  # nosec  # NOSONAR
        other_token = ApiToken.objects.create(user=other, token_hash=hash_token("othertoken2"), name="Other")
        response = self.client.delete(f"/api/token/{other_token.pk}/")
        self.assertEqual(response.status_code, 404)
        other_token.refresh_from_db()
        self.assertTrue(other_token.is_active)


class ApiTokenAuthTestCase(TestCase):
    """auth_from_token middleware with ApiToken model"""

    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.user = CustomUser.objects.create_user(username="authuser", password=TEST_PASSWORD)  # nosec  # NOSONAR
        cls.plaintext = "testbearertoken12345678"
        cls.token = ApiToken.objects.create(
            user=cls.user,
            token_hash=hash_token(cls.plaintext),
            name="Test",
        )

    def test_bearer_token_authenticates(self):
        response = self.client.get(
            reverse("api:current-user"),
            HTTP_AUTHORIZATION=f"Bearer {self.plaintext}",
        )
        self.assertEqual(response.status_code, 200)

    def test_inactive_token_rejected(self):
        self.token.is_active = False
        self.token.save()
        response = self.client.get(
            reverse("api:current-user"),
            HTTP_AUTHORIZATION=f"Bearer {self.plaintext}",
        )
        self.assertEqual(response.status_code, 401)
        self.assertFalse(self.token.is_valid())

    def test_expired_token_rejected(self):
        self.token.expires_at = now() - timedelta(hours=1)
        self.token.save()
        response = self.client.get(
            reverse("api:current-user"),
            HTTP_AUTHORIZATION=f"Bearer {self.plaintext}",
        )
        self.assertEqual(response.status_code, 401)
        self.assertFalse(self.token.is_valid())

    def test_valid_token_passes(self):
        self.assertTrue(self.token.is_valid())
        response = self.client.get(
            reverse("api:current-user"),
            HTTP_AUTHORIZATION=f"Bearer {self.plaintext}",
        )
        self.assertEqual(response.status_code, 200)


AUTO_PASSWORD_OPTION = "auto-password"  # nosec  # NOSONAR - option name, not a credential


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class UploadOptionsTestCase(TestCase):
    """Upload options via POST fields (upload page form) and headers."""

    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.user = CustomUser.objects.create_user(
            username="uploader",
            email="uploader@test.com",
            password=TEST_PASSWORD,  # nosec  # NOSONAR
        )

    def setUp(self):
        self.client.force_login(self.user)

    def tearDown(self):
        from django.core.cache import cache as _cache

        # get_url() caches signed URLs by pk in Redis, which survives the
        # test transaction and poisons later tests that reuse the same pks.
        _cache.clear()

    def upload(self, headers=None, **post):
        data = {"file": SimpleUploadedFile("upload.txt", b"hello world", content_type="text/plain")}
        data.update(post)
        response = self.client.post(reverse("api:upload"), data, headers=headers or {})
        self.assertEqual(response.status_code, 200)
        return Files.objects.filter(user=self.user).latest("id")

    def test_post_options_applied(self):
        file = self.upload(private="true", embed="false", info="from the form", **{"Expires-At": "1h"})
        self.assertTrue(file.private)
        self.assertFalse(file.meta_preview)
        self.assertEqual(file.info, "from the form")
        self.assertEqual(file.expr, "1h")

    def test_header_options_applied(self):
        file = self.upload(headers={"private": "true", "embed": "false"})
        self.assertTrue(file.private)
        self.assertFalse(file.meta_preview)

    def test_hyphenated_post_options_do_not_crash(self):
        # POST strip-gps/strip-exif previously reached Files(**kwargs) unmapped
        file = self.upload(**{"strip-gps": "false", "strip-exif": "false"})
        self.assertEqual(file.mime, "text/plain")

    def test_text_only_upload(self):
        # text paste with no file key previously 500'd: the quota check
        # dereferenced f.size before the text-to-BytesIO fallback ran
        response = self.client.post(reverse("api:upload"), {"text": "hello paste"})
        self.assertEqual(response.status_code, 200)
        file = Files.objects.filter(user=self.user).latest("id")
        self.assertEqual(file.size, len(b"hello paste"))
        self.assertEqual(file.mime, "text/plain")

    def test_format_uuid_post(self):
        file = self.upload(format="uuid")
        self.assertRegex(file.name, r"^[0-9a-f]{32}\.txt$")

    def test_defaults_apply_when_options_absent(self):
        self.user.default_file_private = True
        self.user.show_exif_preview = False
        self.user.save()
        file = self.upload()
        self.assertTrue(file.private)
        self.assertFalse(file.meta_preview)

    def test_auto_password_true_generates(self):
        file = self.upload(**{AUTO_PASSWORD_OPTION: "true"})
        self.assertTrue(file.password)

    def test_auto_password_false_value_honored(self):
        # a false value must not generate a password (walrus precedence fix)
        file = self.upload(**{AUTO_PASSWORD_OPTION: "false"})
        self.assertEqual(file.password, "")

    def test_auto_password_false_overrides_account_default(self):
        self.user.default_file_password = True
        self.user.save()
        file = self.upload(**{AUTO_PASSWORD_OPTION: "false"})
        self.assertEqual(file.password, "")

    def test_account_default_password_still_generates(self):
        self.user.default_file_password = True
        self.user.save()
        file = self.upload()
        self.assertTrue(file.password)

    def test_explicit_password_survives_account_default(self):
        self.user.default_file_password = True
        self.user.save()
        file = self.upload(password=TEST_PASSWORD)
        self.assertEqual(file.password, TEST_PASSWORD)


class RemoteUploadSecurityTestCase(TestCase):
    """SSRF and scheme guards on /api/remote/"""

    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.user = CustomUser.objects.create_user(
            username="remoteuser",
            email="remote@test.com",
            password=TEST_PASSWORD,  # nosec  # NOSONAR
        )

    def setUp(self):
        self.client.force_login(self.user)

    def remote(self, url):
        return self.client.post(reverse("api:remote"), data=json.dumps({"url": url}), content_type="application/json")

    def test_non_public_addresses_rejected(self):
        # loopback, cloud metadata, private ranges — all resolve without DNS
        # so these are deterministic offline
        for url in (
            "http://127.0.0.1/secret.txt",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/file.bin",
            "http://192.168.1.1/file.bin",
        ):
            response = self.remote(url)
            self.assertEqual(response.status_code, 400, url)

    def test_non_http_schemes_rejected(self):
        self.assertIsNotNone(remote_url_error("ftp://example.com/file.bin"))
        self.assertIsNotNone(remote_url_error("file:///etc/passwd"))
        self.assertIsNotNone(remote_url_error("gopher://example.com/1"))

    def test_public_address_allowed(self):
        # 1.1.1.1 is globally routable; the validator must not block it
        self.assertIsNone(remote_url_error("http://1.1.1.1/file.bin"))


class FileEditSecurityTestCase(TestCase):
    """Mass-assignment guards on /api/file/{id} and /api/files/edit/ (GHSA-vcc9-h4c5-cg2h).

    User-supplied JSON must be allowlisted before reaching the ORM update so
    sensitive Files fields (user, avatar, view, size, mime, ...) cannot be
    overwritten by an owner-account request.
    """

    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.user = CustomUser.objects.create_user(
            username="edituser",
            email="edit@test.com",
            password=TEST_PASSWORD,  # nosec  # NOSONAR
        )
        cls.victim = CustomUser.objects.create_user(
            username="editvictim",
            email="editvictim@test.com",
            password=TEST_PASSWORD,  # nosec  # NOSONAR
        )

    def setUp(self):
        self.client.force_login(self.user)
        self.file = Files.objects.create(user=self.user, name="safe.txt", file="safe.txt", mime="text/plain")

    def _post_json(self, url, data):
        return self.client.post(url, data=json.dumps(data), content_type="application/json")

    def test_file_view_rejects_mass_assignment(self):
        response = self._post_json(
            reverse("api:file", kwargs={"idname": self.file.id}),
            {"user_id": self.victim.id, "avatar": True, "view": 9999, "size": 999, "mime": "image/png"},
        )
        self.assertEqual(response.status_code, 200)
        self.file.refresh_from_db()
        self.assertEqual(self.file.user_id, self.user.id)
        self.assertFalse(self.file.avatar)
        self.assertEqual(self.file.view, 0)
        self.assertEqual(self.file.size, 0)
        self.assertEqual(self.file.mime, "text/plain")

    def test_file_view_allows_documented_fields(self):
        response = self._post_json(
            reverse("api:file", kwargs={"idname": self.file.id}),
            {
                "info": "hello",
                "expr": "1d",
                "maxv": 5,
                "password": "secret",
                "private": True,
                "meta_preview": False,
            },  # nosec  # NOSONAR
        )
        self.assertEqual(response.status_code, 200)
        self.file.refresh_from_db()
        self.assertEqual(self.file.info, "hello")
        self.assertEqual(self.file.expr, "1d")
        self.assertEqual(self.file.maxv, 5)
        self.assertEqual(self.file.password, "secret")
        self.assertTrue(self.file.private)
        self.assertFalse(self.file.meta_preview)

    def test_bulk_edit_rejects_mass_assignment(self):
        response = self._post_json(
            reverse("api:files-edit"),
            {"ids": [self.file.id], "user_id": self.victim.id, "avatar": True, "view": 1234},
        )
        self.assertEqual(response.status_code, 200)
        self.file.refresh_from_db()
        self.assertEqual(self.file.user_id, self.user.id)
        self.assertFalse(self.file.avatar)
        self.assertEqual(self.file.view, 0)

    def test_bulk_edit_allows_documented_fields(self):
        response = self._post_json(
            reverse("api:files-edit"),
            {
                "ids": [self.file.id],
                "private": True,
                "password": "secret",
                "expr": "2d",
                "maxv": 3,
            },  # nosec  # NOSONAR
        )
        self.assertEqual(response.status_code, 200)
        self.file.refresh_from_db()
        self.assertTrue(self.file.private)
        self.assertEqual(self.file.password, "secret")
        self.assertEqual(self.file.expr, "2d")
        self.assertEqual(self.file.maxv, 3)


class FileRenameTraversalTestCase(TestCase):
    """Renames must stay a bare file name inside MEDIA_ROOT (GHSA-6pj5-gq44-hgf7)."""

    BAD_NAMES = ("../escaped.txt", "db/database.sqlite3", "thumbs/other.png", "..", "sub\\name.txt", "/etc/cron.d/x")

    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.user = CustomUser.objects.create_user(
            username="renameuser",
            email="rename@test.com",
            password=TEST_PASSWORD,  # nosec  # NOSONAR
        )

    def setUp(self):
        media = tempfile.TemporaryDirectory()
        self.addCleanup(media.cleanup)
        self.media_root = media.name
        override = override_settings(MEDIA_ROOT=self.media_root)
        override.enable()
        self.addCleanup(override.disable)
        with open(os.path.join(self.media_root, "safe.txt"), "wb") as fh:
            fh.write(b"payload")
        self.file = Files.objects.create(user=self.user, name="safe.txt", file="safe.txt", mime="text/plain")
        self.client.force_login(self.user)

    def _assert_untouched(self):
        self.file.refresh_from_db()
        self.assertEqual(self.file.name, "safe.txt")
        self.assertEqual(sorted(os.listdir(self.media_root)), ["safe.txt"])
        self.assertFalse(os.path.exists(os.path.join(os.path.dirname(self.media_root), "escaped.txt")))

    def test_api_rejects_path_names(self):
        for name in self.BAD_NAMES:
            with self.subTest(name=name):
                response = self.client.post(
                    reverse("api:file", kwargs={"idname": self.file.id}),
                    data=json.dumps({"name": name, "info": "changed"}),
                    content_type="application/json",
                )
                self.assertEqual(response.status_code, 400)
                self._assert_untouched()
                self.assertEqual(self.file.info, "")

    def test_websocket_rejects_path_names(self):
        consumer = HomeConsumer()
        consumer.scope = {"user": self.user}
        for name in self.BAD_NAMES:
            with self.subTest(name=name):
                response = consumer.set_file_name(user_id=self.user.id, pk=self.file.id, name=name)
                self.assertFalse(response["success"])
                self._assert_untouched()

    def test_file_rename_rejects_path_names(self):
        for name in self.BAD_NAMES:
            with self.subTest(name=name), self.assertRaises(SuspiciousFileOperation):
                file_rename(self.file, name)
            self._assert_untouched()

    def test_plain_rename_still_works(self):
        response = self.client.post(
            reverse("api:file", kwargs={"idname": self.file.id}),
            data=json.dumps({"name": "renamed file.txt"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(os.listdir(self.media_root), ["renamed file.txt"])


class PerAlbumPublicUploadTestCase(TestCase):
    """Anonymous XHR uploads into an album with public_uploads enabled (api.views.upload_view)."""

    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.owner = CustomUser.objects.create_user(
            username="albumowner",
            email="albumowner@test.com",
            password=TEST_PASSWORD,  # nosec  # NOSONAR
        )
        cls.album = Albums.objects.create(user=cls.owner, name="drop-box")

    def setUp(self):
        site_settings = SiteSettings.objects.settings()
        site_settings.pub_load = False
        site_settings.per_album_public_uploads = True
        site_settings.save()
        self.album.public_uploads = True
        self.album.save()

    def upload(self, **headers):
        data = {"file": SimpleUploadedFile("drop.txt", b"hello drop box", content_type="text/plain")}
        return self.client.post(reverse("api:upload"), data, headers=headers)

    def test_anonymous_upload_into_public_album_succeeds(self):
        response = self.upload(albums=str(self.album.id))
        self.assertEqual(response.status_code, 200)
        file = Files.objects.latest("id")
        self.assertEqual(file.user.username, "anonymous")
        self.assertIn(self.album, file.albums.all())

    def test_anonymous_upload_rejected_when_site_switch_off(self):
        site_settings = SiteSettings.objects.settings()
        site_settings.per_album_public_uploads = False
        site_settings.save()
        response = self.upload(albums=str(self.album.id))
        self.assertEqual(response.status_code, 403)

    def test_anonymous_upload_rejected_when_album_switch_off(self):
        self.album.public_uploads = False
        self.album.save()
        response = self.upload(albums=str(self.album.id))
        self.assertEqual(response.status_code, 403)

    def test_anonymous_upload_rejected_without_targeting_the_album(self):
        response = self.upload()
        self.assertEqual(response.status_code, 403)

    def test_anonymous_upload_rejected_for_album_without_public_uploads(self):
        other_album = Albums.objects.create(user=self.owner, name="not-a-drop-box")
        response = self.upload(albums=str(other_album.id))
        self.assertEqual(response.status_code, 403)

    def test_owner_can_toggle_public_uploads_via_album_api(self):
        self.client.force_login(self.owner)
        response = self.client.patch(
            reverse("api:album-id", kwargs={"album_id": self.album.id}),
            data=json.dumps({"public_uploads": False}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.album.refresh_from_db()
        self.assertFalse(self.album.public_uploads)


class AlbumFilesAccessTestCase(TestCase):
    """GHSA-5cgj-9vrp-x976: /api/files/?album= must apply album and file privacy gates."""

    FILE_PW = "FilePass-SENTINEL"  # nosec  # NOSONAR
    ALBUM_PW = "AlbumPass-SENTINEL"  # nosec  # NOSONAR

    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.owner = CustomUser.objects.create_user(username="alice", password=TEST_PASSWORD)  # nosec  # NOSONAR
        cls.other = CustomUser.objects.create_user(username="bob", password=TEST_PASSWORD)  # nosec  # NOSONAR
        cls.superuser = CustomUser.objects.create_superuser(
            username="root", email="root@test.com", password=TEST_PASSWORD  # nosec  # NOSONAR
        )
        cls.private_album = Albums.objects.create(user=cls.owner, name="private", private=True)
        cls.password_album = Albums.objects.create(user=cls.owner, name="locked", password=cls.ALBUM_PW)
        cls.public_album = Albums.objects.create(user=cls.owner, name="public")

        def make(name, **kwargs):
            return Files.objects.create(user=cls.owner, name=name, file=name, mime="text/plain", **kwargs)

        cls.public_file = make("public.txt")
        cls.private_file = make("private.txt", private=True)
        cls.pw_file = make("pw.txt", password=cls.FILE_PW, exif={"GPSInfo": {"2": [1, 2, 3]}}, info="secret info")
        for album in (cls.private_album, cls.password_album, cls.public_album):
            album.files_set.add(cls.public_file, cls.private_file, cls.pw_file)

    def setUp(self):
        from django.core.cache import cache as _cache

        # files_view is cache_page'd; don't let one test's response leak into another
        _cache.clear()

    def list_album(self, album, **params):
        return self.client.get(
            reverse("api:files-amount", kwargs={"page": 1, "count": 100}), {"album": album.id, **params}
        )

    def names(self, response):
        return {f["name"] for f in response.json()["files"]}

    def assert_no_secrets(self, response):
        self.assertNotIn(self.FILE_PW, response.content.decode())

    def test_anonymous_private_album_404(self):
        self.assertEqual(self.list_album(self.private_album).status_code, 404)

    def test_non_owner_private_album_404(self):
        self.client.force_login(self.other)
        self.assertEqual(self.list_album(self.private_album).status_code, 404)

    def test_password_album_requires_album_password(self):
        self.assertEqual(self.list_album(self.password_album).status_code, 403)
        self.assertEqual(self.list_album(self.password_album, password="wrong").status_code, 403)  # nosec
        response = self.list_album(self.password_album, password=self.ALBUM_PW)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.names(response), {"public.txt", "pw.txt"})
        self.assert_no_secrets(response)

    def test_unknown_or_bad_album_404(self):
        url = reverse("api:files-amount", kwargs={"page": 1, "count": 100})
        self.assertEqual(self.client.get(url, {"album": "999999"}).status_code, 404)
        self.assertEqual(self.client.get(url, {"album": "abc"}).status_code, 404)

    def test_anonymous_public_album_hides_private_and_locks_password_files(self):
        response = self.list_album(self.public_album)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.names(response), {"public.txt", "pw.txt"})
        self.assert_no_secrets(response)
        pw = next(f for f in response.json()["files"] if f["name"] == "pw.txt")
        self.assertTrue(pw["locked"])
        self.assertTrue(pw["has_password"])
        self.assertEqual(pw["password"], "")
        self.assertNotIn("password=", pw["url"])
        self.assertEqual(pw["thumb"], "")
        self.assertEqual(pw["exif"], {})
        self.assertEqual(pw["info"], "")

    def test_non_owner_public_album_same_as_anonymous(self):
        self.client.force_login(self.other)
        response = self.list_album(self.public_album)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.names(response), {"public.txt", "pw.txt"})
        self.assert_no_secrets(response)
        pw = next(f for f in response.json()["files"] if f["name"] == "pw.txt")
        self.assertTrue(pw["locked"])
        self.assertTrue(pw["has_password"])

    def test_privacy_param_cannot_bypass_gate(self):
        response = self.list_album(self.public_album, privacy="private")
        self.assertEqual(response.json()["files"], [])

    def test_owner_sees_everything(self):
        self.client.force_login(self.owner)
        for album in (self.private_album, self.password_album, self.public_album):
            response = self.list_album(album)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.names(response), {"public.txt", "private.txt", "pw.txt"})
            pw = next(f for f in response.json()["files"] if f["name"] == "pw.txt")
            self.assertFalse(pw["locked"])
            self.assertEqual(pw["password"], self.FILE_PW)

    def test_superuser_sees_everything(self):
        self.client.force_login(self.superuser)
        response = self.list_album(self.private_album)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.names(response), {"public.txt", "private.txt", "pw.txt"})

    def test_locked_preview_page_does_not_leak_password(self):
        response = self.client.get(reverse("home:url-route", kwargs={"filename": "pw.txt"}))
        self.assertEqual(response.status_code, 403)
        self.assert_no_secrets(response)


class AlbumAttachOwnershipTestCase(TestCase):
    """Files may only be attached to albums the caller owns (or that allow public uploads)."""

    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.owner = CustomUser.objects.create_user(username="alice2", password=TEST_PASSWORD)  # nosec  # NOSONAR
        cls.other = CustomUser.objects.create_user(username="bob2", password=TEST_PASSWORD)  # nosec  # NOSONAR
        cls.private_album = Albums.objects.create(user=cls.owner, name="private", private=True)
        cls.drop_box = Albums.objects.create(user=cls.owner, name="drop-box", public_uploads=True)

    def setUp(self):
        site_settings = SiteSettings.objects.settings()
        site_settings.pub_load = False
        site_settings.per_album_public_uploads = True
        site_settings.save()

    def upload(self, data=None, **headers):
        payload = {"file": SimpleUploadedFile("drop.txt", b"hello", content_type="text/plain"), **(data or {})}
        return self.client.post(reverse("api:upload"), payload, headers=headers)

    def test_header_post_album_mismatch_is_rejected(self):
        response = self.upload({"albums": str(self.private_album.id)}, albums=str(self.drop_box.id))
        self.assertEqual(response.status_code, 403)
        self.assertFalse(self.private_album.files_set.exists())

    def test_public_upload_with_sitewide_pub_load_cannot_target_private_album(self):
        site_settings = SiteSettings.objects.settings()
        site_settings.pub_load = True
        site_settings.save()
        response = self.upload({"albums": str(self.private_album.id)})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.private_album.files_set.exists())

    def test_authenticated_upload_cannot_target_foreign_album(self):
        self.client.force_login(self.other)
        response = self.upload({"albums": str(self.private_album.id)})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.private_album.files_set.exists())

    def test_files_edit_cannot_attach_foreign_album(self):
        file = Files.objects.create(user=self.other, name="b.txt", file="b.txt", mime="text/plain")
        self.client.force_login(self.other)
        response = self.client.post(
            reverse("api:files-edit"),
            data=json.dumps({"ids": [file.id], "albums": [self.private_album.id]}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(file.albums.exists())

    def test_websocket_set_file_albums_cannot_attach_foreign_album(self):
        from unittest import mock

        file = Files.objects.create(user=self.other, name="c.txt", file="c.txt", mime="text/plain")
        consumer = HomeConsumer()
        consumer.scope = {"user": self.other}
        with mock.patch("home.consumers.file_album_websocket"):
            consumer.set_file_albums(user_id=self.other.id, pk=file.id, albums=[self.private_album.id])
        self.assertFalse(file.albums.exists())


class InvitePermissionsTestCase(TestCase):
    """Only superusers may create invites (they can grant superuser and quotas)."""

    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.superuser = CustomUser.objects.create_superuser(
            username="invite-admin", email="invite-admin@test.com", password=TEST_PASSWORD  # nosec  # NOSONAR
        )
        cls.user = CustomUser.objects.create_user(username="invite-user", password=TEST_PASSWORD)  # nosec  # NOSONAR
        cls.user_token = create_api_token(cls.user, name="Test Token")

    def setUp(self):
        from django.core.cache import cache as _cache

        # invites_view is cache_page'd
        _cache.clear()

    def post_invite(self, **kwargs):
        body = json.dumps({"super_user": True, "storage_quota": "0", "max_uses": 1})
        return self.client.post(reverse("api:invites"), data=body, content_type="application/json", **kwargs)

    def test_regular_user_session_cannot_create_invite(self):
        self.client.force_login(self.user)
        self.assertEqual(self.post_invite().status_code, 403)
        self.assertFalse(UserInvites.objects.exists())

    def test_regular_user_token_cannot_create_invite(self):
        response = self.post_invite(HTTP_AUTHORIZATION=f"Bearer {self.user_token}")
        self.assertEqual(response.status_code, 403)
        self.assertFalse(UserInvites.objects.exists())

    def test_anonymous_cannot_create_invite(self):
        self.assertIn(self.post_invite().status_code, (401, 403))
        self.assertFalse(UserInvites.objects.exists())

    def test_superuser_can_create_invite(self):
        self.client.force_login(self.superuser)
        response = self.post_invite()
        self.assertEqual(response.status_code, 200)
        invite = UserInvites.objects.get()
        self.assertTrue(invite.super_user)
        self.assertEqual(invite.owner, self.superuser)

    def test_regular_user_cannot_delete_invite(self):
        invite = UserInvites.objects.create(owner=self.superuser)
        self.client.force_login(self.user)
        response = self.client.delete(reverse("api:invite-detail", kwargs={"invite_id": invite.id}))
        self.assertEqual(response.status_code, 403)
        self.assertTrue(UserInvites.objects.filter(id=invite.id).exists())


class UserPatchFieldsTestCase(TestCase):
    """PATCH /api/user/ only applies an explicit allowlist of fields."""

    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.superuser = CustomUser.objects.create_superuser(
            username="patch-admin", email="patch-admin@test.com", password=TEST_PASSWORD  # nosec  # NOSONAR
        )
        cls.user = CustomUser.objects.create_user(
            username="patch-user", password=TEST_PASSWORD, storage_quota=1000  # nosec  # NOSONAR
        )
        cls.victim = CustomUser.objects.create_user(
            username="patch-victim", password=TEST_PASSWORD
        )  # nosec  # NOSONAR
        cls.user_token = create_api_token(cls.user, name="Test Token")

    def patch(self, body, url=None, **kwargs):
        url = url or reverse("api:current-user")
        return self.client.patch(url, data=json.dumps(body), content_type="application/json", **kwargs)

    def auth(self):
        return {"HTTP_AUTHORIZATION": f"Bearer {self.user_token}"}

    def test_user_can_update_own_preferences(self):
        response = self.patch(
            {"first_name": "Pat", "timezone": "UTC", "remove_exif": True, "default_file_private": True}, **self.auth()
        )
        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, "Pat")
        self.assertEqual(self.user.timezone, "UTC")
        self.assertTrue(self.user.remove_exif)
        self.assertTrue(self.user.default_file_private)

    def test_invalid_choice_rejected(self):
        response = self.patch({"timezone": "Not/AZone"}, **self.auth())
        self.assertEqual(response.status_code, 400)

    def test_user_cannot_change_quota_or_usage(self):
        self.patch({"storage_quota": 0, "storage_usage": 0}, **self.auth())
        self.user.refresh_from_db()
        self.assertEqual(self.user.storage_quota, 1000)

    def test_user_cannot_escalate(self):
        self.patch({"is_superuser": True, "is_staff": True}, **self.auth())
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_superuser)
        self.assertFalse(self.user.is_staff)

    def test_id_or_pk_cannot_retarget_another_user(self):
        for key in ("id", "pk"):
            with self.subTest(key=key):
                self.patch({key: self.victim.id, "username": "hijacked", "first_name": "x"}, **self.auth())
                self.victim.refresh_from_db()
                self.assertEqual(self.victim.username, "patch-victim")
                self.assertTrue(self.victim.check_password(TEST_PASSWORD))
                self.user.refresh_from_db()
                self.assertEqual(self.user.username, "patch-user")

    def test_user_cannot_change_password_via_api(self):
        response = self.patch({"password": "N3w-Passw0rd!"}, **self.auth())  # nosec  # NOSONAR
        self.assertEqual(response.status_code, 403)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(TEST_PASSWORD))

    def test_user_cannot_patch_other_user(self):
        response = self.patch(
            {"first_name": "x"}, url=reverse("api:user", kwargs={"user_id": self.victim.id}), **self.auth()
        )
        self.assertEqual(response.status_code, 403)

    def test_superuser_can_set_quota_and_password(self):
        self.client.force_login(self.superuser)
        url = reverse("api:user", kwargs={"user_id": self.victim.id})
        response = self.patch({"storage_quota": "1 GB", "password": "N3w-Passw0rd!"}, url=url)  # nosec  # NOSONAR
        self.assertEqual(response.status_code, 200)
        self.victim.refresh_from_db()
        self.assertGreater(self.victim.storage_quota, 0)
        self.assertTrue(self.victim.check_password("N3w-Passw0rd!"))  # nosec  # NOSONAR
        response = self.patch({"storage_quota": "not-a-size"}, url=url)
        self.assertEqual(response.status_code, 400)


class AlbumListingFollowupsTestCase(TestCase):
    """Upload album gate, album membership edits, cache invalidation and websocket payloads."""

    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.owner = CustomUser.objects.create_user(username="fu-owner", password=TEST_PASSWORD)  # nosec  # NOSONAR
        cls.other = CustomUser.objects.create_user(username="fu-other", password=TEST_PASSWORD)  # nosec  # NOSONAR
        cls.drop_box = Albums.objects.create(user=cls.owner, name="fu-drop", public_uploads=True)
        cls.private_album = Albums.objects.create(user=cls.owner, name="fu-private", private=True)

    def setUp(self):
        site_settings = SiteSettings.objects.settings()
        site_settings.pub_load = False
        site_settings.per_album_public_uploads = True
        site_settings.save()

    def upload(self, data=None, **headers):
        payload = {"file": SimpleUploadedFile("fu.txt", b"hello", content_type="text/plain"), **(data or {})}
        return self.client.post(reverse("api:upload"), payload, headers=headers)

    def test_empty_post_album_cannot_borrow_header_album_gate(self):
        before = Files.objects.count()
        response = self.upload({"albums": ""}, albums=str(self.drop_box.id))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(Files.objects.count(), before)

    def test_mixed_case_post_album_cannot_borrow_header_album_gate(self):
        response = self.upload({"Albums": str(self.private_album.id)}, albums=str(self.drop_box.id))
        self.assertEqual(response.status_code, 403)
        self.assertFalse(self.private_album.files_set.exists())

    def test_public_upload_into_drop_box_still_works(self):
        response = self.upload({"albums": str(self.drop_box.id)})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.drop_box.files_set.exists())

    def test_set_albums_keeps_memberships_editor_cannot_manage(self):
        own_album = Albums.objects.create(user=self.other, name="fu-own")
        file = Files.objects.create(user=self.other, name="fu-b.txt", file="fu-b.txt", mime="text/plain")
        file.albums.add(self.drop_box)
        self.client.force_login(self.other)
        response = self.client.post(
            reverse("api:files-edit"),
            data=json.dumps({"ids": [file.id], "albums": [own_album.id, self.drop_box.id]}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(file.albums.all()), {own_album, self.drop_box})

    def test_album_save_schedules_files_cache_clear(self):
        from unittest import mock

        from home.tasks import clear_files_cache

        with mock.patch("home.signals.debounce") as debounce:
            self.private_album.password = "changed"  # nosec  # NOSONAR
            self.private_album.save()
        self.assertIn(clear_files_cache, [c.args[0] for c in debounce.call_args_list])

    def test_websocket_private_files_schedules_files_cache_clear(self):
        from unittest import mock

        from home.tasks import clear_files_cache

        file = Files.objects.create(user=self.owner, name="fu-c.txt", file="fu-c.txt", mime="text/plain")
        consumer = HomeConsumer()
        consumer.scope = {"user": self.owner}
        with mock.patch("home.consumers.debounce") as debounce:
            consumer.private_files(user_id=self.owner.id, pks=[file.id], private=True)
        debounce.assert_called_with(clear_files_cache, "debounce.clear_files_cache")

    def test_file_update_websocket_payload_has_password_flag(self):
        from unittest import mock

        file = Files.objects.create(user=self.owner, name="fu-d.txt", file="fu-d.txt", mime="text/plain")
        with mock.patch("home.signals.update_file_websocket") as task:
            file.password = "x"  # nosec  # NOSONAR
            file.save(update_fields=["password"])
            self.assertTrue(task.apply_async.call_args.kwargs["args"][0]["has_password"])
            file.password = ""  # nosec  # NOSONAR
            file.save(update_fields=["password"])
            self.assertFalse(task.apply_async.call_args.kwargs["args"][0]["has_password"])


class AlbumDetailAccessTestCase(TestCase):
    """GET /api/album/<id> applies the album gate and never leaks the password to non-owners."""

    ALBUM_PW = "AlbumDetail-SENTINEL"  # nosec  # NOSONAR

    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.owner = CustomUser.objects.create_user(username="album-owner", password=TEST_PASSWORD)  # nosec  # NOSONAR
        cls.other = CustomUser.objects.create_user(username="album-other", password=TEST_PASSWORD)  # nosec  # NOSONAR
        cls.superuser = CustomUser.objects.create_superuser(
            username="album-admin", email="album-admin@test.com", password=TEST_PASSWORD  # nosec  # NOSONAR
        )
        cls.private_album = Albums.objects.create(user=cls.owner, name="private", private=True)
        cls.private_pw_album = Albums.objects.create(
            user=cls.owner, name="private-pw", private=True, password=cls.ALBUM_PW
        )
        cls.pw_album = Albums.objects.create(user=cls.owner, name="locked", password=cls.ALBUM_PW)
        cls.public_album = Albums.objects.create(user=cls.owner, name="public")

    def get(self, album, **params):
        return self.client.get(reverse("api:album-id", kwargs={"album_id": album.id}), params)

    def assert_no_password(self, response):
        self.assertNotIn(self.ALBUM_PW, response.content.decode())

    def test_non_owner_private_album_404(self):
        self.client.force_login(self.other)
        self.assertEqual(self.get(self.private_album).status_code, 404)
        # ?id= form too
        response = self.client.get(reverse("api:album"), {"id": self.private_album.id})
        self.assertEqual(response.status_code, 404)

    def test_non_owner_password_album_requires_password(self):
        self.client.force_login(self.other)
        for album in (self.pw_album, self.private_pw_album):
            with self.subTest(album=album.name):
                response = self.get(album)
                self.assertEqual(response.status_code, 403)
                self.assert_no_password(response)
                self.assertEqual(self.get(album, password="wrong").status_code, 403)  # nosec
                response = self.get(album, password=self.ALBUM_PW)
                self.assertEqual(response.status_code, 200)
                self.assert_no_password(response)
                self.assertTrue(response.json()["has_password"])

    def test_non_owner_public_album_ok(self):
        self.client.force_login(self.other)
        response = self.get(self.public_album)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["name"], "public")

    def test_owner_sees_password(self):
        self.client.force_login(self.owner)
        response = self.get(self.pw_album)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["password"], self.ALBUM_PW)

    def test_superuser_reads_any_album_without_password_value(self):
        self.client.force_login(self.superuser)
        for album in (self.private_album, self.pw_album):
            with self.subTest(album=album.name):
                response = self.get(album)
                self.assertEqual(response.status_code, 200)
                self.assert_no_password(response)

    def test_anonymous_rejected(self):
        self.assertIn(self.get(self.public_album).status_code, (401, 403))

    def test_superuser_patch_response_hides_password(self):
        self.client.force_login(self.superuser)
        response = self.client.patch(
            reverse("api:album-id", kwargs={"album_id": self.pw_album.id}),
            data=json.dumps({"description": "x"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assert_no_password(response)


class _AccessFixtureMixin:
    """Owner/other users, albums with each visibility, and files in all of them."""

    FILE_PW = "FilePass-SENTINEL2"  # nosec  # NOSONAR
    ALBUM_PW = "AlbumPass-SENTINEL2"  # nosec  # NOSONAR

    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.owner = CustomUser.objects.create_user(username="carol", password=TEST_PASSWORD)  # nosec  # NOSONAR
        cls.other = CustomUser.objects.create_user(username="dave", password=TEST_PASSWORD)  # nosec  # NOSONAR
        cls.private_album = Albums.objects.create(user=cls.owner, name="hidden", private=True)
        cls.password_album = Albums.objects.create(user=cls.owner, name="locked", password=cls.ALBUM_PW)
        cls.public_album = Albums.objects.create(user=cls.owner, name="shared")

        def make(name, **kwargs):
            return Files.objects.create(user=cls.owner, name=name, file=name, mime="text/plain", **kwargs)

        cls.public_file = make("r-public.txt")
        cls.private_file = make("r-private.txt", private=True)
        cls.pw_file = make("r-pw.txt", password=cls.FILE_PW)
        for album in (cls.private_album, cls.password_album, cls.public_album):
            album.files_set.add(cls.public_file, cls.private_file, cls.pw_file)

    def setUp(self):
        from django.core.cache import cache as _cache

        _cache.clear()


class RandomAlbumAccessTestCase(_AccessFixtureMixin, TestCase):
    """/api/random/album/ uses the same gate as the album file listing."""

    def random(self, album, **params):
        return self.client.get(reverse("api:random-album", kwargs={"user_album": str(album.id)}), params)

    def picked(self, response):
        self.assertEqual(response.status_code, 302)
        return response["Location"].rsplit("/", 1)[-1]

    def test_anonymous_private_album_404(self):
        self.assertEqual(self.random(self.private_album).status_code, 404)

    def test_non_owner_private_album_404(self):
        self.client.force_login(self.other)
        self.assertEqual(self.random(self.private_album).status_code, 404)

    def test_password_album_requires_password(self):
        self.assertEqual(self.random(self.password_album).status_code, 403)
        self.assertEqual(self.random(self.password_album, password=WRONG_PASSWORD).status_code, 403)
        for _ in range(10):
            self.assertEqual(self.picked(self.random(self.password_album, password=self.ALBUM_PW)), "r-public.txt")

    def test_public_album_only_offers_open_files_to_non_owners(self):
        for _ in range(10):
            self.assertEqual(self.picked(self.random(self.public_album)), "r-public.txt")
        self.client.force_login(self.other)
        for _ in range(10):
            self.assertEqual(self.picked(self.random(self.public_album)), "r-public.txt")

    def test_owner_gets_any_file(self):
        self.client.force_login(self.owner)
        names = {self.picked(self.random(album)) for album in (self.private_album,) for _ in range(40)}
        self.assertEqual(names, {"r-public.txt", "r-private.txt", "r-pw.txt"})

    def test_user_album_by_name_route(self):
        url = reverse("api:random-user-album", kwargs={"user_album": "carol", "idname": "shared"})
        self.assertEqual(self.picked(self.client.get(url)), "r-public.txt")
        url = reverse("api:random-user-album", kwargs={"user_album": "carol", "idname": "hidden"})
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_exhausted_album_max_views(self):
        Albums.objects.filter(pk=self.public_album.pk).update(maxv=2, view=2)
        self.assertEqual(self.random(self.public_album).status_code, 403)
        self.client.force_login(self.owner)
        self.assertEqual(self.random(self.public_album).status_code, 302)


class AlbumMaxViewsApiTestCase(_AccessFixtureMixin, TestCase):
    """Albums.maxv applies to the file-list API, not only the gallery page."""

    def list_album(self, album):
        return self.client.get(reverse("api:files-amount", kwargs={"page": 1, "count": 100}), {"album": album.id})

    def test_exhausted_album_blocks_new_viewers(self):
        Albums.objects.filter(pk=self.public_album.pk).update(maxv=1, view=1)
        self.assertEqual(self.list_album(self.public_album).status_code, 403)
        self.client.force_login(self.other)
        self.assertEqual(self.list_album(self.public_album).status_code, 403)

    def test_owner_exempt(self):
        Albums.objects.filter(pk=self.public_album.pk).update(maxv=1, view=5)
        self.client.force_login(self.owner)
        self.assertEqual(self.list_album(self.public_album).status_code, 200)

    def test_gallery_session_keeps_access_after_last_view(self):
        Albums.objects.filter(pk=self.public_album.pk).update(maxv=1, view=0)
        page = self.client.get(reverse("home:files"), {"album": self.public_album.id})
        self.assertEqual(page.status_code, 200)
        self.public_album.refresh_from_db()
        self.assertEqual(self.public_album.view, 1)
        # the gallery's own file-list fetch must still work for this session
        self.assertEqual(self.list_album(self.public_album).status_code, 200)

    def test_under_limit_allowed(self):
        Albums.objects.filter(pk=self.public_album.pk).update(maxv=3, view=1)
        self.assertEqual(self.list_album(self.public_album).status_code, 200)


class StreamCommandsVisibilityTestCase(TestCase):
    """/api/stream/commands/ applies the live page's visibility gate."""

    STREAM_PW = "StreamPass-SENTINEL"  # nosec  # NOSONAR

    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.owner = CustomUser.objects.create_user(username="erin", password=TEST_PASSWORD)  # nosec  # NOSONAR
        cls.other = CustomUser.objects.create_user(username="frank", password=TEST_PASSWORD)  # nosec  # NOSONAR
        Stream.objects.create(name="pub", title="Pub Title", description="Pub Desc", user=cls.owner)
        Stream.objects.create(name="priv", title="Priv Title", description="Priv Desc", user=cls.owner, public=False)
        Stream.objects.create(
            name="pw", title="Pw Title", description="Pw Desc", user=cls.owner, password=cls.STREAM_PW
        )

    def commands(self, name, **params):
        return self.client.get(reverse("api:stream-commands", kwargs={"name": name}), params)

    def test_public_stream_anonymous(self):
        r = self.commands("pub")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["title"], "Pub Title")
        self.assertEqual(r.json()["description"], "Pub Desc")

    def test_private_stream_hidden_from_anonymous(self):
        r = self.commands("priv")
        self.assertEqual(r.status_code, 404)
        self.assertNotIn("Priv Title", r.content.decode())

    def test_private_stream_visible_to_logged_in_user(self):
        self.client.force_login(self.other)
        r = self.commands("priv")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["title"], "Priv Title")

    def test_password_stream_metadata_needs_password(self):
        r = self.commands("pw")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["title"], "")
        self.assertEqual(r.json()["description"], "")
        self.assertIn("commands", r.json())
        self.assertEqual(self.commands("pw", password=WRONG_PASSWORD).json()["title"], "")
        r = self.commands("pw", password=self.STREAM_PW)
        self.assertEqual(r.json()["title"], "Pw Title")
        self.assertEqual(r.json()["description"], "Pw Desc")

    def test_password_stream_owner_sees_metadata(self):
        self.client.force_login(self.owner)
        self.assertEqual(self.commands("pw").json()["title"], "Pw Title")
