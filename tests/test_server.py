import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock, call, patch

from python_socks import ProxyType
from telethon.tl.types import PeerChannel, PeerUser

import server


async def items(values):
    for value in values:
        yield value


def dialog(name, username=None, *, group=False, channel=False, unread=0, mentions=0):
    entity = Obj(id=42, username=username)
    if group or channel:
        entity.title = name
    else:
        entity.first_name = name
    return Obj(name=name, entity=entity, id=-1000000000042, is_group=group,
               is_channel=channel, unread_count=unread, dialog=Obj(unread_mentions_count=mentions))


class Message(Obj):
    def __init__(self, **kwargs):
        defaults = dict(id=7, date=datetime.now(timezone.utc), text="hello", raw_text="hello",
                        media=None, out=True, views=8, sender_id=42, sender=Obj(username="alice"))
        super().__init__(**{**defaults, **kwargs})


class ToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.room = dialog("Roadmap Team", "admins", group=True, channel=True, mentions=2)
        self.news = dialog("News", "updates", channel=True, unread=1)
        self.dm = dialog("Alice", "alice")
        self.dialogs = [self.room, self.news, self.dm]
        self.messages = []
        self.client = AsyncMock(return_value=Obj(full_user=Obj(about="Bio", note=Obj(text="VIP"))))
        self.client.get_entity.return_value = self.room.entity
        self.client.iter_dialogs = Mock(side_effect=lambda: items(self.dialogs))
        self.client.iter_messages = Mock(side_effect=lambda entity, **kw: items(self.messages[:kw["limit"]]))
        self.client.send_message.return_value = Message(id=99)
        self.get_client = AsyncMock(return_value=self.client)
        for p in (patch.object(server, "get_client", self.get_client),
                  patch.object(server, "Message", Message)):
            p.start()
            self.addCleanup(p.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        env = patch.dict(os.environ, HOME=temp.name, TG_MEDIA_DIR="~/media")
        env.start()
        self.addCleanup(env.stop)

    async def dispatch(self, name, args=None):
        response = await server.call_tool(name, args)
        self.assertEqual(len(response), 1)
        self.assertIsInstance(response[0], server.TextContent)
        return json.loads(response[0].text)

    async def names(self, keyword):
        result = await server.list_dialogs_impl(keyword)
        self.assertEqual(result["count"], len(result["dialogs"]))
        return [d["name"] for d in result["dialogs"]]

    async def test_classification_and_combined_filters(self):
        result = await self.dispatch("list_dialogs")
        self.assertEqual([d["type"] for d in result["dialogs"]], ["group", "channel", "dm"])
        self.assertEqual(await self.names("channel"), ["News"])
        self.assertEqual(await self.names("dm"), ["Alice"])
        self.assertEqual(await self.names("group,channel"), ["Roadmap Team", "News"])
        for sep in (" ", "\t", "_", "-", ",", "+", "__ +,"):
            with self.subTest(sep=sep):
                self.assertEqual(await self.names(" UNREAD" + sep + "Group "), ["Roadmap Team"])

    async def test_unread_mentions_fallback_and_precedence(self):
        self.dm.unread_count = None
        self.dm.unread_mentions_count = 3
        del self.dm.dialog
        self.room.unread_mentions_count = None
        result = await server.list_dialogs_impl("unread")
        self.assertEqual([d["unread_mentions_count"] for d in result["dialogs"]], [2, 0, 3])
        self.room.unread_mentions_count = 0
        self.assertEqual(await self.names("unread_group"), [])
        self.assertEqual(await self.names("unread_dm"), ["Alice"])

    async def test_plain_keyword_uses_entire_literal(self):
        self.dialogs.extend([dialog(None, "roadmap_bot"), dialog("Group_Admin"), dialog("A+B")])
        self.assertEqual(await self.names("  RoAdMaP "), ["Roadmap Team", None])
        self.assertEqual(await self.names("admin"), ["Roadmap Team", "Group_Admin"])
        self.assertEqual(await self.names("group_admin"), ["Group_Admin"])
        self.assertEqual(await self.names("+"), ["A+B"])
        self.assertEqual(await self.names("unread news"), [])

    async def test_numeric_resolution_and_raw_retry(self):
        for raw in ("123456", "-1001234567890"):
            await server._resolve_dialog_entity(self.client, f" {raw} ")
            self.client.get_entity.assert_awaited_with(int(raw))
        self.client.iter_dialogs.assert_not_called()
        missing = ValueError("missing")
        self.client.get_entity.side_effect = missing
        self.room.name = "-1001234567890"
        self.room.entity.username = "123456"
        for key in ("-1001234567890", "123456", "42", 42):
            with self.subTest(key=key):
                self.client.get_entity.reset_mock()
                with self.assertRaises(ValueError) as caught:
                    await server._resolve_dialog_entity(self.client, key)
                self.assertIs(caught.exception, missing)
                self.client.get_entity.assert_awaited_once_with(int(key))

        self.news.id = -1001234567890
        self.dm.id = 42
        for key, expected in (("-1001234567890", self.news), (42, self.dm)):
            self.assertIs(await server._resolve_dialog_entity(self.client, key), expected.entity)

    async def test_phone_lookup_preserves_plus(self):
        phone = "+15551234567"
        self.client.get_entity.return_value = self.dm.entity
        await server.send_message_impl(phone, "hello")
        await server.get_contact_impl(phone)
        self.assertEqual(self.client.get_entity.await_args_list, [call(phone), call(phone)])
        self.room.name = phone
        self.client.get_entity.side_effect = ValueError("missing")
        with self.assertRaises(ValueError):
            await server._resolve_dialog_entity(self.client, phone)
        self.client.iter_dialogs.assert_not_called()

    async def test_operational_errors_propagate(self):
        self.client.get_entity.side_effect = ConnectionError("offline")
        for key in ("admins", "-1000000000042", 42, "+15551234567"):
            with self.assertRaisesRegex(ConnectionError, "offline"):
                await server._resolve_dialog_entity(self.client, key)
        self.client.iter_dialogs.assert_not_called()

    async def test_exact_dialog_fallback(self):
        self.client.get_entity.side_effect = ValueError("missing")
        self.dialogs = [self.room]
        for key in (" @ADMINS ", "admins", "roadMAP team", "42", "-1000000000042"):
            with self.subTest(key=key):
                self.assertIs(await server._resolve_dialog_entity(self.client, key), self.room.entity)
        for key in ("Road", "admin", ""):
            with self.assertRaisesRegex(ValueError, "missing"):
                await server._resolve_dialog_entity(self.client, key)

    async def test_title_resolution_across_tools(self):
        self.client.get_entity.side_effect = ValueError("missing")
        args = {"channel": "roadmap team"}
        entity = self.room.entity
        await self.dispatch("read_channel", args)
        self.client.iter_messages.assert_called_with(entity, limit=20)
        await self.dispatch("search_channel", dict(args, keyword="x"))
        self.client.iter_messages.assert_called_with(entity, search="x", limit=20)
        self.client.get_messages.return_value = None
        await self.dispatch("download_media", dict(args, message_id=7))
        self.client.get_messages.assert_awaited_once_with(entity, ids=7)
        await self.dispatch("mark_read", args)
        self.client.send_read_acknowledge.assert_awaited_once_with(entity, clear_mentions=True)
        await self.dispatch("send_message", dict(args, text="hello"))
        self.client.send_message.assert_awaited_once_with(
            entity, "hello", reply_to=None, parse_mode=None, link_preview=False)
        self.assertEqual(self.client.disconnect.await_count, 5)

    async def test_empty_contact_skips_client(self):
        for key in ("", "   ", "@"):
            self.assertEqual(await server.get_contact_impl(key),
                             {"error": "username must be non-empty"})
        self.get_client.assert_not_awaited()

    async def test_contact_lookup_and_details(self):
        self.client.get_entity.return_value = self.dm.entity
        for key, expected in ((42, 42), (" 123456 ", 123456), ("@alice", "alice"), ("alice", "alice")):
            result = await self.dispatch("get_contact", {"username": key})
            self.client.get_entity.assert_awaited_with(expected)
            self.assertEqual(result["bio"], "Bio")
            self.assertEqual(result["note"], "VIP")
        self.client.get_entity.return_value = self.news.entity
        self.assertIn("not a user", (await server.get_contact_impl("updates"))["error"])

    async def test_contacts_skip_groups_and_channels_before_scan_budget(self):
        self.dialogs.insert(0, dialog("VIP", group=True))
        self.dialogs.append(dialog("VIP"))
        result = await self.dispatch("list_contacts_matching", dict(
            pattern="vip", match_note=True, limit=None, dialog_scan_limit="1"))
        self.assertEqual(result["dialogs_scanned"], 1)
        self.assertEqual([c["username"] for c in result["contacts"]], ["alice"])
        self.client.assert_awaited_once()

    async def test_media_expands_both_directory_sources_and_handles_missing_date(self):
        msg = Message(media=True, photo=True)
        del msg.date
        self.client.get_messages.return_value = msg
        for out_dir, folder in ((None, "media"), ("~/custom", "custom")):
            out = self.home / folder
            self.client.download_media.return_value = out / "photo.jpg"
            result = await server.download_media_impl("admins", 7, out_dir)
            self.assertTrue(out.is_dir())
            self.client.download_media.assert_awaited_with(msg, file=str(out))
            self.assertEqual(result, dict(ok=True, message_id=7, media="photo",
                                          path=str(out / "photo.jpg"), caption="hello", date=None))

    async def test_unsupported_media(self):
        self.client.get_messages.return_value = Message(media=Obj(), text="a" * 600)
        for path in (None, ""):
            self.client.download_media.return_value = path
            result = await self.dispatch("download_media", dict(channel="admins", message_id="7"))
            self.assertEqual(result, dict(ok=False, error="message 7 media could not be downloaded",
                                          media="SimpleNamespace", text="a" * 500))

    async def test_download_failures(self):
        for msg, reason in ((None, "not found"), (Message(), "no media")):
            self.client.get_messages.return_value = msg
            result = await server.download_media_impl("admins", 7)
            self.assertFalse(result["ok"])
            self.assertIn(reason, result["error"])
        self.client.get_entity.side_effect = ValueError("missing")
        result = await server.download_media_impl("unknown", 7)
        self.assertFalse(result["ok"])
        self.assertIn("missing", result["error"])
        self.assertEqual(self.client.disconnect.await_count, 3)
        self.client.download_media.assert_not_awaited()

    async def test_invalid_message_ids(self):
        for value in (True, False, 0, -1, None, 2.5):
            result = await self.dispatch("download_media", dict(channel="admins", message_id=value))
            self.assertFalse(result["ok"])
            self.assertIn("message_id", result["error"])
        self.get_client.assert_not_awaited()

    async def test_dedupe_matches_reply_target(self):
        for msg, target in ((Message(), None), (Message(reply_to_msg_id=3), 3),
                            (Message(reply_to=Obj(reply_to_msg_id=3)), 3)):
            self.messages = [msg]
            result = await self.dispatch("send_message", dict(
                channel="admins", text="hello", reply_to=target, dedupe_window_seconds=None))
            self.assertTrue(result["deduped"])
            self.assertEqual(result["message_id"], 7)
        self.client.send_message.assert_not_awaited()

    async def test_reply_peer_and_header_dedupe(self):
        self.client.get_entity.return_value = PeerChannel(42)
        for peer, expected in ((PeerUser(42), False), (PeerChannel(43), False),
                               (PeerChannel(42), True)):
            header = Obj(reply_to_peer_id=peer, reply_to_msg_id=3)
            self.messages = [Message(reply_to=header, reply_to_msg_id=3)]
            result = await server.send_message_impl("admins", "hello", reply_to=3)
            self.assertEqual(result["deduped"], expected)
        self.messages = [Message(reply_to=Obj())]
        result = await server.send_message_impl("admins", "hello")
        self.assertFalse(result["deduped"])
        self.assertEqual(self.client.send_message.await_count, 3)

    async def test_different_reply_targets_are_sent(self):
        for old, new in ((3, 4), (None, 4), (4, None)):
            self.messages = [Message(reply_to_msg_id=old)]
            result = await server.send_message_impl("admins", "hello", reply_to=new)
            self.assertFalse(result["deduped"])
            self.client.send_message.assert_awaited_with(
                self.room.entity, "hello", reply_to=new, parse_mode=None, link_preview=False)

    async def test_dedupe_respects_direction_text_and_window(self):
        self.messages = [Message(out=False), Message(raw_text="hello "),
                         Message(date=datetime.now(timezone.utc) - timedelta(hours=1))]
        result = await server.send_message_impl("admins", "hello")
        self.assertFalse(result["deduped"])
        self.messages = [Message()]
        result = await server.send_message_impl("admins", "hello", dedupe_window_seconds=0)
        self.assertFalse(result["deduped"])
        self.client.iter_messages.assert_called_once()

    async def test_invalid_send_arguments(self):
        for target in (0, -1, True, False, "3", 2.5):
            with self.assertRaisesRegex(ValueError, "reply_to"):
                await server.send_message_impl("admins", "hello", reply_to=target)
        for text in (" ", "a" * 4097):
            with self.assertRaises(ValueError):
                await server.send_message_impl("admins", text)
        self.get_client.assert_not_awaited()

    async def test_read_pagination_and_search_fields(self):
        msg = Message(media=True, document=Obj(mime_type="video/mp4"))
        self.messages = [msg]
        result = await server.read_channel_impl("admins", limit=1)
        self.assertEqual(result["next_offset_date"], msg.date.isoformat())
        row = result["messages"][0]
        self.assertEqual(row["media"], "video")
        self.assertEqual(row["views"], 8)
        self.assertIn("message_id=7", row["media_hint"])
        result = await server.search_channel_impl("admins", "hello")
        self.assertEqual(result["messages"], [dict(id=7, date=msg.date.isoformat(), text="hello",
                                                   from_me=True, sender="alice", sender_id=42)])

    async def test_read_time_window(self):
        dt = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.messages = [Message(date=dt + timedelta(hours=1)), Message(date=dt - timedelta(hours=1))]
        for suffix in ("Z", "z", "", "+00:00"):
            stamp = "2026-01-01T00:00:00" + suffix
            result = await server.read_channel_impl("admins", since=stamp)
            self.assertEqual(result["count"], 1)
            self.client.iter_messages.assert_called_with(self.room.entity, limit=100)
            await server.read_channel_impl("admins", offset_date=stamp, since=stamp)
            self.client.iter_messages.assert_called_with(self.room.entity, limit=20, offset_date=dt)

    async def test_invalid_dates(self):
        for field in ("since", "offset_date"):
            for value in ("", "yesterday", "2026-13-01", True, 12):
                result = await self.dispatch("read_channel", {"channel": "admins", field: value})
                self.assertIn(field, result["error"])
        self.get_client.assert_not_awaited()

    async def test_limits_and_defaults(self):
        self.dialogs = [self.dm] * 120
        for value, expected in ((None, 20), ("5", 5), (0, 1), (-2, 1), (200, 100)):
            await self.dispatch("read_channel", dict(channel="admins", limit=value))
            self.client.iter_messages.assert_called_with(self.room.entity, limit=expected)
            result = await self.dispatch("list_contacts_matching", dict(
                pattern="ali", limit=value, dialog_scan_limit=None))
            self.assertEqual(result["count"], 30 if value is None else expected)
        for value, expected in ((None, 50), ("2", 2), (110, 110)):
            result = await self.dispatch("list_dialogs", {"limit": value})
            self.assertEqual(result["count"], expected)
            await self.dispatch("search_channel", dict(channel="admins", keyword="x", limit=value))
            self.client.iter_messages.assert_called_with(
                self.room.entity, search="x", limit=20 if value is None else expected)

    async def test_dispatch_validation(self):
        for tool, args, field in (
            ("list_dialogs", {}, "limit"),
            ("search_channel", dict(channel="x", keyword="a"), "limit"),
            ("list_contacts_matching", dict(pattern="x"), "dialog_scan_limit"),
            ("read_channel", dict(channel="x"), "limit"),
            ("list_contacts_matching", dict(pattern="x"), "limit"),
            ("send_message", dict(channel="x", text="a"), "dedupe_window_seconds"),
        ):
            invalid = [True, False, 2.5, "abc"]
            if tool in ("list_dialogs", "search_channel") or field == "dialog_scan_limit":
                invalid.extend([0, -1])
            for value in invalid:
                with self.subTest(tool=tool, field=field, value=value):
                    result = await self.dispatch(tool, {**args, field: value})
                    self.assertIn(field, result["error"])
        self.assertIn("Unknown tool", (await self.dispatch("unknown"))["error"])
        self.assertIn("channel", (await self.dispatch("read_channel"))["error"])
        self.get_client.assert_not_awaited()

    async def test_join_invite_and_public_link(self):
        self.client.return_value = Obj(chats=[self.room.entity])
        result = await self.dispatch("join_chat", {"target": "https://t.me/+Ab_9"})
        self.assertEqual(result["chat_id"], 42)
        self.assertEqual(self.client.await_args.args[0].hash, "Ab_9")
        self.client.side_effect = server.UserAlreadyParticipantError(request=None)
        result = await self.dispatch("join_chat", {"target": "t.me/admins/"})
        self.assertTrue(result["already_joined"])
        self.client.get_entity.assert_awaited_once_with("admins")


class HelperTests(unittest.TestCase):
    def test_invite_hash(self):
        for prefix in ("https://t.me/+", "t.me/joinchat/", "http://t.me/joinchat/"):
            self.assertEqual(server._telegram_invite_hash(prefix + "Ab_4-c?x"), "Ab_4-c")
        for target in ("@alice", "https://t.me/alice", "t.me/+", ""):
            self.assertIsNone(server._telegram_invite_hash(target))

    def test_proxy_settings(self):
        for url, expected in (
            ("", None),
            ("http://local", (ProxyType.HTTP, "local", 80)),
            ("socks4://local", (ProxyType.SOCKS4, "local", 1080)),
            ("socks5://localhost:9999", (ProxyType.SOCKS5, "localhost", 9999)),
        ):
            with patch.object(server, "TG_PROXY_URL", url):
                self.assertEqual(server._telethon_proxy(), expected)
        for url in ("http://u:p@local", "socks5://", "ftp://local"):
            with patch.object(server, "TG_PROXY_URL", url), self.assertRaises(RuntimeError):
                server._telethon_proxy()

    def test_sweep_removes_only_old_orphans_and_their_journals(self):
        def probe(pid, signal):
            self.assertEqual(signal, 0)
            if pid == 11:
                raise ProcessLookupError
            if pid == 12:
                raise PermissionError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stale = {"tg_session_mcp_11_ab.session", "tg_session_mcp_11_ab.session-journal"}
            keep = {"tg_session_mcp_12_ab.session", "tg_session_mcp_13_ab.session",
                    "tg_session_mcp_14_ab.session", "tg_session_mcp_11_invalid.session",
                    "tg_session.session"}
            for name in stale | keep:
                path = root / name
                path.touch()
                os.utime(path, (1, 1))
            fresh = root / "tg_session_mcp_11_cd.session"
            fresh.touch()
            with (patch.object(server, "TG_READER_DIR", root),
                  patch.object(os, "getpid", return_value=14),
                  patch.object(os, "kill", side_effect=probe) as kill):
                self.assertEqual(server._sweep_stale_session_copies(), 2)
                self.assertEqual(kill.call_count, 3)
            self.assertEqual({p.name for p in root.iterdir()}, keep | {fresh.name})
