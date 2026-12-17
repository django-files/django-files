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
