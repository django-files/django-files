"""
WebSocket consumer authorization tests.

process_message runs sync handlers through database_sync_to_async in another
thread, which cannot see the uncommitted rows of a plain TestCase, so these
use TransactionTestCase. Handlers are either dispatched through
process_message or called directly on a consumer with a stubbed scope.
"""

import asyncio
import secrets
import uuid
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from channels.db import database_sync_to_async
from channels.layers import get_channel_layer
from channels.testing import WebsocketCommunicator
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.backends.cache import SessionStore
from django.core.management import call_command
from django.core.management.color import no_style
from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.urls import reverse
from djangofiles.test_utils import TEST_PASSWORD, WRONG_PASSWORD
from home import consumers
from home.consumers import (
    _ALLOWED_METHODS,
    _ANONYMOUS_METHODS,
    _SUPERUSER_METHODS,
    HomeConsumer,
)
from home.models import Albums, Files, Stream, Tag
from home.util.auth import create_api_token
from home.util.stream_access import REVALIDATE_EVENT_TYPE, STREAM_EVENT_TYPE
from oauth.models import CustomUser

IN_MEMORY_LAYERS = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}
AUTH_REQUIRED = "Authentication Required!"
CHAT_UNAVAILABLE = "Chat is not available."


def _unique(prefix: str) -> str:
    return f"{prefix}{uuid.uuid4().hex[:10]}"


def _random_ip() -> str:
    return f"10.{secrets.randbelow(250)}.{secrets.randbelow(250)}.{secrets.randbelow(250) + 1}"


def _reset_sequences():
    """
    TransactionTestCase flushes rows but not SQLite AUTOINCREMENT counters;
    later live-server tests load fixtures that assume the first user is pk 1.
    """
    sql = connection.ops.sequence_reset_by_name_sql(no_style(), connection.introspection.sequence_list())
    with connection.cursor() as cursor:
        for statement in sql:
            cursor.execute(statement)


@override_settings(CHANNEL_LAYERS=IN_MEMORY_LAYERS)
class ConsumerTestBase(TransactionTestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        _reset_sequences()

    def setUp(self):
        mocks = {}
        for target in (
            "home.consumers.file_album_websocket.apply_async",
            "home.consumers.file_tag_websocket.apply_async",
            "home.consumers.album_tag_websocket.apply_async",
            "home.consumers.stream_tag_websocket.apply_async",
            "home.consumers.dispatch_webhook_event.delay",
        ):
            patcher = patch(target)
            mocks[target.split(".")[2]] = patcher.start()
            self.addCleanup(patcher.stop)
        self.file_ws = mocks["file_tag_websocket"]
        call_command("loaddata", "settings/fixtures/sitesettings.json", verbosity=0)
        self.owner = CustomUser.objects.create_user(username=_unique("owner"), password=TEST_PASSWORD)  # nosec
        self.other = CustomUser.objects.create_user(username=_unique("other"), password=TEST_PASSWORD)  # nosec
        self.admin = CustomUser.objects.create_user(
            username=_unique("admin"), password=TEST_PASSWORD, is_superuser=True  # nosec
        )
        self.file = Files.objects.create(user=self.owner, name=_unique("f") + ".txt", file="f.txt", mime="text/plain")
        self.album = Albums.objects.create(user=self.owner, name=_unique("album"))
        self.file.albums.add(self.album)
        self.stream = Stream.objects.create(
            user=self.owner, name=_unique("s"), title="Title", live_chat=True, anonymous_chat=False
        )

    def consumer(self, user=None, session=None, ip=None, headers=()):
        consumer = HomeConsumer()
        consumer.scope = {
            "user": user or AnonymousUser(),
            "session": session,
            "client": (ip or _random_ip(), 50000),
            "headers": list(headers),
        }
        consumer.channel_layer = get_channel_layer()
        consumer.channel_name = f"test.{uuid.uuid4().hex}"
        consumer.send = AsyncMock()
        return consumer

    @staticmethod
    def anon_session() -> SessionStore:
        session = SessionStore()
        session.save()
        return session

    @staticmethod
    def sent(consumer) -> list:
        import json

        return [json.loads(call.kwargs["text_data"]) for call in consumer.send.call_args_list]

    def snapshot(self):
        self.file.refresh_from_db()
        self.album.refresh_from_db()
        self.stream.refresh_from_db()
        return (
            self.file.name,
            self.file.private,
            self.file.password,
            self.file.info,
            self.file.expr,
            sorted(self.file.albums.values_list("id", flat=True)),
            sorted(self.file.tags.values_list("tag__name", flat=True)),
            self.album.password,
            self.album.private,
            self.stream.title,
            self.stream.password,
            self.stream.public,
            Files.objects.count(),
            Albums.objects.count(),
            Stream.objects.count(),
            Tag.objects.count(),
        )


class DispatchGateTests(ConsumerTestBase):
    def test_allowlists_are_subsets(self):
        self.assertTrue(_ANONYMOUS_METHODS <= _ALLOWED_METHODS)
        self.assertTrue(_SUPERUSER_METHODS <= _ALLOWED_METHODS)
        self.assertFalse(_ANONYMOUS_METHODS & _SUPERUSER_METHODS)

    def test_anonymous_rejected_for_every_non_anonymous_method(self):
        before = self.snapshot()
        params = {
            "pk": self.file.pk,
            "pks": [[self.file.pk]],
            "name": self.stream.name,
            "title": "pwned",
            "description": "pwned",
            "password": WRONG_PASSWORD,
            "private": True,
            "public": False,
            "public_uploads": True,
            "expr": "1d",
            "albums": [],
            "album": self.album.pk,
            "album_name": "x",
            "tag": "x",
            "tags": ["x"],
            "action": "add",
            "enabled": False,
            "record": True,
            "target": "x",
            "text_data": "x",
        }
        consumer = self.consumer(session=self.anon_session())
        for method in sorted(_ALLOWED_METHODS - _ANONYMOUS_METHODS):
            with self.subTest(method=method):
                response = async_to_sync(consumer.process_message)({"method": method, **params})
                self.assertFalse(response["success"])
                self.assertEqual(response["message"], AUTH_REQUIRED)
        self.assertEqual(self.snapshot(), before)
        consumer.send.assert_not_called()

    def test_inactive_session_user_treated_as_anonymous(self):
        self.owner.is_active = False
        self.owner.save()
        consumer = self.consumer(self.owner)
        response = async_to_sync(consumer.process_message)({"method": "toggle-private-file", "pk": self.file.pk})
        self.assertEqual(response["message"], AUTH_REQUIRED)

    def test_owner_dispatch_still_works(self):
        consumer = self.consumer(self.owner)
        response = async_to_sync(consumer.process_message)({"method": "toggle-private-file", "pk": self.file.pk})
        self.assertEqual(response["event"], "toggle-private-file")
        self.file.refresh_from_db()
        self.assertTrue(self.file.private)

    def test_check_for_update_requires_superuser(self):
        with patch("home.consumers.version_check") as version_check:
            response = async_to_sync(self.consumer(self.owner).process_message)({"method": "check-for-update"})
            self.assertFalse(response["success"])
            version_check.assert_not_called()
            response = async_to_sync(self.consumer().process_message)({"method": "check-for-update"})
            self.assertEqual(response["message"], AUTH_REQUIRED)
            version_check.assert_not_called()
            response = async_to_sync(self.consumer(self.admin).process_message)({"method": "check-for-update"})
            self.assertEqual(response["event"], "message")
            version_check.assert_called_once()


class OwnershipTests(ConsumerTestBase):
    """Direct calls with a stubbed scope; identity comes from the scope, never the user_id argument."""

    def assert_denied(self, consumer, call, **kwargs):
        before = self.snapshot()
        response = getattr(consumer, call)(**kwargs)
        self.assertIsNotNone(response, call)
        self.assertFalse(response["success"], call)
        self.assertNotIn("password", {k for k in response if k != "message"}, call)
        self.assertEqual(self.snapshot(), before, call)

    def denied_calls(self):
        other_album = Albums.objects.create(user=self.other, name=_unique("oa"))
        return [
            ("toggle_private_file", {"pk": self.file.pk}),
            ("set_password_file", {"pk": self.file.pk, "password": WRONG_PASSWORD}),
            ("set_file_name", {"pk": self.file.pk, "name": _unique("renamed") + ".txt"}),
            ("set_album_password", {"pk": self.album.pk, "password": WRONG_PASSWORD}),
            ("set_file_description", {"pk": self.file.pk, "description": "pwned"}),
            ("set_file_albums", {"pk": self.file.pk, "albums": [other_album.pk]}),
            ("remove_file_album", {"pk": self.file.pk, "album": self.album.pk}),
            ("add_file_album", {"pk": self.file.pk, "album": other_album.pk}),
            ("add_file_tag", {"pk": self.file.pk, "tag": "pwned"}),
            ("remove_file_tag", {"pk": self.file.pk, "tag": "x"}),
            ("add_album_tag", {"pk": self.album.pk, "tag": "pwned"}),
            ("add_stream_tag", {"pk": self.stream.pk, "tag": "pwned"}),
            ("delete_files", {"pks": [[self.file.pk]]}),
            ("delete_albums", {"pks": [self.album.pk]}),
            ("private_files", {"pks": [self.file.pk], "private": True}),
            ("private_albums", {"pks": [self.album.pk], "private": True}),
            ("set_expr_files", {"pks": [self.file.pk], "expr": "1d"}),
            ("delete_streams", {"pks": [self.stream.pk]}),
            ("private_streams", {"pks": [self.stream.pk], "public": False}),
            ("paste_text", {"text_data": "hello"}),
        ]

    def test_anonymous_direct_calls_denied(self):
        consumer = self.consumer()
        for call, kwargs in self.denied_calls():
            with self.subTest(call=call):
                if call == "paste_text":
                    with patch("home.consumers.process_file") as process_file:
                        self.assert_denied(consumer, call, user_id=None, **kwargs)
                        process_file.assert_not_called()
                    continue
                self.assert_denied(consumer, call, user_id=None, **kwargs)

    def test_non_owner_direct_calls_denied(self):
        consumer = self.consumer(self.other)
        for call, kwargs in self.denied_calls():
            if call == "paste_text":
                continue
            with self.subTest(call=call):
                # a forged user_id argument must not matter
                self.assert_denied(consumer, call, user_id=self.owner.id, **kwargs)

    def test_async_stream_methods_denied_for_non_owner(self):
        before = self.snapshot()
        for user in (None, self.other):
            consumer = self.consumer(user)
            for call, kwargs in (
                ("set_stream_title", {"title": "pwned"}),
                ("set_stream_description", {"description": "pwned"}),
                ("set_stream_password", {"password": WRONG_PASSWORD}),
                ("set_stream_live_chat", {"enabled": False}),
                ("ban_chat_user", {"target": "x"}),
            ):
                with self.subTest(call=call, user=user):
                    response = async_to_sync(getattr(consumer, call))(
                        user_id=self.owner.id, name=self.stream.name, **kwargs
                    )
                    self.assertFalse(response["success"])
        self.assertEqual(self.snapshot(), before)

    def test_owner_succeeds(self):
        consumer = self.consumer(self.owner)
        response = consumer.set_password_file(user_id=self.owner.id, pk=self.file.pk, password=TEST_PASSWORD)
        self.assertEqual(response["event"], "set-password-file")
        new_name = _unique("renamed") + ".txt"
        with patch("home.consumers.file_rename", side_effect=lambda f, n: f) as rename:
            response = consumer.set_file_name(user_id=self.owner.id, pk=self.file.pk, name=new_name)
            rename.assert_called_once()
        self.assertEqual(response["event"], "set-file-name")
        response = consumer.set_file_description(user_id=self.owner.id, pk=self.file.pk, description="d")
        self.assertEqual(response["event"], "set-file-description")
        self.assertIsNone(consumer.add_file_tag(user_id=self.owner.id, pk=self.file.pk, tag="mine"))
        self.assertIsNone(consumer.remove_file_album(user_id=self.owner.id, pk=self.file.pk, album=self.album.pk))
        self.file.refresh_from_db()
        self.assertEqual(self.file.info, "d")
        self.assertFalse(self.file.albums.exists())

    def test_superuser_semantics(self):
        admin = self.consumer(self.admin)
        # owner-only methods stay owner-only
        for call, kwargs in (
            ("toggle_private_file", {"pk": self.file.pk}),
            ("set_password_file", {"pk": self.file.pk, "password": WRONG_PASSWORD}),
            ("set_file_name", {"pk": self.file.pk, "name": _unique("renamed") + ".txt"}),
        ):
            with self.subTest(call=call):
                self.assert_denied(admin, call, user_id=self.admin.id, **kwargs)
        # methods that allowed superusers still do
        response = admin.set_file_description(user_id=self.admin.id, pk=self.file.pk, description="by admin")
        self.assertEqual(response["event"], "set-file-description")
        self.assertIsNone(admin.set_album_password(user_id=self.admin.id, pk=self.album.pk, password=TEST_PASSWORD))
        self.assertIsNone(admin.add_album_tag(user_id=self.admin.id, pk=self.album.pk, tag="admin"))
        response = async_to_sync(admin.set_stream_title)(user_id=self.admin.id, name=self.stream.name, title="T2")
        self.assertIsNone(response)
        self.file.refresh_from_db()
        self.stream.refresh_from_db()
        self.assertEqual(self.file.info, "by admin")
        self.assertEqual(self.stream.title, "T2")

    def test_paste_text_ignores_non_upload_kwargs(self):
        consumer = self.consumer(self.owner)
        with patch("home.consumers.process_file") as process_file:
            consumer.paste_text(
                user_id=self.other.id,
                text_data="hello",
                name="paste.txt",
                private=True,
                strip_gps=True,
                size=1,
                mime="text/html",
                user=self.other.id,
                user_id_override=self.other.id,
                view=999,
            )
        args, kwargs = process_file.call_args
        self.assertEqual(args[0], "paste.txt")
        self.assertEqual(args[2], self.owner.id)
        self.assertEqual(kwargs, {"private": True, "strip_gps": True})

    def test_bulk_tag_add_by_non_owner_creates_no_tags(self):
        consumer = self.consumer(self.other)
        name = _unique("tag")
        self.assertIsNone(consumer.bulk_edit_file_tags(user_id=self.other.id, pks=[self.file.pk], tags=[name]))
        self.assertIsNone(consumer.bulk_edit_album_tags(user_id=self.other.id, pks=[self.album.pk], tags=[name]))
        self.assertIsNone(consumer.bulk_edit_stream_tags(user_id=self.other.id, pks=[self.stream.pk], tags=[name]))
        self.assertFalse(Tag.objects.filter(name=name).exists())
        self.file_ws.assert_not_called()
        # the owner still can
        self.consumer(self.owner).bulk_edit_file_tags(user_id=self.owner.id, pks=[self.file.pk], tags=[name])
        self.assertTrue(Tag.objects.filter(name=name).exists())


class StreamChatAccessTests(ConsumerTestBase):
    def join(self, consumer, name=None, **kwargs):
        return async_to_sync(consumer.join_stream_chat)(user_id=None, name=name or self.stream.name, **kwargs)

    def send_message(self, consumer, message="hi"):
        return async_to_sync(consumer.send_chat_message)(user_id=None, name=self.stream.name, message=message)

    def test_anonymous_public_chat(self):
        consumer = self.consumer(session=self.anon_session())
        response = self.join(consumer)
        self.assertEqual(response["event"], "chat-history")
        # anonymous chat off: may read, may not send
        self.assertEqual(self.send_message(consumer)["message"], "Anonymous chat is not enabled for this stream.")
        Stream.objects.filter(pk=self.stream.pk).update(anonymous_chat=True)
        self.assertIsNone(self.send_message(consumer, "hello there"))
        history = self.join(self.consumer(session=self.anon_session()))["messages"]
        self.assertIn("hello there", [m["message"] for m in history])
        # set_chat_name keeps working for anonymous viewers
        response = async_to_sync(consumer.set_chat_name)(user_id=None, name=self.stream.name, custom_name=_unique("n"))
        self.assertEqual(response["event"], "chat-name-set")

    def test_anonymous_without_session_key_gets_retry(self):
        response = self.join(self.consumer(session=SessionStore()))
        self.assertEqual(response["event"], "chat-retry")

    def test_anonymous_dispatch_reaches_chat(self):
        consumer = self.consumer(session=self.anon_session())
        response = async_to_sync(consumer.process_message)({"method": "join-stream-chat", "name": self.stream.name})
        self.assertEqual(response["event"], "chat-history")

    def test_private_stream_requires_login(self):
        Stream.objects.filter(pk=self.stream.pk).update(public=False, anonymous_chat=True)
        anon = self.consumer(session=self.anon_session())
        self.assertEqual(self.join(anon)["message"], CHAT_UNAVAILABLE)
        self.assertEqual(self.send_message(anon)["message"], CHAT_UNAVAILABLE)
        self.assertIsNone(anon._watch_group)
        self.assertEqual(self.join(self.consumer(self.other))["event"], "chat-history")

    def test_password_stream_grants(self):
        Stream.objects.filter(pk=self.stream.pk).update(password=TEST_PASSWORD, anonymous_chat=True)
        # no proof
        self.assertEqual(self.join(self.consumer(session=self.anon_session()))["message"], CHAT_UNAVAILABLE)
        self.assertEqual(self.join(self.consumer(self.other))["message"], CHAT_UNAVAILABLE)
        # wrong password at the live page grants nothing
        self.client.get(reverse("home:live", kwargs={"key": self.stream.name}), {"password": WRONG_PASSWORD})
        if self.client.session.session_key:
            granted = self.consumer(session=SessionStore(session_key=self.client.session.session_key))
            self.assertEqual(self.join(granted)["message"], CHAT_UNAVAILABLE)
        # correct password at the live page grants this session
        response = self.client.get(reverse("home:live", kwargs={"key": self.stream.name}), {"password": TEST_PASSWORD})
        self.assertEqual(response.status_code, 200)
        session_key = self.client.session.session_key
        granted = self.consumer(session=SessionStore(session_key=session_key))
        self.assertEqual(self.join(granted)["event"], "chat-history")
        self.assertIsNone(self.send_message(granted))
        # password change invalidates both the session grant and the cached one
        Stream.objects.filter(pk=self.stream.pk).update(password=WRONG_PASSWORD)
        self.assertEqual(self.send_message(granted)["message"], CHAT_UNAVAILABLE)
        fresh = self.consumer(session=SessionStore(session_key=session_key))
        self.assertEqual(self.join(fresh)["message"], CHAT_UNAVAILABLE)

    def test_password_stream_explicit_password(self):
        Stream.objects.filter(pk=self.stream.pk).update(password=TEST_PASSWORD, anonymous_chat=True)
        consumer = self.consumer(session=self.anon_session())
        self.assertEqual(self.join(consumer, password=WRONG_PASSWORD)["message"], CHAT_UNAVAILABLE)
        self.assertEqual(self.join(consumer, password=TEST_PASSWORD)["event"], "chat-history")
        # the grant is cached on the connection for later messages
        self.assertIsNone(self.send_message(consumer))
        # owner needs no password
        self.assertEqual(self.join(self.consumer(self.owner))["event"], "chat-history")

    @override_settings(WS_ANON_CHAT_RATE_LIMIT=3)
    def test_anonymous_ip_rate_limit(self):
        ip = _random_ip()
        for _ in range(3):
            self.assertEqual(self.join(self.consumer(session=self.anon_session(), ip=ip))["event"], "chat-history")
        response = self.join(self.consumer(session=self.anon_session(), ip=ip))
        self.assertEqual(response["message"], "Slow down. Too many messages.")
        # other clients and signed-in users are unaffected
        self.assertEqual(self.join(self.consumer(session=self.anon_session()))["event"], "chat-history")
        self.assertEqual(self.join(self.consumer(self.other, ip=ip))["event"], "chat-history")


class ChannelLayerTests(ConsumerTestBase):
    """Group membership and channel-layer delivery, run in a single event loop."""

    async def drain(self, consumer) -> list:
        layer = consumer.channel_layer
        messages = []
        while True:
            try:
                messages.append(await asyncio.wait_for(layer.receive(consumer.channel_name), 0.05))
            except asyncio.TimeoutError:
                return messages

    async def deliver(self, consumer) -> None:
        for message in await self.drain(consumer):
            handler = getattr(consumer, message["type"].replace(".", "_"))
            await handler(message)

    def test_revalidate_removes_members_after_password_change(self):
        Stream.objects.filter(pk=self.stream.pk).update(password=TEST_PASSWORD)

        async def scenario():
            viewer = self.consumer(self.other)
            owner = self.consumer(self.owner)
            joined = await viewer.join_stream_chat(name=self.stream.name, password=TEST_PASSWORD)
            self.assertEqual(joined["event"], "chat-history")
            await owner.join_stream_chat(name=self.stream.name)
            await self.drain(viewer)
            await owner.set_stream_password(user_id=self.owner.id, name=self.stream.name, password=WRONG_PASSWORD)
            await self.deliver(viewer)
            await self.deliver(owner)
            return viewer, owner

        viewer, owner = async_to_sync(scenario)()
        self.assertIsNone(viewer._watch_group)
        self.assertIsNone(viewer._stream_chat_group)
        self.assertIn(
            {"event": "chat-settings", "name": self.stream.name, "live_chat": False, "anonymous_chat": False},
            self.sent(viewer),
        )
        self.assertIsNotNone(owner._stream_chat_group)

    def test_revalidate_after_stream_made_private(self):
        async def scenario():
            anon = self.consumer(session=await database_sync_to_async(self.anon_session)())
            member = self.consumer(self.other)
            for consumer in (anon, member):
                self.assertEqual((await consumer.join_stream_chat(name=self.stream.name))["event"], "chat-history")
                await self.drain(consumer)
            owner = self.consumer(self.owner)
            await database_sync_to_async(owner.private_streams)(
                user_id=self.owner.id, pks=[self.stream.pk], public=False
            )
            await self.deliver(anon)
            await self.deliver(member)
            return anon, member

        anon, member = async_to_sync(scenario)()
        self.assertIsNone(anon._stream_chat_group)
        self.assertIsNotNone(member._stream_chat_group)

    def test_broadcast_scoping(self):
        private = Stream.objects.create(user=self.owner, name=_unique("p"), title="Secret", public=False)
        protected = Stream.objects.create(user=self.owner, name=_unique("pw"), title="T", password=TEST_PASSWORD)

        async def scenario():
            anon = self.consumer(session=await database_sync_to_async(self.anon_session)())
            member = self.consumer(self.other)
            owner = self.consumer(self.owner)
            for consumer in (anon, member, owner):
                await consumer.channel_layer.group_add("home", consumer.channel_name)
            for stream in (self.stream, private, protected):
                await owner.set_stream_title(user_id=self.owner.id, name=stream.name, title=f"new {stream.name}")
            from home.tasks import stream_status_websocket

            await database_sync_to_async(stream_status_websocket)(self.stream.name, True)
            await database_sync_to_async(stream_status_websocket)(private.name, True)
            for consumer in (anon, member, owner):
                messages = await self.drain(consumer)
                self.assertTrue(all(m["type"] == STREAM_EVENT_TYPE for m in messages))
                for message in messages:
                    await consumer.stream_event(message)
            return anon, member, owner

        anon, member, owner = async_to_sync(scenario)()
        anon_events = {(e["event"], e["name"]) for e in self.sent(anon)}
        self.assertEqual(anon_events, {("set-stream-title", self.stream.name), ("stream-status", self.stream.name)})
        member_events = {(e["event"], e["name"]) for e in self.sent(member)}
        self.assertIn(("set-stream-title", private.name), member_events)
        self.assertIn(("stream-status", private.name), member_events)
        self.assertNotIn(("set-stream-title", protected.name), member_events)
        owner_events = {(e["event"], e["name"]) for e in self.sent(owner)}
        self.assertIn(("set-stream-title", protected.name), owner_events)

    def test_watch_stream_receives_protected_events(self):
        Stream.objects.filter(pk=self.stream.pk).update(password=TEST_PASSWORD)
        self.stream.refresh_from_db()

        async def scenario():
            watcher = self.consumer(session=await database_sync_to_async(self.anon_session)())
            outsider = self.consumer(session=await database_sync_to_async(self.anon_session)())
            self.assertIsNone(await watcher.watch_stream(name=self.stream.name, password=TEST_PASSWORD))
            self.assertIsNone(await outsider.watch_stream(name=self.stream.name, password=WRONG_PASSWORD))
            for consumer in (watcher, outsider):
                await consumer.channel_layer.group_add("home", consumer.channel_name)
            owner = self.consumer(self.owner)
            await owner.set_stream_title(user_id=self.owner.id, name=self.stream.name, title="visible")
            await self.deliver(watcher)
            await self.deliver(outsider)
            return watcher, outsider

        watcher, outsider = async_to_sync(scenario)()
        self.assertEqual([e["title"] for e in self.sent(watcher)], ["visible"])
        self.assertEqual(self.sent(outsider), [])

    def test_authorize_inactive_and_user_switch(self):
        owner_token = create_api_token(self.owner)
        other_token = create_api_token(self.other)
        inactive = CustomUser.objects.create_user(username=_unique("gone"), password=TEST_PASSWORD)  # nosec
        inactive_token = create_api_token(inactive)
        inactive.is_active = False
        inactive.save()

        async def scenario():
            consumer = self.consumer()
            layer = consumer.channel_layer
            response = await database_sync_to_async(consumer.authorize)(authorization=inactive_token)
            self.assertFalse(response["success"])
            self.assertIsNone(consumer._authed_user())
            response = await database_sync_to_async(consumer.authorize)(authorization=owner_token)
            self.assertEqual(response["username"], self.owner.username)
            self.assertIn(consumer.channel_name, layer.groups.get(f"user-{self.owner.id}", {}))
            await database_sync_to_async(consumer.authorize)(authorization=other_token)
            self.assertNotIn(consumer.channel_name, layer.groups.get(f"user-{self.owner.id}", {}))
            self.assertIn(consumer.channel_name, layer.groups.get(f"user-{self.other.id}", {}))
            self.assertEqual(consumer.scope["user"].pk, self.other.pk)

        async_to_sync(scenario)()


class WebSocketHandshakeTests(ConsumerTestBase):
    def connect(self, headers):
        from djangofiles.asgi import application

        async def scenario():
            communicator = WebsocketCommunicator(application, "/ws/home/", headers=headers)
            connected, _ = await communicator.connect()
            groups = {}
            if connected:
                groups = {g: set(c) for g, c in get_channel_layer().groups.items()}
                await communicator.disconnect()
            return connected, groups

        return async_to_sync(scenario)()

    def test_foreign_origin_rejected(self):
        connected, _ = self.connect([(b"host", b"files.example.org"), (b"origin", b"https://evil.example.net")])
        self.assertFalse(connected)
        connected, _ = self.connect([(b"host", b"files.example.org"), (b"origin", b"null")])
        self.assertFalse(connected)

    def test_same_host_origin_accepted(self):
        connected, _ = self.connect([(b"host", b"files.example.org"), (b"origin", b"https://files.example.org")])
        self.assertTrue(connected)
        connected, _ = self.connect([(b"host", b"localhost:8000"), (b"origin", b"http://localhost:8000")])
        self.assertTrue(connected)

    @override_settings(CSRF_TRUSTED_ORIGINS=["https://*.trusted.example"])
    def test_trusted_and_site_url_origins_accepted(self):
        connected, _ = self.connect([(b"host", b"internal:9000"), (b"origin", b"https://app.trusted.example")])
        self.assertTrue(connected)
        # SITE_URL from test.env
        connected, _ = self.connect([(b"host", b"internal:9000"), (b"origin", b"https://example.com")])
        self.assertTrue(connected)

    def test_missing_origin_with_token_accepted(self):
        token = create_api_token(self.owner)
        connected, groups = self.connect([(b"host", b"files.example.org"), (b"authorization", token.encode())])
        self.assertTrue(connected)
        self.assertTrue(groups.get(f"user-{self.owner.id}"))

    def test_inactive_token_not_authenticated_at_connect(self):
        token = create_api_token(self.owner)
        self.owner.is_active = False
        self.owner.save()
        connected, groups = self.connect([(b"authorization", f"Bearer {token}".encode())])
        self.assertTrue(connected)
        self.assertFalse(groups.get(f"user-{self.owner.id}"))


class OriginHelperTests(SimpleTestCase):
    def test_netloc_normalization(self):
        self.assertEqual(consumers._origin_netloc("HTTPS://Example.com:443"), "example.com")
        self.assertEqual(consumers._origin_netloc("example.com:80"), "example.com")
        self.assertEqual(consumers._origin_netloc("http://[::1]:8000"), "[::1]:8000")
        self.assertEqual(consumers._origin_netloc("http://bad:port"), "")
        self.assertEqual(consumers._origin_netloc(""), "")

    def test_revalidate_event_type_handler_exists(self):
        self.assertTrue(hasattr(HomeConsumer, REVALIDATE_EVENT_TYPE.replace(".", "_")))
        self.assertTrue(hasattr(HomeConsumer, STREAM_EVENT_TYPE.replace(".", "_")))
