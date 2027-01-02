"""Tests de Streamlink Chat (chat/) : analyse des protocoles et connexions complètes contre de faux serveurs locaux.

Aucun accès à Internet : Twitch (IRC sur WebSocket), Kick (Centrifugo) et Steam (HTTP) sont imités ici.

Tests of Streamlink Chat (chat/): protocol parsing and full connections against local fake servers.

No Internet access: Twitch (IRC over WebSocket), Kick (Centrifugo) and Steam (HTTP) are imitated here.
"""
import base64
import hashlib
import http.server
import json
import os
import queue
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from chat import auth, badges, common, config, emotes, instance, kick, steam, twitch, ws  # noqa: E402


# ---------------------
# Faux serveur WebSocket
# Fake WebSocket server
# ---------------------
class FakeWSServer:
    """Serveur WebSocket minimal : handler(conn) reçoit un objet avec send(text), recv() -> texte ou None.

    Minimal WebSocket server: handler(conn) receives an object with send(text), recv() -> text or None."""

    def __init__(self, handler):
        self.handler = handler
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self.headers = []
        threading.Thread(target=self._accept, daemon=True).start()

    @property
    def url(self):
        return f"ws://127.0.0.1:{self.port}/chat"

    def _accept(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def _serve(self, c):
        data = b""
        while b"\r\n\r\n" not in data:
            data += c.recv(4096)
        head = data.decode()
        self.headers.append(head)
        key = next(line.split(":", 1)[1].strip() for line in head.split("\r\n")
                   if line.lower().startswith("sec-websocket-key"))
        accept = base64.b64encode(hashlib.sha1((key + ws.GUID).encode()).digest()).decode()
        c.sendall(f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                  f"Sec-WebSocket-Accept: {accept}\r\n\r\n".encode())
        conn = _ServerConn(c)
        try:
            self.handler(conn)
        except (OSError, ConnectionError):
            pass
        finally:
            c.close()

    def close(self):
        self.sock.close()


class _ServerConn:
    def __init__(self, sock):
        self.sock, self.buf = sock, b""

    def _exact(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send(self, text, opcode=1, fin=True):
        payload = text.encode() if isinstance(text, str) else text
        n = len(payload)
        head = bytes([(0x80 if fin else 0) | opcode])
        if n < 126:
            head += bytes([n])
        elif n < 65536:
            head += bytes([126]) + struct.pack("!H", n)
        else:
            head += bytes([127]) + struct.pack("!Q", n)
        self.sock.sendall(head + payload)

    def recv(self):
        while True:
            b1, b2 = self._exact(2)
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack("!H", self._exact(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", self._exact(8))[0]
            assert b2 & 0x80, "un client WebSocket doit masquer ses trames"
            mask = self._exact(4)
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(self._exact(n)))
            op = b1 & 0x0F
            if op == 0x8:
                return None
            if op == 0xA:
                self.pongs = getattr(self, "pongs", 0) + 1
                continue
            return payload.decode()


def collect(q, kind, n=1, timeout=5):
    out, deadline = [], time.time() + timeout
    while len(out) < n and time.time() < deadline:
        try:
            ev = q.get(timeout=0.1)
        except queue.Empty:
            continue
        if ev[0] == kind:
            out.append(ev)
    return out


# ---------------------
# WebSocket
# ---------------------
class TestWebSocket(unittest.TestCase):
    def test_roundtrip_fragments_ping_close(self):
        def handler(c):
            msg = c.recv()
            c.send(b"", opcode=0x9)                     # ping : le client doit répondre seul
                                                        # ping: the client must answer by itself
            c.send("éch", opcode=1, fin=False)            # message fragmenté
                                                          # fragmented message
            c.send("o:" + msg, opcode=0, fin=True)
            c.send("x" * 70000)                          # longueur sur 8 octets
                                                         # length on 8 bytes
            time.sleep(0.2)
            c.send(struct.pack("!H", 1000) + b"bye", opcode=0x8)
            c.recv()  # attend la fermeture du client (sinon Windows peut couper la connexion avant)
                      # waits for the client to close (otherwise Windows may cut the connection first)
        srv = FakeWSServer(handler)
        client = ws.WebSocket(srv.url).connect()
        client.send("bonjour")
        self.assertEqual(client.recv(), "écho:bonjour")
        self.assertEqual(len(client.recv()), 70000)
        with self.assertRaises(ws.ConnectionClosed) as cm:
            client.recv()
        self.assertEqual(cm.exception.code, 1000)
        srv.close()

    def test_timeout_mid_frame_keeps_stream_intact(self):
        def handler(c):
            frame = bytes([0x81, 5]) + b"hello"
            c.sock.sendall(frame[:3])          # trame coupée en deux, avec une pause
                                               # frame cut in two, with a pause
            time.sleep(0.6)
            c.sock.sendall(frame[3:])
            c.send("next")
            c.recv()
        srv = FakeWSServer(handler)
        client = ws.WebSocket(srv.url).connect()
        client.settimeout(0.2)
        got, deadline = [], time.time() + 5
        while len(got) < 2 and time.time() < deadline:
            try:
                got.append(client.recv())
            except socket.timeout:
                continue
        self.assertEqual(got, ["hello", "next"])
        client.close()
        srv.close()

    def test_origin_header(self):
        srv = FakeWSServer(lambda c: c.recv())
        ws.WebSocket(srv.url, origin="https://kick.com").connect().close()
        time.sleep(0.1)
        self.assertIn("Origin: https://kick.com", srv.headers[0])
        srv.close()

    def test_bad_handshake(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        port = sock.getsockname()[1]

        def serve():
            c, _ = sock.accept()
            c.recv(4096)
            c.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
            c.close()
        threading.Thread(target=serve, daemon=True).start()
        with self.assertRaises(ws.WebSocketError):
            ws.WebSocket(f"ws://127.0.0.1:{port}/").connect()
        sock.close()


# ---------------------
# Twitch
# ---------------------
class TestTwitchParsing(unittest.TestCase):
    def test_parse_line(self):
        tags, prefix, cmd, params = twitch.parse_line(
            "@badges=moderator/1,subscriber/24;color=#FF0000;display-name=Foo;emotes=25:6-10;id=abc;"
            "system-msg=a\\sb\\:c :foo!foo@foo.tmi.twitch.tv PRIVMSG #chan :hello Kappa :)")
        self.assertEqual(cmd, "PRIVMSG")
        self.assertEqual(params, ["#chan", "hello Kappa :)"])
        self.assertEqual(prefix.split("!")[0], "foo")
        self.assertEqual(tags["system-msg"], "a b;c")
        self.assertEqual(tags["display-name"], "Foo")
        self.assertEqual(twitch.parse_line("PING :tmi.twitch.tv")[2:], ("PING", ["tmi.twitch.tv"]))

    def test_badges(self):
        self.assertEqual(twitch.parse_badges("broadcaster/1,subscriber/3012,unknown/1"),
                         [("broadcaster", "Streamer"), ("subscriber", "Sub 12")])
        self.assertEqual(twitch.parse_badges(""), [])

    def test_emote_fragments(self):
        frags = twitch.emote_fragments("Kappa hi Kappa @bob www.x.com KEKW", "25:0-4,9-13",
                                       {"KEKW": "https://k/1x.png"})
        kinds = [f[0] for f in frags]
        self.assertEqual(kinds, ["emote", "text", "emote", "text", "mention", "text", "link", "text", "emote"])
        self.assertIn("/25/default/dark/1.0", frags[0][2])
        self.assertEqual(frags[-1], ("emote", "KEKW", "https://k/1x.png"))

    def test_emote_positions_with_emoji(self):
        frags = twitch.emote_fragments("🔥 Kappa", "25:2-6")
        self.assertEqual(frags[-1][1], "Kappa")

    def test_reply_prefix_removed(self):
        c = twitch.TwitchConnection(lambda e: None)
        tags = {"display-name": "Ann", "reply-parent-display-name": "Bob", "emotes": "25:5-9"}
        msg = c._privmsg(tags, "ann", "chan", "@Bob Kappa yes")
        self.assertEqual(msg.reply_to, "Bob")
        self.assertEqual(msg.text, "Kappa yes")
        self.assertEqual(msg.fragments[0][:2], ("emote", "Kappa"))

    def test_action_and_first(self):
        c = twitch.TwitchConnection(lambda e: None)
        msg = c._privmsg({"first-msg": "1", "tmi-sent-ts": "1700000000000"}, "x", "c", "\x01ACTION dances\x01")
        self.assertEqual((msg.kind, msg.text, msg.first, msg.ts), ("action", "dances", True, 1700000000.0))

    def test_full_session_against_fake_server(self):
        received = []

        def handler(c):
            while True:
                line = c.recv()
                if line is None:
                    return
                received.append(line)
                if line.startswith("JOIN"):
                    c.send(":tmi.twitch.tv 001 justinfan :Welcome\r\n"
                           "@room-id=1234 :tmi.twitch.tv ROOMSTATE #eslcs\r\n"
                           "@badges=moderator/1;color=#00FF00;display-name=Mod;id=m1;emotes= "
                           ":mod!mod@mod.tmi.twitch.tv PRIVMSG #eslcs :salut @someone\r\n"
                           "@target-msg-id=m1 :tmi.twitch.tv CLEARMSG #eslcs :salut\r\n"
                           ":tmi.twitch.tv CLEARCHAT #eslcs :baduser\r\n"
                           "PING :tmi.twitch.tv")
        srv = FakeWSServer(handler)
        q = queue.Queue()
        conn = twitch.TwitchConnection(q.put)
        conn.url = srv.url
        conn.channels.add("eslcs")
        conn.start()
        msgs = collect(q, "message")
        self.assertEqual(msgs[0][1].display_name, "Mod")
        self.assertEqual(msgs[0][1].badges, [("moderator", "Mod")])
        self.assertEqual(collect(q, "delete")[0][3], "m1")
        self.assertEqual(collect(q, "clear_user")[0][3], "baduser")
        time.sleep(0.3)
        self.assertTrue(any(r.startswith("PONG") for r in received))
        self.assertTrue(any(r.startswith("NICK justinfan") for r in received))
        self.assertIn("CAP REQ :twitch.tv/tags twitch.tv/commands", received)
        self.assertFalse(conn.can_send)  # anonyme
                                         # anonymous
        conn.stop()
        srv.close()

    def test_authenticated_send_echo(self):
        received = []

        def handler(c):
            while True:
                line = c.recv()
                if line is None:
                    return
                received.append(line)
                if line.startswith("NICK"):
                    c.send(":tmi.twitch.tv 001 chris :Welcome")
                if line.startswith("JOIN"):
                    c.send("@color=#1E90FF;display-name=Chris :tmi.twitch.tv USERSTATE #eslcs")
        srv = FakeWSServer(handler)
        q = queue.Queue()
        conn = twitch.TwitchConnection(q.put, login="Chris", token="tok")
        conn.url = srv.url
        conn.start()
        deadline = time.time() + 5
        while not conn.can_send and time.time() < deadline:
            time.sleep(0.05)
        conn.join("eslcs")
        time.sleep(0.3)
        echo = conn.send_message("eslcs", "hello Kappa")
        self.assertEqual((echo.display_name, echo.color, echo.own), ("Chris", "#1E90FF", True))
        self.assertIsNone(conn.send_message("eslcs", "/ban someone"))
        time.sleep(0.3)
        self.assertIn("PASS oauth:tok", received)
        self.assertIn("PRIVMSG #eslcs :hello Kappa", received)
        conn.stop()
        srv.close()


# ---------------------
# Kick
# ---------------------
CHAT_EVENT = {"id": "k1", "chatroom_id": 668, "content": "hi [emote:37226:KEKW] there", "type": "message",
              "sender": {"id": 5, "username": "Foo", "slug": "foo",
                         "identity": {"color": "#FF9D00", "badges": [{"type": "moderator", "text": "Moderator"},
                                                                     {"type": "subscriber", "count": 3}]}}}


class TestKick(unittest.TestCase):
    def test_find_endpoints_and_token(self):
        data = {"data": {"endpoints": [{"provider": "pusher", "app_key": "abc", "cluster": "us2"},
                                       {"provider": "centrifugo", "mode": "websocket", "endpoint": "wss://x"}]}}
        eps = kick.find_endpoints(data)
        self.assertEqual([e["provider"] for e in eps], ["centrifugo", "pusher"])
        self.assertEqual(kick.find_token({"data": {"token": "jwt"}}), "jwt")
        self.assertIsNone(kick.find_token({"data": {}}))

    def test_endpoint_address_in_credentials(self):
        """Réponse réelle de Kick (janvier 2027) : l'adresse est dans « credentials ».

        Kick's real response (January 2027): the address is in "credentials"."""
        def reply(url):
            return {"data": {"connections": [{"credentials": {"url": url}, "provider": "centrifugo"}], "mode": "x"},
                    "message": "success"}
        ch = kick.KickChannel(lambda e: None, "xqc")
        ch.info = {"channel_id": 1}
        fallback = {"provider": "centrifugo", "endpoint": kick.DEFAULT_CENTRIFUGO}
        with mock.patch.object(kick, "http", return_value=reply("wss://new.example/ws")):
            self.assertEqual(ch._negotiate(), [{"url": "wss://new.example/ws", "provider": "centrifugo"}, fallback])
        with mock.patch.object(kick, "http", return_value=reply(kick.DEFAULT_CENTRIFUGO)):
            self.assertEqual(ch._negotiate(), [{"url": kick.DEFAULT_CENTRIFUGO, "provider": "centrifugo"}])

    def test_chat_message(self):
        ch = kick.KickChannel(lambda e: None, "xqc")
        msg = ch.chat_message(CHAT_EVENT)
        self.assertEqual(msg.text, "hi KEKW there")
        self.assertEqual(msg.badges, [("moderator", "Mod"), ("subscriber", "Sub 3")])
        self.assertEqual(msg.fragments[1], ("emote", "KEKW", "https://files.kick.com/emotes/37226/fullsize"))

    def test_publication_string_and_object(self):
        q = queue.Queue()
        ch = kick.KickChannel(q.put, "xqc")
        ch._publication({"event": "App\\Events\\ChatMessageEvent", "data": json.dumps(CHAT_EVENT)})
        ch._publication(json.dumps({"event": "App\\Events\\MessageDeletedEvent", "data": {"message": {"id": "k1"}}}))
        ch._publication({"event": "App\\Events\\UserBannedEvent", "data": {"user": {"username": "Bad"}}})
        kinds = [q.get_nowait()[0] for _ in range(3)]
        self.assertEqual(kinds, ["message", "delete", "clear_user"])

    def test_centrifugo_session_against_fake_server(self):
        frames = []

        def handler(c):
            while True:
                text = c.recv()
                if text is None:
                    return
                for line in text.split("\n"):
                    obj = json.loads(line)
                    frames.append(obj)
                    if "connect" in obj:
                        c.send(json.dumps({"id": obj["id"], "connect": {"client": "c1", "ping": 25, "pong": True}}))
                    elif "subscribe" in obj:
                        c.send(json.dumps({"id": obj["id"], "subscribe": {}}))
                        if obj["subscribe"]["channel"].startswith("chatrooms."):
                            pub = {"push": {"channel": obj["subscribe"]["channel"], "pub": {"data": {
                                "event": "App\\Events\\ChatMessageEvent", "data": CHAT_EVENT}}}}
                            c.send("{}\n" + json.dumps(pub))
                    elif obj == {}:
                        frames.append("pong")
        srv = FakeWSServer(handler)
        q = queue.Queue()
        ch = kick.KickChannel(q.put, "xqc")
        ch.info = {"channel_id": 1, "chatroom_id": 668, "user_id": 5, "name": "xQc"}
        posts = []

        def fake(url, data=None, **kw):
            posts.append((url, data))
            if "chat/connection" in url:
                return {"data": {"provider": "centrifugo", "endpoint": srv.url}}
            return {"data": {"token": "jwt-token"}}
        with mock.patch.object(kick, "http", side_effect=fake):
            threading.Thread(target=ch.run_once, daemon=True).start()
            msgs = collect(q, "message")
        self.assertEqual(msgs[0][1].display_name, "Foo")
        time.sleep(0.2)
        connect = next(f for f in frames if isinstance(f, dict) and "connect" in f)
        self.assertEqual(connect["connect"], {"name": "js", "token": "jwt-token"})
        # Formats de kick.com depuis octobre 2026 / kick.com's formats since October 2026
        self.assertEqual(posts[0][1], {"client": {"id": ch.client_id, "type": "web"}, "capabilities": {
            "accepted_providers": [{"provider": "centrifugo"}, {"provider": "pusher"}]}})
        self.assertEqual(posts[1], (kick.AUTH_URL, {"client_id": ch.client_id}))
        subs = [f["subscribe"]["channel"] for f in frames if isinstance(f, dict) and "subscribe" in f]
        self.assertEqual(subs, ["chatrooms.668.v2", "channel.1"])
        self.assertIn("pong", frames)
        self.assertTrue(any("Origin: https://kick.com" in h for h in srv.headers))
        ch.stop()
        srv.close()

    def test_old_body_format_is_tried_after_a_400(self):
        calls = []

        def fake(url, data=None, **kw):
            calls.append(data)
            if "client_id" in data:
                raise common.HttpError(400, "Bad Request")
            return {"data": {"token": "jwt"}}
        with mock.patch.object(kick, "http", side_effect=fake):
            self.assertEqual(kick._post_first(kick.AUTH_URL, kick.token_bodies("u1")), {"data": {"token": "jwt"}})
        self.assertEqual(calls, kick.token_bodies("u1"))
        with mock.patch.object(kick, "http", side_effect=common.HttpError(403)) as h:
            with self.assertRaises(common.HttpError):
                kick._post_first(kick.AUTH_URL, kick.token_bodies("u1"))
        self.assertEqual(h.call_count, 1)  # un 403 n'est pas un problème de format / a 403 is not a format issue

    def test_negotiation_failure_falls_back_to_centrifugo_only(self):
        ch = kick.KickChannel(lambda e: None, "xqc")
        ch.info = {"channel_id": 1}
        with mock.patch.object(kick, "http", side_effect=common.HttpError(400)):
            self.assertEqual(ch._negotiate(), [{"provider": "centrifugo", "endpoint": kick.DEFAULT_CENTRIFUGO}])

    def test_guest_token_is_refreshed_before_it_expires(self):
        frames = []

        def handler(c):
            while True:
                text = c.recv()
                if text is None:
                    return
                obj = json.loads(text)
                frames.append(obj)
                if "connect" in obj:
                    c.send(json.dumps({"id": obj["id"], "connect": {"client": "c1", "ping": 25, "expires": True,
                                                                     "ttl": 1}}))
                elif "subscribe" in obj:
                    c.send(json.dumps({"id": obj["id"], "subscribe": {}}))
                elif "refresh" in obj:
                    c.send(json.dumps({"id": obj["id"], "refresh": {"expires": True, "ttl": 2700}}))
        srv = FakeWSServer(handler)
        q = queue.Queue()
        ch = kick.KickChannel(q.put, "xqc")
        ch.info = {"channel_id": 1, "chatroom_id": 668, "user_id": 5, "name": "xQc"}
        tokens = iter(["t1", "t2", "t3"])
        with mock.patch.object(kick, "http", side_effect=lambda url, **kw: (
                {"data": {"provider": "centrifugo", "endpoint": srv.url}} if "chat/connection" in url
                else {"data": {"token": next(tokens)}})):
            threading.Thread(target=ch.run_once, daemon=True).start()
            deadline = time.time() + 5
            while time.time() < deadline and not any("refresh" in f for f in frames):
                time.sleep(0.1)
            time.sleep(0.3)
        ch.stop()
        srv.close()
        refreshes = [f["refresh"]["token"] for f in frames if "refresh" in f]
        self.assertEqual(refreshes, ["t2"])  # une fois, puis la réponse repousse au prochain délai
                                              # once, then the reply pushes back to the next delay

    def test_resolve_channel(self):
        payload = {"id": 1, "user_id": 5, "slug": "xqc", "user": {"username": "xQc"}, "chatroom": {"id": 668},
                   "livestream": {"id": 9}}
        with mock.patch.object(kick, "http", return_value=payload):
            info = kick.resolve_channel("xQc")
        self.assertEqual((info["chatroom_id"], info["name"], info["live"]), (668, "xQc", True))
        with mock.patch.object(kick, "http", side_effect=common.HttpError(403)):
            with self.assertRaises(kick.KickError) as cm:
                kick.resolve_channel("xqc")
        self.assertEqual(str(cm.exception), "blocked")

    def test_send_uses_official_api(self):
        mgr = kick.KickManager(lambda e: None, token="tok")
        ch = kick.KickChannel(lambda e: None, "xqc")
        ch.info = {"user_id": "5"}
        mgr.channels["xqc"] = ch
        calls = []
        mgr.send_message("xqc", "salut", http_func=lambda url, **kw: calls.append((url, kw)))
        url, kw = calls[0]
        self.assertEqual(url, kick.SEND_URL)
        self.assertEqual(kw["data"], {"broadcaster_user_id": 5, "content": "salut", "type": "user"})
        self.assertEqual(kw["headers"]["Authorization"], "Bearer tok")


# ---------------------
# Steam
# ---------------------
class TestSteam(unittest.TestCase):
    def test_find_steamid(self):
        page = '<div id="webui_config" data-broadcast="{&quot;steamid&quot;:&quot;76561198000000001&quot;}"></div>'
        self.assertEqual(steam.find_steamid(page), "76561198000000001")
        self.assertIsNone(steam.find_steamid("<html></html>"))

    def test_fragments_and_url(self):
        frags = steam.steam_fragments("gg :steamhappy: ok")
        self.assertEqual(frags[1][:2], ("emote", "steamhappy"))
        self.assertEqual(steam.chat_url("https://h/c?chat_id=%llu&start=%u", 42, 7), "https://h/c?chat_id=42&start=7")

    def test_poll_against_local_server(self):
        state = {"calls": 0}

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                p = self.path
                if p.startswith("/watch"):
                    body, extra = b"<html></html>", [("Set-Cookie", "sessionid=abc; Path=/")]
                elif p.startswith("/mpd"):
                    assert "sessionid=abc" in p
                    body, extra = json.dumps({"success": "ready", "broadcastid": "99", "title": "T"}).encode(), []
                elif p.startswith("/chatinfo"):
                    tpl = f"http://127.0.0.1:{self.server.server_port}/msgs?chat_id=%llu&start=%u"
                    body, extra = json.dumps({"success": 1, "chat_id": "5", "view_url_template": tpl}).encode(), []
                else:
                    state["calls"] += 1
                    body = json.dumps({"messages": [{"type": "chatmessage", "steamid": "1", "persona_name": "Gabe",
                                                     "msg": "hello :steamhappy:"}], "next_request": 10,
                                       "sleep": 2}).encode()
                    extra = []
                self.send_response(200)
                for k, v in extra:
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_port}"
        q = queue.Queue()
        with mock.patch.multiple(steam, WATCH_URL=base + "/watch/{steamid}", MPD_URL=base + "/mpd",
                                 CHATINFO_URL=base + "/chatinfo"):
            ch = steam.SteamChannel(q.put, "76561198000000001").start()
            msgs = collect(q, "message")
            ch.stop()
        srv.shutdown()
        self.assertEqual(msgs[0][1].display_name, "Gabe")
        self.assertEqual(msgs[0][1].fragments[-1][:2], ("emote", "steamhappy"))


# ---------------------
# Commun, réglages, emotes, comptes
# Common, settings, emotes, accounts
# ---------------------
@unittest.skipIf(os.name == "nt", "simulation de macOS : pas sous Windows")
class TestMacApp(unittest.TestCase):
    """Application macOS (.app) simulée : données dans ~/Library/Application Support, jamais dans le bundle ;
    PATH complété pour Homebrew ; langue de Réglages Système.

    Simulated macOS application (.app): data in ~/Library/Application Support, never in the bundle;
    PATH completed for Homebrew; language from System Settings."""

    def test_bundle(self):
        import subprocess
        root = Path(tempfile.mkdtemp())
        exe = root / "Applications" / "Streamlink Chat.app" / "Contents" / "MacOS" / "Streamlink Chat"
        exe.parent.mkdir(parents=True)
        exe.write_text("")
        code = ("import os, sys; sys.platform = 'darwin'; sys.frozen = True; sys.executable = sys.argv[1]; "
                "from chat import core; "
                "print(core.MAC_APP, core.PORTABLE, core.DATA_ROOT, '/opt/homebrew/bin' in os.environ['PATH'], sep='|')")
        env = {k: v for k, v in os.environ.items() if k not in ("APPIMAGE", "XDG_CONFIG_HOME")}
        env["HOME"] = str(root / "home")
        out = subprocess.run([sys.executable, "-c", code, str(exe)], cwd=ROOT, env=env, capture_output=True,
                             text=True, check=True).stdout.strip().split("|")
        self.assertEqual(out[:2], ["True", "False"])
        self.assertEqual(Path(out[2]), root / "home" / "Library" / "Application Support" / "Streamlink Chat")
        self.assertEqual(out[3], "True")

    def test_language(self):
        from chat import core
        with mock.patch.object(core.subprocess, "run", return_value=mock.Mock(stdout='(\n    "de-DE"\n)\n')):
            self.assertEqual(core._macos_language(), "de")
        with mock.patch.object(core.subprocess, "run", side_effect=OSError):
            self.assertEqual(core._macos_language(), "")


class TestSystemInstall(unittest.TestCase):
    """Paquet .deb ou .rpm : le dossier de l'appli (/opt) porte .system-install ; les données vont dans ~/.config,
    même si le dossier est modifiable (lancé par root).

    .deb or .rpm package: the app folder (/opt) carries .system-install; the data goes to ~/.config,
    even if the folder is writable (started by root)."""

    def where(self, marker):
        import shutil
        import subprocess
        root = Path(tempfile.mkdtemp())
        app = root / "opt" / "app"
        shutil.copytree(ROOT / "chat", app / "chat", ignore=shutil.ignore_patterns("__pycache__"))
        if marker:
            (app / ".system-install").write_text("streamlink-chat 0.3.2", encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k != "APPIMAGE"}
        env["XDG_CONFIG_HOME"] = env["APPDATA"] = str(root / "config")
        code = "from chat import core; print(core.SYSTEM_INSTALL, core.PORTABLE, core.DATA_ROOT, sep='|')"
        out = subprocess.run([sys.executable, "-c", code], cwd=app, env=env, capture_output=True, text=True,
                             check=True).stdout.strip().split("|")
        return out, app, root

    def test_package_keeps_data_in_the_user_folder(self):
        (system, portable, data), app, root = self.where(marker=True)
        self.assertEqual((system, portable), ("True", "False"))
        # resolve() : chemins courts de Windows (RUNNER~1) / Windows short paths (RUNNER~1)
        self.assertTrue(Path(data).resolve().is_relative_to((root / "config").resolve()))

    def test_folder_without_marker_stays_portable(self):
        (system, portable, data), app, root = self.where(marker=False)
        self.assertEqual((system, portable), ("False", "True"))
        self.assertEqual(Path(data).resolve(), app.resolve())


class TestCommon(unittest.TestCase):
    def test_failures_in_a_row(self):
        conn = common.Connection(lambda ev: None)
        for _ in range(conn.CHANGED_AFTER - 1):
            conn._count_failure(OSError("reset"), 1)
        self.assertFalse(conn.maybe_changed)
        conn._count_failure(OSError("reset"), 1)
        self.assertTrue(conn.maybe_changed)
        conn._count_failure(Exception("offline"), 1)   # chaîne hors ligne : la plateforme répond
        self.assertEqual(conn.failures, 0)              # channel offline: the platform answers
        for _ in range(conn.CHANGED_AFTER):
            conn._count_failure(OSError("reset"), 1)
        conn._count_failure(OSError("reset"), 120)      # après une longue connexion, on repart de 1
        self.assertEqual(conn.failures, 1)              # after a long connection, start again from 1

    def test_kick_and_steam_report_maybe_changed(self):
        events = []
        k = kick.KickChannel(events.append, "xqc")
        k.on_retry(4)
        k.failures = k.CHANGED_AFTER
        k.on_retry(8)
        self.assertEqual([e[4] for e in events if e[0] == "status"], ["4", "maybe_changed"])
        s = steam.SteamChannel(events.append, "valve")
        s.failures = s.CHANGED_AFTER
        s.on_retry(30)
        self.assertEqual(events[-1][3:], ("reconnecting", "maybe_changed"))

    def test_split_words(self):
        frags = common.split_words("a https://t.co/x, @Bob Pog", {"Pog": "u"})
        self.assertEqual([f[0] for f in frags], ["text", "link", "text", "mention", "text", "emote"])

    def test_mentions(self):
        frags = common.split_words("hey @Chris! ça va")
        self.assertTrue(common.mentions(frags, ["chris"]))
        self.assertTrue(common.mentions(common.split_words("chris tu es là"), ["Chris"]))
        self.assertFalse(common.mentions(common.split_words("christophe"), ["chris"]))
        self.assertTrue(common.mentions(common.split_words("finale ce soir"), [], ["finale"]))

    def test_readable_color(self):
        dark_bg, light_bg = "#1C1D21", "#FFFFFF"
        for color in ("#0000FF", "#000000", "#2E2E8A"):
            self.assertGreaterEqual(common.contrast(common.readable_color(color, dark_bg), dark_bg), 4.0)
        self.assertGreaterEqual(common.contrast(common.readable_color("#FFFF00", light_bg), light_bg), 4.0)
        self.assertIsNone(common.readable_color("", dark_bg))
        self.assertIn(common.default_color("someone"), common.DEFAULT_COLORS)


class TestConfig(unittest.TestCase):
    def test_detect_platform(self):
        d = config.detect_platform
        self.assertEqual(d("https://kick.com/xqc"), "kick")
        self.assertEqual(d("twitch.tv/eslcs"), "twitch")
        self.assertEqual(d("steam:dota2"), "steamtv")
        self.assertIsNone(d("eslcs"))          # simple nom : la plateforme choisie ne change pas
                                               # plain name: the selected platform stays
        self.assertIsNone(d("example.com/x"))
        self.assertIsNone(d(""))

    def test_parse_target(self):
        p = config.parse_target
        self.assertEqual(p("https://www.twitch.tv/ESLCS"), ("twitch", "eslcs"))
        self.assertEqual(p("twitch.tv/popout/eslcs/chat?popout="), ("twitch", "eslcs"))
        self.assertEqual(p("kick.com/xqc"), ("kick", "xqc"))
        self.assertEqual(p("https://steam.tv/dota2"), ("steamtv", "dota2"))
        self.assertEqual(p("https://steamcommunity.com/broadcast/watch/76561198000000001"),
                         ("steamtv", "76561198000000001"))
        self.assertEqual(p("kick:Trainwreckstv"), ("kick", "trainwreckstv"))
        self.assertEqual(p("eslcs", "kick"), ("kick", "eslcs"))
        self.assertEqual(p("#shroud"), ("twitch", "shroud"))
        self.assertIsNone(p("https://youtube.com/watch?v=x"))
        self.assertIsNone(p("twitch.tv/directory"))
        self.assertIsNone(p("bad name!"))
        self.assertIsNone(p(""))

    def test_load_sanitizes(self):
        d = Path(tempfile.mkdtemp())
        f = d / "chat.json"
        f.write_text(json.dumps({"tabs": [{"platform": "twitch", "channel": "a"}, {"platform": "x", "channel": "b"},
                                          "junk"], "font_size": 99, "accounts": {"twitch": "bad"}}), encoding="utf-8")
        with mock.patch.object(config, "CONFIG_FILE", f):
            cfg = config.load()
        self.assertEqual(cfg["tabs"], [{"platform": "twitch", "channel": "a"}])
        self.assertEqual(cfg["font_size"], 14)
        self.assertEqual(cfg["accounts"]["twitch"], {})

    def test_link_host_and_trusted(self):
        self.assertEqual(config.link_host("https://www.Example.com/a?b=1"), "example.com")
        self.assertEqual(config.link_host("http://clips.twitch.tv/x"), "clips.twitch.tv")
        self.assertEqual(config.link_host("https://xn--pple-43d.com/"), "xn--pple-43d.com")
        self.assertEqual(config.link_host("not a link"), "")
        self.assertEqual(config.link_host("https://localhost/"), "")
        self.assertTrue(config.link_trusted("clips.twitch.tv"))
        self.assertTrue(config.link_trusted("kick.com"))
        self.assertFalse(config.link_trusted("twitch.tv.evil.example"))
        self.assertFalse(config.link_trusted("eviltwitch.tv"))
        self.assertTrue(config.link_trusted("img.example.org", ["example.org"]))
        self.assertFalse(config.link_trusted("", ["example.org"]))

    def test_load_trusted_links(self):
        d = Path(tempfile.mkdtemp())
        f = d / "chat.json"
        f.write_text(json.dumps({"trusted_links": ["Example.com", "www.example.com", 3, "", "bad host"],
                                 "link_confirm": "yes"}), encoding="utf-8")
        with mock.patch.object(config, "CONFIG_FILE", f):
            cfg = config.load()
        self.assertEqual(cfg["trusted_links"], ["example.com"])
        self.assertIs(cfg["link_confirm"], True)


class TestEmotes(unittest.TestCase):
    def test_providers(self):
        self.assertEqual(emotes.bttv_list([{"id": "a", "code": "catJAM", "imageType": "gif"},
                                           {"id": "b", "code": "OMEGALUL", "imageType": "png"}]),
                         {"catJAM": "https://cdn.betterttv.net/emote/a/1x.gif",
                          "OMEGALUL": "https://cdn.betterttv.net/emote/b/1x.png"})
        self.assertEqual(emotes.ffz_sets({"3": {"emoticons": [{"name": "LUL", "urls": {"1": "//cdn.ffz/1"}}]}}),
                         {"LUL": "https://cdn.ffz/1"})
        stv = [{"name": "peepoHey", "data": {"host": {"url": "//cdn.7tv.app/emote/x",
                                                      "files": [{"name": "1x.webp"}, {"name": "1x.png"}]}}},
               {"name": "webpOnly", "data": {"host": {"url": "//cdn", "files": [{"name": "1x.webp"}]}}}]
        self.assertEqual(emotes.stv_list(stv), {"peepoHey": "https://cdn.7tv.app/emote/x/1x.png"})

    def test_fetch_tolerates_errors(self):
        def get(url, **kw):
            if "betterttv" in url:
                raise OSError("down")
            if "frankerfacez" in url:
                return {"default_sets": [3], "sets": {"3": {"emoticons": [{"name": "LUL", "urls": {"1": "u"}}]},
                                                      "4": {"emoticons": [{"name": "X", "urls": {"1": "v"}}]}}}
            return {"emotes": []}
        self.assertEqual(emotes.fetch_global(("bttv", "ffz", "7tv"), get=get), {"LUL": "u"})

    def test_image_kind_and_loader_cache(self):
        png = badges.badge_png("vip", 8)
        self.assertEqual(emotes.image_kind(png), "png")
        self.assertIsNone(emotes.image_kind(b"RIFF....WEBP"))
        d = Path(tempfile.mkdtemp())
        calls = []

        def get(url, **kw):
            calls.append(url)
            return png
        loader = emotes.ImageLoader(d, get=get)
        done = queue.Queue()
        loader.request("https://e/1", lambda u, data: done.put(data))
        self.assertEqual(done.get(timeout=5), png)
        loader.request("https://e/1", lambda u, data: done.put(data))
        self.assertEqual(done.get(timeout=5), png)
        self.assertEqual(len(calls), 1)  # deuxième fois : cache disque
                                         # second time: disk cache
        loader.shutdown()


class TestBadges(unittest.TestCase):
    def test_png(self):
        data = badges.badge_png("moderator", 18)
        self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(struct.unpack(">II", data[16:24]), (18, 18))


class TestAuth(unittest.TestCase):
    def test_builtin_twitch_client_id(self):
        """L'application Twitch de Streamlink Chat est livrée (client public : un identifiant, pas de secret).

        Streamlink Chat's Twitch application is shipped (public client: an identifier, no secret)."""
        import re
        self.assertRegex(auth.TWITCH_CLIENT_ID, re.compile(r"^[a-z0-9]{30}$"))

    def test_pkce(self):
        verifier, challenge = auth.pkce_pair()
        expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        self.assertEqual(challenge, expected)
        url = auth.kick_authorize_url("cid", challenge, "st")
        self.assertIn("code_challenge_method=S256", url)
        self.assertIn("redirect_uri=http%3A%2F%2Flocalhost%3A48125%2Fcallback", url)

    def test_twitch_device_poll(self):
        answers = [common.HttpError(400, '{"message":"authorization_pending"}'),
                   {"access_token": "at", "refresh_token": "rt"}, {"login": "chris", "user_id": "1"}]

        def post(url, **kw):
            a = answers.pop(0)
            if isinstance(a, Exception):
                raise a
            return a
        result = auth.twitch_device_poll("cid", {"device_code": "d", "interval": 1}, threading.Event(), post=post,
                                         sleep=lambda s: None)
        self.assertEqual(result, {"access_token": "at", "refresh_token": "rt", "login": "chris", "user_id": "1"})

    def test_local_redirect_server(self):
        cancel = threading.Event()
        port = _free_port()
        box = {}
        t = threading.Thread(target=lambda: box.update(code=auth.wait_for_code("st", cancel, port=port, timeout=5)))
        t.start()
        time.sleep(0.3)
        import urllib.request
        urllib.request.urlopen(f"http://127.0.0.1:{port}/callback?code=abc&state=st", timeout=5).read()
        t.join(5)
        self.assertEqual(box["code"], "abc")

    def test_local_redirect_port_busy(self):
        # Port déjà pris : erreur claire « port » (et non une exception réseau brute).
        # Port already used: a clear "port" error (not a raw network exception).
        busy = socket.socket()
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        try:
            with self.assertRaises(auth.AuthError) as cm:
                auth.wait_for_code("st", threading.Event(), port=busy.getsockname()[1], timeout=1)
            self.assertEqual(str(cm.exception), "port")
        finally:
            busy.close()


class TestInstance(unittest.TestCase):
    def test_forward(self):
        port = _free_port()
        got = queue.Queue()
        srv = instance.serve(got.put, port=port)
        self.assertTrue(instance.forward([("twitch", "eslcs")], port=port))
        self.assertEqual(got.get(timeout=3), [("twitch", "eslcs")])
        instance.stop(srv)
        time.sleep(0.1)
        self.assertFalse(instance.forward([], port=port))


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


if __name__ == "__main__":
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    unittest.main()


class TestLiveCheck(unittest.TestCase):
    """Lecture des événements par packaging/live_check.py (la vérification quotidienne contre les vrais services).

    Event reading by packaging/live_check.py (the daily check against the real services)."""

    @classmethod
    def setUpClass(cls):
        import importlib.util
        spec = importlib.util.spec_from_file_location("live_check", ROOT / "packaging" / "live_check.py")
        cls.lc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.lc)

    def events(self, *evs):
        q = queue.Queue()
        for ev in evs:
            q.put(ev)
        return q

    def test_connected_with_message(self):
        msg = common.ChatMessage("kick", "xqc", text="hi")
        q = self.events(("status", "kick", "xqc", "connecting", ""), ("status", "kick", "xqc", "connected", "ro"),
                        ("message", msg))
        self.assertEqual(self.lc._watch(q, "xqc", True, time.time() + 5), (True, 1, ""))

    def test_offline_answer_without_message(self):
        q = self.events(("status", "steamtv", "esl", "error", "offline"))
        self.assertEqual(self.lc._watch(q, "esl", False, time.time() + 5), (False, 0, "offline"))

    def test_silence_times_out(self):
        q = self.events(("status", "kick", "xqc", "connected", "ro"))
        with mock.patch.object(self.lc, "MESSAGE_TIMEOUT", 1):
            ok, n, _ = self.lc._watch(q, "xqc", True, time.time() + 5)
        self.assertEqual((ok, n), (True, 0))

    def test_summary_and_exit_code(self):
        out = Path(tempfile.mkdtemp()) / "s.md"
        checks = {"twitch": lambda ch: (True, "ok"), "kick": lambda ch: (False, "down"),
                  "steamtv": lambda ch: (ch == "dota2", "x")}
        with mock.patch.dict(self.lc.CHECKS, checks), mock.patch("builtins.print"), \
                mock.patch.object(self.lc, "kick_channels", return_value=["a", "b"]), \
                mock.patch.object(self.lc, "diagnose_kick", return_value="diag"):
            code = self.lc.main(["--summary", str(out)])
        text = out.read_text(encoding="utf-8")
        self.assertEqual(code, 1)
        self.assertIn("| twitch | OK |", text)
        self.assertIn("| kick | échec |", text)
        self.assertIn("| steamtv | OK |", text)

    def kick_exit_code(self, results):
        answers = iter(results)
        with mock.patch.dict(self.lc.CHECKS, {"kick": lambda ch: (next(answers), "x")}), \
                mock.patch("builtins.print"), mock.patch.object(self.lc, "diagnose_kick", return_value="diag"), \
                mock.patch.object(self.lc, "kick_channels", return_value=["a", "b"]):
            return self.lc.main(["--platform", "kick"])

    def test_silent_offline_channels_are_not_an_outage(self):
        self.assertEqual(self.kick_exit_code([None, None]), 0)
        self.assertEqual(self.kick_exit_code([None, True]), 0)
        self.assertEqual(self.kick_exit_code([None, False]), 1)
        self.assertEqual(self.kick_exit_code([False, False]), 1)

    def test_check_kick_silence_depends_on_live(self):
        for watched, live, expected in (((True, 1, ""), False, True), ((True, 0, ""), True, False),
                                        ((True, 0, ""), False, None), ((False, 0, "blocked"), False, False)):
            conn = mock.Mock(info={"live": live})
            conn.start.return_value = conn
            with mock.patch.object(self.lc.kick, "KickChannel", return_value=conn), \
                    mock.patch.object(self.lc, "_watch", return_value=watched):
                self.assertIs(self.lc.check_kick("a")[0], expected)

    def test_kick_channels_live_first_then_known(self):
        def live(slug, viewers):
            return {"viewer_count": viewers, "channel": {"slug": slug}}
        data = {"data": {"livestreams": [live("small", 5), live("Big", 900), live("mid", 50)]}}
        with mock.patch.object(self.lc, "http", return_value=data):
            self.assertEqual(self.lc.kick_channels(), ["big", "mid", "small"])
        with mock.patch.object(self.lc, "http", side_effect=[common.HttpError(403), data]), \
                mock.patch("builtins.print"):
            self.assertEqual(self.lc.kick_channels(), ["big", "mid", "small"])
        with mock.patch.object(self.lc, "http", side_effect=common.HttpError(403)), mock.patch("builtins.print"):
            self.assertEqual(self.lc.kick_channels(), self.lc.CHANNELS["kick"])
