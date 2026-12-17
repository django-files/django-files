import io
import json
import logging
import os
import shutil
import tempfile
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from api.views import gen_short
from channels.testing import ChannelsLiveServerTestCase
from django.conf import settings
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from djangofiles.test_utils import TEST_PASSWORD, WRONG_PASSWORD
from home.models import Albums, Files, ShortURLs
from home.tasks import (
    app_init,
    delete_expired_files,
    flush_template_cache,
    process_stats,
)
from home.util.file import LocalFile, process_file
from home.util.image import ImageProcessor
from oauth.models import CustomUser
from PIL import ExifTags, Image, TiffImagePlugin
from playwright.sync_api import sync_playwright
from settings.managers import CACHE_KEY as SITE_SETTINGS_CACHE_KEY
from settings.models import SiteSettings

log = logging.getLogger("app")


class TestAuthViews(TestCase):
    """Test Auth Views"""

    views = {
        "oauth:login": 302,
        "home:index": 200,
        "home:gallery": 302,
        "home:uppy": 200,
        "home:files": 200,
        "home:albums": 200,
        "home:shorts": 200,
        "home:stats": 200,
        "settings:site": 200,
        "settings:user": 200,
        "settings:sharex": 200,
        "settings:sharex-url": 200,
        "settings:flameshot": 200,
        "api:status": 200,
        "api:stats-me": 200,
        "api:recent": 200,
        "api:auth-methods": 200,
    }

    def setUp(self):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        self.user = CustomUser.objects.create_superuser(username="testuser", password=TEST_PASSWORD)
        login = self.client.login(username="testuser", password=TEST_PASSWORD)
        log.info("login: %s", login)

    def test_views_with_auth(self):
        for view, status in self.views.items():
            print(f'Testing view "{view}" for code "{status}"')
            response = self.client.get(reverse(view))
            self.assertEqual(response.status_code, status)


class PlaywrightTest(ChannelsLiveServerTestCase):
    """Test Playwright"""

    screenshots = "screenshots"
    # TODO: Add Upload view back
    views = ["Gallery", "Upload/Files", "Upload/Text", "Files", "Albums", "Shorts", "Stats"]
    previews = ["README.md", "requirements.txt", "main.html", "home_tags.py", "an225.jpg"]
    context = None
    browser = None
    playwright = None
    user = None
    count = 0

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if not os.path.isdir(cls.screenshots):
            os.mkdir(cls.screenshots)
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.user = CustomUser.objects.create_superuser(username="testuser", password=TEST_PASSWORD)
        call_command("loaddata", "settings/fixtures/webhooks.json", verbosity=0)
        call_command("loaddata", "settings/fixtures/discord.json", verbosity=0)
        os.environ["DJANGO_ALLOW_ASYNC_UNSAFE"] = "true"
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch()
        cls.context = cls.browser.new_context(color_scheme="dark")
        # storage = cls.context.storage_state(path='state.json')
        # cls.context = cls.context.new_context(storage_state='state.json')
        log.info("settings.MEDIA_ROOT: %s", settings.MEDIA_ROOT)
        if os.path.isdir(settings.MEDIA_ROOT):
            log.info("Removing: %s", settings.MEDIA_ROOT)
            shutil.rmtree(settings.MEDIA_ROOT)

    def screenshot(self, page, name):
        self.count += 1
        page.screenshot(path=f"{self.screenshots}/{self.count:0>{2}}_{name}.png")

    def _ensure_nav_open(self, page):
        """Open the offcanvas nav on toolbar pages where the top navbar is hidden."""
        toggle = page.locator('[aria-label="Navigation"]').first
        if toggle.is_visible():
            toggle.click()
            page.wait_for_timeout(timeout=300)

    def _nav_link_click(self, page, text):
        link = page.locator(".nav-link").locator(f"text={text}").first
        if not link.is_visible():
            self._ensure_nav_open(page)
        link.click()

    def _nav_dropdown_click(self, page):
        if not page.locator("#navbarDropdown").first.is_visible():
            self._ensure_nav_open(page)
        if page.locator("#navbarDropdown").first.is_visible():
            page.locator("#navbarDropdown").first.click()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        cls.browser.close()
        cls.playwright.stop()

    def test_browser_views(self):
        settings = SiteSettings.objects.settings()
        settings.site_url = self.live_server_url
        settings.save()
        print(f"--- {self.live_server_url} ---")
        print("--- prep files for browser shots ---")
        print("-" * 40)
        log.debug("os.getcwd(): %s", os.getcwd())
        # process_file_path(Path('../.github/workflows/test.yaml'), self.user.id)
        # process_file_path(Path('../.prettierrc.json'), self.user.id)
        process_file_path(Path("./requirements.txt"), self.user.id)
        process_file_path(Path("../README.md"), self.user.id)
        process_file_path(Path("./templates/main.html"), self.user.id)
        process_file_path(Path("./home/templatetags/home_tags.py"), self.user.id)
        private_file = process_file_path(Path("../.assets/an225.jpg"), self.user.id)
        dirs = ["static/video", "../.assets"]
        for directory in dirs:
            dir_path = Path(directory)
            log.debug("directory: %s", dir_path)
            # Sort the files to ensure consistent order
            file_names = sorted(os.listdir(directory))
            for file_name in file_names:
                if file_name == "gps.jpg":
                    continue
                path = dir_path / file_name
                if path.is_file():
                    log.debug("path.name: %s", path.name)
                    file = process_file_path(path, self.user.id)
                    log.debug("file.pk: %s", file.pk)
        print("-" * 40)
        print("--- loading shorts for browser shots ---")
        for url in short_urls:
            short = ShortURLs.objects.create(url=url, short=gen_short(), user=self.user)
            log.debug("short: %s", short)
        print("-" * 40)
        print("--- Testing: process_stats")
        process_stats()
        print("--- Running: test_browser_views ---")
        page = self.context.new_page()
        page.goto(f"{self.live_server_url}/")
        page.locator("text=Django Files")
        page.wait_for_timeout(timeout=750)
        page.fill("[name=username]", "testuser")
        page.fill("[name=password]", TEST_PASSWORD)
        self.screenshot(page, "Login")

        page.locator("#login-button").click()
        page.locator("text=Home")
        page.wait_for_timeout(timeout=1000)
        self.screenshot(page, "Home")

        for view in self.views:
            print("---------- view: %s" % view)
            if "/" in view:
                log.debug("view: %s", view)
                menu, view = view.split("/")
                log.debug("menu: %s", menu)
                log.debug("view: %s", view)
                log.debug("NOT IMPLEMENTED!")
                continue
            else:
                if view == "Gallery":
                    log.debug("GALLERY")
                    page.goto(f"{self.live_server_url}/files/")
                    page.locator('a[href="/files/?view=gallery"]').first.click()
                elif view == "Stats":
                    log.debug("STATS")
                    self._nav_dropdown_click(page)
                    page.locator('a[href="/stats/"]').filter(visible=True).first.click()
                else:
                    log.debug("OTHER OTHER OTHER: %s", view)
                    self._nav_link_click(page, view)

            if view == "Upload":
                page.wait_for_timeout(timeout=750)
                self.screenshot(page, view)
            else:
                page.wait_for_timeout(timeout=500)
                # page.locator(f'text={view}')
                page.get_by_role("heading", name=view)
                self.screenshot(page, view)

            if view == "Files":
                page.locator(".ctx-menu").first.click()
                self.screenshot(page, f"{view}-file-context-dropdown")
                page.locator(".ctx-rename").first.click()
                page.wait_for_timeout(timeout=500)
                page.locator("#name").fill("iamrenamed.jpg")
                self.screenshot(page, f"{view}-rename-click")
                page.locator("#file-rename-submit").first.click()
                page.wait_for_timeout(timeout=500)
                self.screenshot(page, f"{view}-file-is-renamed")
                page.locator(".ctx-menu").first.click()
                page.locator(".ctx-delete").first.click()
                page.wait_for_timeout(timeout=500)
                self.screenshot(page, f"{view}-delete-click")

                page.locator("#confirm-delete").first.click()
                # page.wait_for_timeout(timeout=500)
                # self.screenshot(page, f'{view}-delete-deleted')

            if view == "Shorts":
                page.get_by_role("button", name="New Short").click()
                page.locator("#create-short-modal").wait_for(state="visible")
                page.locator("#url").fill("https://github.com/django-files/django-files/pkgs/container/django-files")
                page.get_by_role("button", name="Create").click()
                print("--- Testing: flush_template_cache")
                page.wait_for_timeout(timeout=250)
                flush_template_cache()
                # page.on('dialog', lambda dialog: dialog.accept())
                page.reload()
                page.locator(f"text={view}")
                self.screenshot(page, f"{view}-create")

                page.locator(".delete-short-btn").first.click()
                page.wait_for_timeout(timeout=300)
                self.screenshot(page, f"{view}-delete-click")

                page.locator("#short-delete-confirm").click()
                # page.wait_for_timeout(timeout=500)
                self.screenshot(page, f"{view}-delete-deleted")

            if view == "Albums":
                print("=========== ALBUMS ===============")
                page.get_by_role("button", name="New Album").click()
                page.locator("#create-album-modal").wait_for(state="visible")
                page.locator("#name").fill("My Cool Pictures")
                page.get_by_role("button", name="Create").click()
                flush_template_cache()
                page.reload()
                self.screenshot(page, f"{view}")
                self._nav_link_click(page, "Files")
                page.wait_for_timeout(timeout=350)
                page.locator(".ctx-menu").first.click()
                page.locator(".ctx-album").first.click()
                page.wait_for_timeout(timeout=500)
                page.locator(".addto-album").click()
                page.locator(".album-search-results").get_by_text("My Cool Pictures").click()
                self.screenshot(page, f"{view}-add-file")
                page.wait_for_timeout(timeout=500)
                page.locator("#fileAlbumModal .btn-close").click()
                page.locator("#fileAlbumModal").wait_for(state="hidden")
                self._nav_link_click(page, "Albums")
                page.get_by_text("My Cool Pictures").click()
                page.wait_for_timeout(timeout=500)
                self.screenshot(page, "Album-view")

        self._nav_dropdown_click(page)
        page.locator('a[href="/settings/user/"]').filter(visible=True).first.click()
        self.screenshot(page, "Settings-User")

        page.locator("#show_exif_preview").click()
        page.reload()
        page.wait_for_timeout(timeout=500)
        self.screenshot(page, "Settings-User-save-settings")

        page.locator(".deleteWebhookBtn").first.click()
        page.wait_for_timeout(timeout=500)
        self.screenshot(page, "Settings-delete-click")

        page.locator("#confirmDeleteWebhookBtn").click()
        page.wait_for_timeout(timeout=500)
        self.screenshot(page, "Settings-delete-deleted")

        page.goto(f"{self.live_server_url}{reverse('home:public-uppy')}")
        page.wait_for_timeout(timeout=500)
        self.screenshot(page, "Public-disabled-redirect")

        page.locator("#pub_load").click()
        page.reload()
        page.wait_for_timeout(timeout=500)
        self.screenshot(page, "Settings-Site-save-settings")

        # Note: this does not flush the cache since it is an async task, it just tests the UI flush button
        page.locator("#navbarDropdown").click()
        page.locator("#flush-cache").click()
        page.wait_for_timeout(timeout=500)
        self.screenshot(page, "Settings-Site-flush-cache")

        page.get_by_role("button", name="Create").click()
        page.wait_for_timeout(timeout=250)
        page.reload()
        page.locator("#invites").focus()
        self.screenshot(page, "Settings-invite-created")

        page.goto(f"{self.live_server_url}{reverse('home:public-uppy')}")
        page.wait_for_timeout(timeout=500)
        self.screenshot(page, "Public-enabled")

        control = "gps2.jpg"
        page.goto(f"{self.live_server_url}/u/{control}")
        page.wait_for_timeout(timeout=350)
        page.locator("text=12/17/2022 12:14:26")
        page.locator("text=samsung SM-G973U")
        page.locator("text=King County, Washington, United States")
        page.locator("text=109.0 m")
        page.locator("text=4mm")
        page.locator("text=1.5")
        page.locator("text=400")
        page.locator("text=1/120 s")
        self.screenshot(page, f"Preview-{control}")

        # Sidebar auto-opens on wide viewports; close it so .context-placement is clickable
        page.evaluate("closeSidebar()")
        page.wait_for_timeout(timeout=750)
        page.locator(".context-placement").click()
        page.locator("a.open-raw").first.click()
        page.wait_for_load_state()
        self.screenshot(page, f"Raw-{control}")

        for file in self.previews:
            # README.md's rendered markdown embeds third-party badge/logo images
            # (shields.io, GitHub, Apple's badge CDN); waiting for the default
            # "load" event ties this local smoke test to those hosts being
            # reachable, which is flaky in CI. domcontentloaded plus the
            # settle timeout below is enough for the screenshot.
            page.goto(f"{self.live_server_url}/u/{file}", wait_until="domcontentloaded")
            page.wait_for_timeout(timeout=1000)
            self.screenshot(page, f"Preview-{file}")

        page.goto(f"{self.live_server_url}/404")
        self.screenshot(page, "Error-404-authed")

        print("--- test_quotas ---")
        page.goto(f"{self.live_server_url}/settings/site/")
        page.get_by_label("Global Storage Quota").fill("750KB")
        page.get_by_label("Site Description").click()
        page.wait_for_timeout(timeout=500)
        page.reload()
        self.screenshot(page, "Site Settings with Global Quota Near Full")

        page.goto(f"{self.live_server_url}/uppy/")
        with page.expect_file_chooser() as fc_info:
            page.locator(".uppy-DashboardTab-iconMyDevice").click()
        file_chooser = fc_info.value
        file_chooser.set_files("../.assets/an225.jpg")
        page.locator(".uppy-c-btn-primary").click()
        page.wait_for_timeout(timeout=500)
        self.screenshot(page, "Upload Failed by Global Quota")

        # LOGOUT HAPPENS HERE
        page.goto(f"{self.live_server_url}/")
        page.locator("#navbarDropdown").click()
        page.locator(".log-out").filter(visible=True).click()
        page.wait_for_timeout(timeout=750)
        self.screenshot(page, "Logout")

        private_file.private = True
        private_file.save()
        page.goto(f"{self.live_server_url}{private_file.preview_uri()}")
        page.locator("text=Not Found")
        self.screenshot(page, "Error-404-private-file")

        private_file.password = "test123"
        private_file.save()
        page.goto(f"{self.live_server_url}/u/{private_file.name}")
        page.locator("text=Unlock")
        page.wait_for_timeout(timeout=600)
        self.screenshot(page, "File-password")

        page.fill("[name=password]", "test123")
        page.locator("#unlock-button").click()
        page.locator(f"text={private_file.size}")
        page.wait_for_timeout(timeout=250)
        self.screenshot(page, "File-unlock")


class ProcessFileMemorySafetyTests(TestCase):
    """
    Guards against a regression where process_file() read an entire upload
    into memory via f.read() before writing it to the temp file. That OOM-
    killed the worker importing a multi-GB stream recording in production
    (~4.3GB file, 2GiB container memory limit). process_file must only ever
    perform bounded reads (i.e. stream in chunks), regardless of input size.
    """

    class BoundedReadOnly(io.BytesIO):
        """Raises if anything calls .read() without a size limit."""

        def read(self, size=-1, /):
            if size is None or size < 0:
                raise AssertionError(
                    "process_file called read() without a bounded size — this reintroduces the bug "
                    "that OOM-killed the worker importing large stream recordings."
                )
            return super().read(size)

    def setUp(self):
        self.user = CustomUser.objects.create_user(username="memsafetyuser", password=TEST_PASSWORD)

    def test_process_file_never_reads_unbounded(self):
        payload = b"binary-data-chunk" * 400_000  # a few MB, enough to force multiple chunked reads
        f = self.BoundedReadOnly(payload)
        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            file = process_file("large-upload.bin", f, self.user.id)
            self.assertEqual(file.size, len(payload))

    def test_process_file_local_file_source(self):
        # LocalFile marks a server-owned on-disk file (stream recordings,
        # remote downloads) that process_file consumes in place with no
        # second temp copy; the source must still exist afterwards since
        # cleanup belongs to the caller.
        payload = b"local-path-data" * 1000
        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            with tempfile.NamedTemporaryFile(suffix=".bin") as src:
                src.write(payload)
                src.flush()
                file = process_file("recording.bin", LocalFile(src.name), self.user.id)
                self.assertTrue(os.path.exists(src.name))
            self.assertEqual(file.size, len(payload))


class ExifJsonSafetyTests(TestCase):
    """
    The exif JSONField has a CHECK (JSON_VALID(exif)) constraint on SQLite, and
    json.dumps writes NaN/Infinity as bare tokens that are not valid JSON. A
    photo with a 0/0 rational in its GPS IFD (seen on Pixel photos) made
    IFDRational float to NaN under Pillow 13+ (older Pillow raised
    ZeroDivisionError, which cast() already handled) and every upload of it
    failed with an IntegrityError / 500.
    """

    def setUp(self):
        # process_file builds a webhook payload from the site url after saving.
        # loaddata bypasses SiteSettings.save(), so drop any cached settings object.
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cache.delete(SITE_SETTINGS_CACHE_KEY)

    @staticmethod
    def float_behavior(pillow_13: bool):
        """
        pillow_13=True makes float(IFDRational) return the stored value (NaN
        for n/0) like Pillow 13+; False leaves the installed Pillow untouched.
        """
        if not pillow_13:
            return nullcontext()
        return patch.object(TiffImagePlugin.IFDRational, "__float__", lambda self: float(self._val), create=True)

    @staticmethod
    def zero_gps_jpeg() -> bytes:
        exif = Image.Exif()
        exif[ExifTags.IFD.GPSInfo] = {
            ExifTags.GPS.GPSVersionID: (2, 3, 0, 0),
            ExifTags.GPS.GPSTimeStamp: (TiffImagePlugin.IFDRational(0, 0),) * 3,
        }
        buf = io.BytesIO()
        Image.new("RGB", (8, 8), "red").save(buf, format="JPEG", exif=exif)
        return buf.getvalue()

    def assert_valid_json(self, value):
        try:
            json.dumps(value, allow_nan=False)
        except ValueError as error:
            self.fail(f"not valid JSON: {error}")

    def test_cast_replaces_non_finite_floats(self):
        for pillow_13 in (False, True):
            with self.subTest(pillow_13=pillow_13), self.float_behavior(pillow_13):
                result = ImageProcessor.cast(
                    {
                        "nan": float("nan"),
                        "inf": float("inf"),
                        "-inf": float("-inf"),
                        "rational": TiffImagePlugin.IFDRational(0, 0),
                        "nested": {"7": (TiffImagePlugin.IFDRational(0, 0), float("nan"))},
                    }
                )
                self.assert_valid_json(result)
                self.assertEqual(result["nan"], 0)
                self.assertEqual(result["inf"], 0)
                self.assertEqual(result["-inf"], 0)
                self.assertEqual(result["rational"], 0)
                self.assertEqual(result["nested"]["7"], (0, 0))

    def test_cast_keeps_finite_values(self):
        for pillow_13 in (False, True):
            with self.subTest(pillow_13=pillow_13), self.float_behavior(pillow_13):
                self.assertEqual(ImageProcessor.cast(TiffImagePlugin.IFDRational(1, 4)), 0.25)
                self.assertEqual(ImageProcessor.cast((TiffImagePlugin.IFDRational(3, 1), 1.5)), (3.0, 1.5))
                self.assertEqual(ImageProcessor.cast(0.0), 0.0)

    def test_upload_with_zero_denominator_gps_rational(self):
        user = CustomUser.objects.create_user(username="exifjsonuser", password=TEST_PASSWORD)
        for pillow_13 in (False, True):
            with self.subTest(pillow_13=pillow_13):
                with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
                    with self.float_behavior(pillow_13):
                        file = process_file(f"zero-gps-{pillow_13}.jpg", io.BytesIO(self.zero_gps_jpeg()), user.id)
                    file.refresh_from_db()
                    self.assertEqual(file.mime, "image/jpeg")
                    self.assert_valid_json(file.exif)
                    self.assertEqual(file.exif["GPSInfo"]["7"], [0, 0, 0])


class FilesTestCase(TestCase):
    """Test Files"""

    def setUp(self):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        self.user = CustomUser.objects.create_superuser(username="testuser", password=TEST_PASSWORD)
        login = self.client.login(username="testuser", password=TEST_PASSWORD)
        log.info("login: %s", login)
        site_settings = SiteSettings.objects.settings()
        log.info("site_settings: %s", site_settings)
        log.info("settings.MEDIA_ROOT: %s", settings.MEDIA_ROOT)
        if os.path.isdir(settings.MEDIA_ROOT):
            log.info("Removing: %s", settings.MEDIA_ROOT)
            shutil.rmtree(settings.MEDIA_ROOT)
        os.makedirs(settings.MEDIA_ROOT, exist_ok=True)

    def tearDown(self):
        pass

    def test_files(self):
        path = Path("../.assets/gps.jpg")
        print(f"--- Testing Control File: {path}")
        file = process_file_path(path, self.user.id)
        # with path.open(mode='rb') as f:
        #     file = process_file(path.name, f, self.user.id)
        print(f"file.file.path: {file.file.path}")
        print(f"file.get_url(): {file.get_url()}")
        print(f"file.preview_uri(): {file.preview_uri()}")
        self.assertRegex(file.get_url(), r"/r/gps\.jpg\?md5=.*&expires=.*")
        self.assertEqual(file.preview_uri(), "/u/gps.jpg")
        self.assertEqual(file.mime, "image/jpeg")
        self.assertEqual(file.size, 3518)
        self.assertEqual(file.get_size(), "3.5 KB")
        self.assertEqual(file.exif, exif_data)
        self.assertEqual(file.meta, meta_data)
        response = self.client.get(reverse("home:url-route", kwargs={"filename": file.name}), follow=True)
        self.assertEqual(response.status_code, 200)
        files = Files.objects.filter(user=self.user)
        self.assertEqual(len(os.listdir(settings.MEDIA_ROOT)), len(files) + 1)  # account for thumbnail added files

        print("--- Testing: API:REMOTE")
        url = "https://raw.githubusercontent.com/django-files/django-files/master/.assets/gps.jpg"
        data = {"url": url, "Expires-At": "1y"}
        response = self.client.post(reverse("api:remote"), data, content_type="application/json", follow=True)
        print(response.json())
        self.assertEqual(response.status_code, 200)
        files = Files.objects.filter(user=self.user)
        self.assertEqual(len(os.listdir(settings.MEDIA_ROOT)), len(files) + 1)

        print("--- Testing: SHORTS")
        url = "https://raw.githubusercontent.com/django-files/django-files/master/.assets/gps.jpg"
        body = {"url": url}
        response1 = self.client.post(reverse("home:shorten"), body, content_type="application/json", follow=True)
        data = response1.json()
        print(data)
        self.assertEqual(response1.status_code, 200)
        short = ShortURLs.objects.all().first()
        print(short)
        self.assertEqual(short.url, url)
        response2 = self.client.get(reverse("home:short", kwargs={"short": short.short}))
        self.assertEqual(response2.status_code, 302)
        print(response2.headers.get("Location"))
        self.assertEqual(response2.headers.get("Location"), short.url)

        print(f" --- MEDIA_ROOT: {settings.MEDIA_ROOT} - {len(os.listdir(settings.MEDIA_ROOT))}")
        print(os.listdir(settings.MEDIA_ROOT))

        files = Files.objects.filter(user=self.user)
        print(f"files count: {len(files)}")
        shorts = ShortURLs.objects.filter(user=self.user)
        print(f"shorts count: {len(shorts)}")

        print("--- Testing: app_init")
        app_init()
        print("--- Testing: delete_expired_files")
        delete_expired_files()


class PublicUppyViewTestCase(TestCase):
    """Test the /public/ endpoint (home.views.pub_uppy_view)"""

    def setUp(self):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        site_settings = SiteSettings.objects.settings()
        site_settings.pub_load = True
        site_settings.save()

    def test_anonymous_upload_without_info_field_does_not_crash(self):
        # info previously defaulted to None via POST.get("info"), which
        # violates the non-nullable Files.info CharField and 500'd for any
        # client (e.g. a ShareX-style config) that omits the field.
        data = {"file": SimpleUploadedFile("upload.txt", b"hello world", content_type="text/plain")}
        response = self.client.post(reverse("home:public-uppy"), data)
        self.assertEqual(response.status_code, 200)
        anon = CustomUser.objects.get(username="anonymous")
        file = Files.objects.filter(user=anon).latest("id")
        self.assertEqual(file.info, "")

    def test_anonymous_upload_resolves_to_anonymous_account(self):
        data = {"file": SimpleUploadedFile("upload2.txt", b"hello again", content_type="text/plain")}
        response = self.client.post(reverse("home:public-uppy"), data)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(CustomUser.objects.filter(username="public").exists())
        anon = CustomUser.objects.get(username="anonymous")
        self.assertTrue(Files.objects.filter(user=anon, name="upload2.txt").exists())


class PerAlbumPublicUploadPageTestCase(TestCase):
    """Test the /uppy/ endpoint (home.views.uppy_view) for per-album public uploads."""

    def setUp(self):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        self.owner = CustomUser.objects.create_superuser(username="albumowner2", password=TEST_PASSWORD)
        self.album = Albums.objects.create(user=self.owner, name="drop-box-2", public_uploads=True)
        site_settings = SiteSettings.objects.settings()
        site_settings.per_album_public_uploads = True
        site_settings.save()

    def test_anonymous_get_allowed_for_public_upload_album(self):
        response = self.client.get(reverse("home:uppy"), {"album": self.album.id})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.album.name)

    def test_anonymous_get_redirects_to_login_without_album(self):
        response = self.client.get(reverse("home:uppy"))
        self.assertRedirects(response, reverse("oauth:login") + "?next=" + reverse("home:uppy"))

    def test_anonymous_get_redirects_when_album_switch_off(self):
        self.album.public_uploads = False
        self.album.save()
        response = self.client.get(reverse("home:uppy"), {"album": self.album.id})
        self.assertEqual(response.status_code, 302)

    def test_authenticated_get_ignores_album_gating(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("home:uppy"))
        self.assertEqual(response.status_code, 200)


class ToggleAlbumPublicUploadsAjaxTestCase(TestCase):
    """Test /ajax/toggle_public_uploads/album/<pk>/ (home.views.toggle_public_uploads_album_ajax)"""

    def setUp(self):
        self.owner = CustomUser.objects.create_user(username="albumowner3", password=TEST_PASSWORD)
        self.other = CustomUser.objects.create_user(username="notowner", password=TEST_PASSWORD)
        self.album = Albums.objects.create(user=self.owner, name="drop-box-3")

    def test_owner_can_toggle(self):
        self.client.force_login(self.owner)
        response = self.client.post(reverse("home:toggle-public-uploads-album", args=[self.album.id]))
        self.assertEqual(response.status_code, 200)
        self.album.refresh_from_db()
        self.assertTrue(self.album.public_uploads)

    def test_non_owner_cannot_toggle(self):
        self.client.force_login(self.other)
        response = self.client.post(reverse("home:toggle-public-uploads-album", args=[self.album.id]))
        self.assertEqual(response.status_code, 401)
        self.album.refresh_from_db()
        self.assertFalse(self.album.public_uploads)

    def test_anonymous_cannot_toggle(self):
        response = self.client.post(reverse("home:toggle-public-uploads-album", args=[self.album.id]))
        self.assertEqual(response.status_code, 302)


class AlbumGalleryUploadButtonTestCase(TestCase):
    """Test the album gallery page's Upload button/uppy.js gating (home.views.files_view)."""

    def setUp(self):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        self.owner = CustomUser.objects.create_user(username="albumowner4", password=TEST_PASSWORD)
        self.other = CustomUser.objects.create_user(username="notowner2", password=TEST_PASSWORD)
        self.album = Albums.objects.create(user=self.owner, name="drop-box-4")

    def get_album(self):
        return self.client.get(reverse("home:files"), {"view": "gallery", "album": self.album.id})

    def test_owner_sees_upload_button_regardless_of_public_uploads(self):
        self.client.force_login(self.owner)
        response = self.get_album()
        self.assertContains(response, 'data-bs-target="#fileUploadModal"')
        self.assertContains(response, 'src="/static/js/uppy.js"')

    def test_non_owner_does_not_see_upload_button_when_public_uploads_off(self):
        self.client.force_login(self.other)
        response = self.get_album()
        self.assertNotContains(response, 'data-bs-target="#fileUploadModal"')
        self.assertNotContains(response, 'src="/static/js/uppy.js"')

    def test_anonymous_sees_upload_button_when_public_uploads_enabled(self):
        site_settings = SiteSettings.objects.settings()
        site_settings.per_album_public_uploads = True
        site_settings.save()
        self.album.public_uploads = True
        self.album.save()
        response = self.get_album()
        self.assertContains(response, 'data-bs-target="#fileUploadModal"')
        self.assertContains(response, 'src="/static/js/uppy.js"')

    def test_anonymous_does_not_see_upload_button_when_album_switch_off(self):
        site_settings = SiteSettings.objects.settings()
        site_settings.per_album_public_uploads = True
        site_settings.save()
        response = self.get_album()
        self.assertNotContains(response, 'data-bs-target="#fileUploadModal"')
        self.assertNotContains(response, 'src="/static/js/uppy.js"')


def process_file_path(path: Path, user_id: int) -> Files:
    print(f"--- Processing: path: {path}")
    with path.open(mode="rb") as f:
        file = process_file(path.name, f, user_id)
        log.debug("file: %s", file)
        return file


short_urls = [
    "https://github.com/django-files/django-files",
    "https://github.com/django-files/web-extension",
    "https://addons.mozilla.org/addon/django-files",
    "https://chrome.google.com/webstore/detail/django-files/abpbiefojfkekhkjnpakpekkpeibnjej",
]

meta_data = {"PILImageWidth": 128, "PILImageHeight": 96, "GPSArea": "Cascade, Idaho, United States"}

exif_data = {
    "ImageWidth": "4032",
    "ImageLength": "3024",
    "GPSInfo": {
        1: "N",
        2: (44.0, 30.0, 15.1703),
        3: "W",
        4: (116.0, 2.0, 1.1939),
        5: "",
        6: 1412.065,
        7: (22.0, 17.0, 38.0),
        29: "2022:12:21",
    },
    "ResolutionUnit": "2",
    "ExifOffset": "230",
    "Make": "samsung",
    "Model": "SM-G973U",
    "Software": "paint.net 4.3.12",
    "DateTime": "2022:12:21 15:18:20",
    "YCbCrPositioning": "1",
    "XResolution": "72.0",
    "YResolution": "72.0",
    "ExifVersion": "0220",
    "ComponentsConfiguration": "\x01\x02\x03",
    "ShutterSpeedValue": "8.415",
    "DateTimeOriginal": "2022:12:21 15:18:20",
    "DateTimeDigitized": "2022:12:21 15:18:20",
    "ApertureValue": "2.52",
    "BrightnessValue": "6.68",
    "ExposureBiasValue": "0.0",
    "MaxApertureValue": "1.16",
    "MeteringMode": "2",
    "Flash": "0",
    "FocalLength": "4.3",
    "ColorSpace": "1",
    "ExifImageWidth": "4032",
    "ExifInteroperabilityOffset": "724",
    "SceneCaptureType": "0",
    "SubsecTime": "094798",
    "SubsecTimeOriginal": "094798",
    "SubsecTimeDigitized": "094798",
    "ExifImageHeight": "3024",
    "SensingMethod": "1",
    "ExposureTime": "0.0029239766081871343",
    "FNumber": "2.4",
    "SceneType": "\x01",
    "ExposureProgram": "2",
    "ISOSpeedRatings": "50",
    "ExposureMode": "0",
    "FlashPixVersion": "0100",
    "WhiteBalance": "0",
    "FocalLengthIn35mmFilm": "26",
}


class PasswordCheckAjaxTestCase(TestCase):
    """/ajax/check_password/* keeps its 200/401 contract and is rate limited per IP."""

    FILE_PW = "CheckFilePw"  # nosec  # NOSONAR
    ALBUM_PW = "CheckAlbumPw"  # nosec  # NOSONAR
    STREAM_PW = "CheckStreamPw"  # nosec  # NOSONAR

    @classmethod
    def setUpTestData(cls):
        from home.models import Stream

        cls.owner = CustomUser.objects.create_user(username="pwcheck", password=TEST_PASSWORD)  # nosec  # NOSONAR
        cls.file = Files.objects.create(
            user=cls.owner, name="check.txt", file="check.txt", mime="text/plain", password=cls.FILE_PW
        )
        cls.album = Albums.objects.create(user=cls.owner, name="check-album", password=cls.ALBUM_PW)
        Stream.objects.create(name="check-stream", user=cls.owner, password=cls.STREAM_PW)

    def setUp(self):
        from django.core.cache import cache as _cache

        _cache.clear()

    def tearDown(self):
        self.setUp()  # drop rate-limit counters so later tests start fresh

    def urls(self):
        return (
            (reverse("home:check-password-file", args=[self.file.id]), self.FILE_PW),
            (reverse("home:check-password-album", args=[self.album.id]), self.ALBUM_PW),
            (reverse("home:check-password-stream", args=["check-stream"]), self.STREAM_PW),
        )

    def test_correct_wrong_and_missing_password(self):
        for url, password in self.urls():
            self.assertEqual(self.client.post(url, {"password": password}).status_code, 200, url)
            self.assertEqual(self.client.post(url, {"password": password + "x"}).status_code, 401, url)
            self.assertEqual(self.client.post(url).status_code, 401, url)

    def test_rate_limited_per_ip(self):
        for url, password in self.urls():
            for _ in range(10):
                self.assertEqual(self.client.post(url, {"password": WRONG_PASSWORD}).status_code, 401)
            self.assertEqual(self.client.post(url, {"password": password}).status_code, 429, url)
            # a different client IP has its own budget
            response = self.client.post(url, {"password": password}, REMOTE_ADDR="10.9.8.7")
            self.assertEqual(response.status_code, 200, url)

    def test_get_not_allowed(self):
        url, _ = self.urls()[0]
        self.assertEqual(self.client.get(url).status_code, 405)


class FileViewLimitTestCase(TestCase):
    """Views are counted only after access is granted, and Files.maxv is enforced for non-owners."""

    FILE_PW = "ViewLimitPw"  # nosec  # NOSONAR

    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.owner = CustomUser.objects.create_user(username="viewowner", password=TEST_PASSWORD)  # nosec  # NOSONAR
        cls.other = CustomUser.objects.create_user(username="viewother", password=TEST_PASSWORD)  # nosec  # NOSONAR

    def setUp(self):
        self.file = Files.objects.create(user=self.owner, name="views.txt", file="views.txt", mime="text/plain")

    def tearDown(self):
        from django.core.cache import cache as _cache

        # get_url() caches the signed URL by pk; SQLite reuses pks after rollback
        _cache.clear()

    def raw(self, client=None, **params):
        return (client or self.client).get(reverse("home:url-raw-redirect", args=[self.file.name]), params)

    def views(self):
        self.file.refresh_from_db()
        return self.file.view

    def test_locked_preview_does_not_count_view(self):
        Files.objects.filter(pk=self.file.pk).update(password=self.FILE_PW)
        response = self.client.get(reverse("home:url-route", args=[self.file.name]))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.views(), 0)
        self.assertEqual(self.raw().status_code, 403)
        self.assertEqual(self.views(), 0)
        # the unlock must still count once the password is supplied
        self.assertEqual(self.raw(password=self.FILE_PW).status_code, 302)
        self.assertEqual(self.views(), 1)

    def test_private_preview_does_not_count_view(self):
        Files.objects.filter(pk=self.file.pk).update(private=True)
        self.assertEqual(self.client.get(reverse("home:url-route", args=[self.file.name])).status_code, 404)
        self.assertEqual(self.views(), 0)

    def test_view_counted_once_per_session(self):
        self.assertEqual(self.raw().status_code, 302)
        self.assertEqual(self.raw().status_code, 302)
        self.assertEqual(self.views(), 1)

    def test_max_views_enforced_for_new_viewers(self):
        Files.objects.filter(pk=self.file.pk).update(maxv=1)
        self.assertEqual(self.raw().status_code, 302)
        self.assertEqual(self.views(), 1)
        # the session that used the last view keeps access
        self.assertEqual(self.raw().status_code, 302)
        other_client = self.client_class()
        self.assertEqual(self.raw(other_client).status_code, 403)
        self.assertEqual(other_client.get(reverse("home:url-route", args=[self.file.name])).status_code, 403)
        other_client.force_login(self.other)
        self.assertEqual(self.raw(other_client).status_code, 403)
        self.assertEqual(self.views(), 1)

    def test_owner_exempt_from_max_views(self):
        Files.objects.filter(pk=self.file.pk).update(maxv=1, view=3)
        self.client.force_login(self.owner)
        self.assertEqual(self.raw().status_code, 302)

    def test_unlimited_when_maxv_zero(self):
        Files.objects.filter(pk=self.file.pk).update(maxv=0, view=100)
        self.assertEqual(self.raw().status_code, 302)

    def test_owner_and_superuser_views_not_counted(self):
        Files.objects.filter(pk=self.file.pk).update(maxv=1)
        superuser = CustomUser.objects.create_superuser(
            username="viewadmin", email="viewadmin@test.com", password=TEST_PASSWORD  # nosec  # NOSONAR
        )
        for user in (self.owner, superuser):
            client = self.client_class()
            client.force_login(user)
            self.assertEqual(self.raw(client).status_code, 302)
            self.assertEqual(client.get(reverse("home:url-route", args=[self.file.name])).status_code, 200)
        self.assertEqual(self.views(), 0)
        # the single allowed view is still available to someone else
        self.assertEqual(self.raw().status_code, 302)
        self.assertEqual(self.views(), 1)


class AlbumOwnerViewsTestCase(TestCase):
    """Album owners don't use up their album's max views in the gallery."""

    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.owner = CustomUser.objects.create_user(
            username="albumviewowner", password=TEST_PASSWORD
        )  # nosec  # NOSONAR
        cls.album = Albums.objects.create(user=cls.owner, name="counted", maxv=1)

    def gallery(self, client):
        return client.get(reverse("home:files"), {"album": self.album.id})

    def test_owner_gallery_view_not_counted(self):
        self.client.force_login(self.owner)
        self.assertEqual(self.gallery(self.client).status_code, 200)
        self.album.refresh_from_db()
        self.assertEqual(self.album.view, 0)
        visitor = self.client_class()
        self.assertEqual(self.gallery(visitor).status_code, 200)
        self.album.refresh_from_db()
        self.assertEqual(self.album.view, 1)
        self.assertEqual(self.gallery(self.client_class()).status_code, 403)
        # owner still exempt once exhausted
        self.assertEqual(self.gallery(self.client).status_code, 200)


class AlbumNameRedirectTestCase(TestCase):
    """/files/?album=<name> resolves safely when album names repeat across users."""

    ALBUM_PW = "NamedAlbumPw"  # nosec  # NOSONAR

    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.alice = CustomUser.objects.create_user(username="namealice", password=TEST_PASSWORD)  # nosec  # NOSONAR
        cls.bob = CustomUser.objects.create_user(username="namebob", password=TEST_PASSWORD)  # nosec  # NOSONAR
        cls.alice_trip = Albums.objects.create(user=cls.alice, name="trip", private=True)
        cls.bob_trip = Albums.objects.create(user=cls.bob, name="trip")
        cls.alice_secret = Albums.objects.create(user=cls.alice, name="secret", private=True)
        cls.alice_locked = Albums.objects.create(user=cls.alice, name="locked-album", password=cls.ALBUM_PW)
        cls.alice_dup = Albums.objects.create(user=cls.alice, name="dup")
        cls.bob_dup = Albums.objects.create(user=cls.bob, name="dup")

    def by_name(self, name, **params):
        return self.client.get(reverse("home:files"), {"album": name, **params})

    def assert_redirects_to(self, response, album):
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith(f"{reverse('home:files')}?album={album.id}"))

    def test_own_album_preferred(self):
        self.client.force_login(self.alice)
        self.assert_redirects_to(self.by_name("trip"), self.alice_trip)
        self.assert_redirects_to(self.by_name("dup"), self.alice_dup)
        self.client.force_login(self.bob)
        self.assert_redirects_to(self.by_name("trip"), self.bob_trip)

    def test_other_users_private_album_not_resolved(self):
        response = self.by_name("trip")
        self.assert_redirects_to(response, self.bob_trip)
        for client_user in (None, self.bob):
            if client_user:
                self.client.force_login(client_user)
            response = self.by_name("secret", password="")
            self.assertEqual(response.status_code, 404)
            self.assertNotIn(f"album={self.alice_secret.id}", response.get("Location", ""))

    def test_ambiguous_name_is_404_not_500(self):
        self.assertEqual(self.by_name("dup").status_code, 404)
        self.assertEqual(self.by_name("dup", password="").status_code, 404)

    def test_password_album_needs_password(self):
        self.assertEqual(self.by_name("locked-album").status_code, 404)
        self.assertEqual(self.by_name("locked-album", password="wrong").status_code, 404)  # nosec
        response = self.by_name("locked-album", password=self.ALBUM_PW)
        self.assert_redirects_to(response, self.alice_locked)
        # the follow-up gallery request passes the lock without prompting again
        self.assertEqual(self.client.get(response["Location"]).status_code, 200)

    def test_unknown_name_404(self):
        self.assertEqual(self.by_name("does-not-exist").status_code, 404)
