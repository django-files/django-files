import os
import tempfile
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from home.models import Stream, StreamHistory
from home.util import stream_record
from oauth.models import CustomUser

HOOK = "recordhooksecret"  # nosec  # NOSONAR
STAMP = "-251217-14:30:45.flv"

# (raw stream name as nginx-rtmp puts it in the callback's `name=`, file name
# stem as nginx-rtmp writes it to disk). nginx-rtmp percent-escapes the name in
# the filename: only alphanumerics and `-._~` stay literal, everything else
# (UTF-8 bytes included) becomes uppercase %XX. Verified against a real
# nginx-rtmp; the names were rejected before the hook compared escaped names.
ESCAPED_NAMES = (
    ("a:b", "a%3Ab"),
    ("a@b", "a%40b"),
    ("a+b", "a%2Bb"),
    ("a=b", "a%3Db"),
    ("my stream", "my%20stream"),
    ("ünï", "%C3%BCn%C3%AF"),
    ("日本語", "%E6%97%A5%E6%9C%AC%E8%AA%9E"),
    ("my%20stream", "my%2520stream"),
    ("a/b", "a%2Fb"),
)


@override_settings(
    RECORD_HOOK_SECRET=HOOK,
    RECORD_HOOK_SECRET_FILE="/nonexistent/record-hook.secret",  # nosec B106
)
class StreamRecordHookTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        cls.user = CustomUser.objects.create_user(username="recorder", password="not-used")  # nosec  # NOSONAR

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir_patch = patch.object(stream_record, "RECORD_DIR", self.tmp.name)
        self.dir_patch.start()
        self.addCleanup(self.dir_patch.stop)

    def _url(self, secret=HOOK):
        return reverse("api:stream-record-done", kwargs={"secret": secret})

    def _write(self, name):
        path = os.path.join(self.tmp.name, name)
        with open(path, "wb") as handle:
            handle.write(b"flv")
        return path

    def test_hook_is_outside_the_stream_name_namespace(self):
        hook = reverse("api:stream-record-done", kwargs={"secret": HOOK})
        detail = reverse("api:stream-detail", kwargs={"name": "record"})
        self.assertTrue(hook.startswith("/api/hooks/stream-record/"))
        self.assertNotEqual(hook.split("?")[0], detail)
        response = self.client.get("/api/hooks/stream-record/")
        self.assertEqual(response.status_code, 404)

    def test_wrong_secret_does_not_delete(self):
        path = self._write("mystream-251217-14:30:45.flv")
        response = self.client.get(
            self._url("wrong"),
            {"name": "mystream", "path": path},
        )
        self.assertEqual(response.status_code, 403)
        self.assertTrue(os.path.exists(path))

    def test_other_streams_file_is_not_deleted(self):
        victim = self._write("victim-251217-14:30:45.flv")
        response = self.client.get(self._url(), {"name": "mystream", "path": victim})
        self.assertEqual(response.status_code, 400)
        self.assertTrue(os.path.exists(victim))

    def test_path_outside_record_dir_is_rejected(self):
        outside = os.path.join(tempfile.gettempdir(), "escaped-recording.flv")
        with open(outside, "wb") as handle:
            handle.write(b"nope")
        self.addCleanup(lambda: os.path.exists(outside) and os.remove(outside))
        response = self.client.get(self._url(), {"name": "mystream", "path": outside})
        self.assertEqual(response.status_code, 400)
        self.assertTrue(os.path.exists(outside))

    def test_unknown_stream_deletes_only_its_own_recording(self):
        path = self._write("gone-251217-14:30:45.flv")
        response = self.client.get(self._url(), {"name": "gone", "path": path})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(os.path.exists(path))

    @patch("api.views.import_stream_recording.delay")
    def test_matching_recording_is_imported(self, delay):
        stream = Stream.objects.create(name="mystream", title="Mine", user=self.user, record=True)
        StreamHistory.objects.create(stream=stream)
        path = self._write("mystream-251217-14:30:45.flv")
        response = self.client.get(self._url(), {"name": "mystream", "path": path})
        self.assertEqual(response.status_code, 200)
        delay.assert_called_once()
        self.assertEqual(delay.call_args.args[1], os.path.realpath(path))
        self.assertTrue(os.path.exists(path))

    def _stream(self, name):
        stream = Stream.objects.create(name=name, title=name, user=self.user, record=True)
        StreamHistory.objects.create(stream=stream)
        return stream

    @patch("api.views.import_stream_recording.delay")
    def test_names_nginx_escapes_are_imported_by_their_escaped_file(self, delay):
        for name, escaped in ESCAPED_NAMES:
            with self.subTest(name=name):
                delay.reset_mock()
                self._stream(name)
                path = self._write(escaped + STAMP)
                response = self.client.get(self._url(), {"name": name, "path": path})
                self.assertEqual(response.status_code, 200)
                delay.assert_called_once()
                self.assertEqual(delay.call_args.args[1], os.path.realpath(path))
                self.assertTrue(os.path.exists(path))

    @patch("api.views.import_stream_recording.delay")
    def test_unknown_escaped_stream_deletes_only_its_own_recording(self, delay):
        path = self._write("gone%3Aaway" + STAMP)
        other = self._write("gone%253Aaway" + STAMP)
        response = self.client.get(self._url(), {"name": "gone:away", "path": path})
        self.assertEqual(response.status_code, 200)
        delay.assert_not_called()
        self.assertFalse(os.path.exists(path))
        self.assertTrue(os.path.exists(other))

    @patch("api.views.import_stream_recording.delay")
    def test_file_named_with_the_raw_name_is_rejected(self, delay):
        for name, escaped in ESCAPED_NAMES:
            if name == escaped:
                continue
            with self.subTest(name=name):
                self._stream(name)
                path = self._write(name.replace("/", "_") + STAMP)
                response = self.client.get(self._url(), {"name": name, "path": path})
                self.assertEqual(response.status_code, 400)
                self.assertTrue(os.path.exists(path))
        delay.assert_not_called()

    @patch("api.views.import_stream_recording.delay")
    def test_name_that_looks_escaped_does_not_claim_another_streams_file(self, delay):
        victim = self._write("a%3Ab" + STAMP)  # stream "a:b"
        for name in ("a%3Ab", "a%3ab", "a:b ", "a"):
            with self.subTest(name=name):
                self._stream(name)
                response = self.client.get(self._url(), {"name": name, "path": victim})
                self.assertEqual(response.status_code, 400)
                self.assertTrue(os.path.exists(victim))
        delay.assert_not_called()

    def test_recording_for_stream_is_exact_on_the_escaped_name(self):
        cases = (
            ("a-victim" + STAMP, "a", False),  # `a` must not match `a-victim-...`
            ("a-victim" + STAMP, "a-victim", True),
            ("a-111111-11%3A11%3A11" + STAMP, "a", False),  # stream "a-111111-11:11:11"
            ("a-111111-11%3A11%3A11" + STAMP, "a-111111-11:11:11", True),
            ("a-111111-11:11:11" + STAMP, "a-111111-11:11:11", False),  # nginx would have escaped the colons
            ("a" + STAMP, "a-25", False),
            ("a" + STAMP, "a" + STAMP[:-4], False),
            ("a%2Fb" + STAMP, "a/b", True),
            ("a%2fb" + STAMP, "a/b", False),  # nginx writes uppercase hex
            ("a" + STAMP + "x", "a", False),
            ("a" + STAMP.replace(".flv", ".mp4"), "a", False),
            ("a" + STAMP, "", False),
            ("a" + STAMP, "a\x00", False),
        )
        for filename, name, accepted in cases:
            with self.subTest(filename=filename, name=name):
                path = self._write(filename)
                result = stream_record.recording_for_stream(path, name)
                self.assertEqual(result, os.path.realpath(path) if accepted else None)

    def test_separator_in_name_does_not_match_a_nested_path(self):
        # nginx records stream `a/b` as `a%2Fb-...`, never as a file `b-...`
        # inside a directory `a`; the name's `/` must not be read as a path.
        os.mkdir(os.path.join(self.tmp.name, "a"))
        nested = self._write(os.path.join("a", "b" + STAMP))
        self.assertIsNone(stream_record.recording_for_stream(nested, "a/b"))
        self.assertIsNone(stream_record.recording_for_stream(nested, "a\\b"))

    @patch("api.views.import_stream_recording.delay")
    def test_unicode_digits_in_the_suffix_are_rejected(self, delay):
        self._stream("mystream")
        arabic_indic = "١٢٣٤٥٦"
        fullwidth = "１２:３４:５６"
        for filename in (
            f"mystream-{arabic_indic}-14:30:45.flv",
            f"mystream-251217-{fullwidth}.flv",
        ):
            with self.subTest(filename=filename):
                path = self._write(filename)
                response = self.client.get(self._url(), {"name": "mystream", "path": path})
                self.assertEqual(response.status_code, 400)
                self.assertTrue(os.path.exists(path))
        delay.assert_not_called()

    def test_symlink_to_a_file_outside_record_dir_is_rejected(self):
        with tempfile.TemporaryDirectory() as outside:
            target = os.path.join(outside, "victim" + STAMP)
            with open(target, "wb") as handle:
                handle.write(b"keep")
            link = os.path.join(self.tmp.name, "mine" + STAMP)
            os.symlink(target, link)
            self.assertIsNone(stream_record.recording_for_stream(link, "mine"))
            self.assertIsNone(stream_record.recording_for_stream(link, "victim"))
            stream_record.delete_recording_file(link)
            self.assertTrue(os.path.exists(target))
