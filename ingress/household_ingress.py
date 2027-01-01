#!/usr/bin/env python3
"""Household ingress: checks the sender of an Assist message and calls the household Hermes API server.

Stdlib only. Config comes from the environment:
  ASSIST_KEY, API_SERVER_KEY, HERMES_URL, MEMBERS_FILE, BIND (comma list), PORT
  DELEGATE_KEY (optional; enables /v1/delegate)
  ADMIN_IDS (comma list of Home Assistant user ids that may use admin rights) and ROLE_FILE (default
  /run/household-role/role.json): without both, nobody is admin
  CHAT_KEYS (optional; "member id:key" pairs, comma list; enables /v1/chat): the key alone says who is speaking
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import http.client
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

log = logging.getLogger("household_ingress")

MAX_TEXT = 20000
MAX_IMAGES = 3
MAX_IMAGE_B64 = 6_000_000
MAX_ASSIST_BODY = MAX_IMAGES * MAX_IMAGE_B64 + MAX_TEXT * 4 + 4000
TOO_MANY_IMAGES = f"Höchstens {MAX_IMAGES} Fotos pro Frage."
ASSIST_TIMEOUT = 170
DELEGATE_TIMEOUT = 20 * 60
CHAT_TIMEOUT = 540     # with ROLE_MARGIN this stays under GUARD_MAX_TTL
CHAT_WAIT = 300        # a chat turn can wait for the other member: the page says so meanwhile
CHAT_PAGE = 50
SOCKET_TIMEOUT = 30    # a client that stops reading or sending must not hold a thread, least of all the admin lock
STOP_QUARANTINE_S = 120  # Hermes reports a stopped turn while a tool it abandoned may still be running
MAX_IMAGES_TOTAL = 9_500_000  # Hermes refuses a request body above 10,000,000 bytes
# a failed call to Hermes, a cut-off answer included
HERMES_ERRORS = (urllib.error.URLError, OSError, http.client.HTTPException, ValueError, KeyError, IndexError)
REFUSAL = "This assistant only answers Leon and Alina."
UNREACHABLE = "Sorry, I could not reach the household assistant right now. Please try again in a minute."


TZ_NAME = "Europe/Berlin"
ADMIN_WAIT = 10        # seconds an admin request waits for other requests to finish before it runs as a member
MEMBER_WAIT = 25       # seconds any other request waits for an admin request to finish
GUARD_MAX_TTL = 590     # ha-guard treats a role file that expires more than 600 s ahead as invalid (member)
ROLE_MARGIN = 30       # the role file outlives the request timeout by this much
QUARANTINE_S = 900     # after a request ends without a reply, Hermes may still be running it: no admin until this passes
BUSY = "The household assistant is busy with another request. Please try again in a minute."
ADMIN_LINE = "[Access: admin. Leon's own admin rights are on for this message only.]\n"
NO_ADMIN_LINE = ("[Access: standard. Admin rights are not available for this message because another request was "
                 "running or has not finished cleanly. If the task needs them, tell Leon to ask again in a few minutes.]\n")


def time_line(now: datetime | None = None) -> str:
    """The api_server path gives the model no clock, so every forwarded message carries one."""
    try:
        local = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo(TZ_NAME))
        return f"[Current time: {local:%A %Y-%m-%d %H:%M} {local.tzname()} ({TZ_NAME})]"
    except Exception:  # no tzdata on the host: say so rather than guess Berlin
        utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        return f"[Current time: {utc:%A %Y-%m-%d %H:%M} UTC]"


def session_id(user_id: str, conversation_id: str) -> str:
    return "assist-" + hashlib.sha256(f"{user_id}:{conversation_id}".encode()).hexdigest()[:24]


class Flight:
    """Which requests are in flight. The guard sees one role file, so an admin request must run alone: it waits for
    the others to finish, and while it runs every other request (members, delegation) waits for it."""

    def __init__(self, clock=time.monotonic) -> None:
        self._cv = threading.Condition()
        self._active = 0
        self._admin = False
        self._clock = clock
        self._tainted_until = 0.0

    def taint(self, seconds: float = QUARANTINE_S) -> None:
        """A request ended without a reply (timeout, error): Hermes may keep running it, and the guard cannot tell
        its tool calls from a later request's. No admin rights until the quarantine passes."""
        with self._cv:
            self._tainted_until = max(self._tainted_until, self._clock() + seconds)

    def enter(self, want_admin: bool, admin_wait: float = ADMIN_WAIT, member_wait: float = MEMBER_WAIT) -> str | None:
        """Returns "admin", "member", or None (busy: an admin request did not finish within member_wait)."""
        with self._cv:
            if want_admin and self._clock() >= self._tainted_until:
                self._cv.wait_for(lambda: self._active == 0 and not self._admin, admin_wait)
                if self._active == 0 and not self._admin and self._clock() >= self._tainted_until:
                    self._admin = True
                    self._active = 1
                    return "admin"
            if not self._cv.wait_for(lambda: not self._admin, member_wait):
                return None
            self._active += 1
            return "member"

    def leave(self, role: str) -> None:
        with self._cv:
            if role == "admin":
                self._admin = False
            self._active -= 1
            self._cv.notify_all()


class RoleFile:
    """The role of the request in flight, for ha-guard. Written atomically, removed when the request ends."""

    def __init__(self, path: str | None) -> None:
        self.path = path

    def set_admin(self, ttl: float) -> None:
        d = os.path.dirname(self.path)
        tmp = os.path.join(d, f".role.{os.getpid()}.{threading.get_ident()}.tmp")
        with open(tmp, "w") as f:
            json.dump({"role": "admin", "expires": time.time() + ttl}, f)
        os.chmod(tmp, 0o644)
        os.replace(tmp, self.path)

    def clear(self) -> None:
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass


@contextmanager
def admitted(cfg: dict, want_admin: bool, seconds: float, admin_wait: float = ADMIN_WAIT, member_wait: float = MEMBER_WAIT):
    """Holds a place in the flight for one request. Yields its role ("admin", "member", or None when busy)."""
    flight, roles = cfg["flight"], cfg["roles"]
    held = role = flight.enter(want_admin, admin_wait, member_wait)
    if held is None:
        yield None
        return
    try:
        if held == "admin":
            try:
                roles.set_admin(min(seconds + ROLE_MARGIN, GUARD_MAX_TTL))
            except OSError:
                log.exception("role file not writable; running as member")
                role = "member"
        yield role
    finally:
        if held == "admin":
            roles.clear()
        flight.leave(held)  # what was entered, not what it became: leaving as "member" would keep the admin lock for good


def access_line(role: str, want_admin: bool) -> str:
    return ADMIN_LINE if role == "admin" else NO_ADMIN_LINE if want_admin else ""


class Members:
    """members.json maps Home Assistant user id -> name; reloaded when the file's mtime changes."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._mtime = None
        self._data: dict[str, str] = {}
        self._lock = threading.Lock()

    def get(self, user_id: str | None) -> str | None:
        if not user_id:
            return None
        with self._lock:
            try:
                mtime = os.stat(self.path).st_mtime_ns
                if mtime != self._mtime:
                    with open(self.path) as f:
                        self._data = {str(k): str(v) for k, v in json.load(f).items()}
                    self._mtime = mtime
            except (OSError, ValueError):
                self._data, self._mtime = {}, None
            return self._data.get(user_id)


def _call_hermes(cfg: dict, content: str | list, sid: str, timeout: float) -> str:
    body = json.dumps({"model": "household", "messages": [{"role": "user", "content": content}], "stream": False}).encode()
    req = urllib.request.Request(
        cfg["hermes_url"].rstrip("/") + "/v1/chat/completions", data=body, method="POST",
        headers={"Authorization": f"Bearer {cfg['api_key']}", "Content-Type": "application/json",
                 "X-Hermes-Session-Id": sid, "X-Hermes-Session-Key": "household"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)["choices"][0]["message"]["content"] or ""


def _key_ok(header: str, key: str) -> bool:
    return bool(key) and hmac.compare_digest(header.encode(), f"Bearer {key}".encode())


def _image_parts(images) -> tuple[list[dict], list[str]] | tuple[int, str]:
    """Validated image_url parts and file names, or (status, message) when the list is refused."""
    if not isinstance(images, list):
        return 400, "Bad request."
    if len(images) > MAX_IMAGES:
        return 413, TOO_MANY_IMAGES
    parts, names, total = [], [], 0
    for im in images:
        name, data = (im.get("name"), im.get("data")) if isinstance(im, dict) else (None, None)
        if not isinstance(name, str) or len(name) > 200 or not isinstance(data, str):
            return 400, "Bad request."
        if len(data) > MAX_IMAGE_B64:
            return 413, "That photo is too large."
        total += len(data)
        if total > MAX_IMAGES_TOTAL:
            return 413, "Those photos are too large together."
        try:
            raw = base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError):
            return 400, "Bad request."
        mime = "image/jpeg" if raw.startswith(b"\xff\xd8\xff") else "image/png" if raw.startswith(b"\x89PNG") else None
        if not mime:
            return 400, "Bad request."
        parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}})
        names.append(re.sub(r"[\x00-\x1f\x7f\u2028\u2029\[\]]", " ", name))  # a name stands inside the trusted head
    return parts, names


_TAGS = r"\[(?:Household member|Current time|Access|Reply format|Photos attached): "
_FORGED = re.compile(rf"^(?=[^\S\n]*{_TAGS})", re.M)


def message_content(head: str, text: str, parts: list[dict], names: list[str]) -> str | list:
    text = _FORGED.sub("> ", text)  # a member's own line must not read like one of ours
    if not parts:
        return head + text
    return [{"type": "text", "text": f"{head}[Photos attached: {', '.join(names)}]\n{text}"}, *parts]


def handle_assist(cfg: dict, body: dict) -> tuple[int, dict, str]:
    """Returns (status, json, who) for POST /v1/assist."""
    text = body.get("text")
    if not isinstance(text, str) or not text.strip():
        return 400, {"reply": "I did not get a message."}, "bad"
    if len(text) > MAX_TEXT:
        return 413, {"reply": "That message is too long."}, "bad"
    name = cfg["members"].get(body.get("user_id"))
    if not name:
        return 403, {"reply": REFUSAL}, "refused"
    parts, names = [], []
    if body.get("images"):
        checked = _image_parts(body["images"])
        if isinstance(checked[0], int):
            return checked[0], {"reply": checked[1]}, "bad"
        parts, names = checked
    sid = session_id(body["user_id"], str(body.get("conversation_id") or "default"))
    head = f"[Household member: {name}]\n{time_line()}\n"
    want_admin = body["user_id"] in cfg["admin_ids"] and cfg["roles"].path is not None
    with admitted(cfg, want_admin, ASSIST_TIMEOUT) as role:
        if role is None:
            return 503, {"reply": BUSY}, name
        content = message_content(head + access_line(role, want_admin), text, parts, names)
        try:
            reply = _call_hermes(cfg, content, sid, ASSIST_TIMEOUT)
        except HERMES_ERRORS:
            cfg["flight"].taint()
            return 502, {"reply": UNREACHABLE}, name
        return 200, {"reply": reply}, f"{name}{' admin' if role == 'admin' else ''}"


def handle_delegate(cfg: dict, body: dict) -> tuple[int, dict, str]:
    card, title = str(body.get("card_id") or ""), str(body.get("title") or "")
    if not card or not title:
        return 400, {"status": "blocked", "text": "card_id and title are required"}, "bad"
    head = f"[Delegated task from Leon's personal assistant, card {card}]\n{time_line()}\n"
    # Cards come from Leon's personal assistant, which only Leon reaches, so they carry his admin rights.
    want_admin = cfg["roles"].path is not None
    wait, seconds = cfg.get("delegate_wait", DELEGATE_TIMEOUT), cfg.get("delegate_timeout", DELEGATE_TIMEOUT)
    with admitted(cfg, want_admin, seconds, wait, wait) as role:
        if role is None:
            return 503, {"status": "blocked", "text": BUSY}, "delegate"
        content = f"{head}{access_line(role, want_admin)}{title}\n\n{body.get('body') or ''}"
        try:
            reply = _call_hermes(cfg, content, f"card-{card}", seconds)
        except HERMES_ERRORS:
            cfg["flight"].taint()
            return 502, {"status": "blocked", "text": "household assistant unreachable"}, "delegate"
    first = reply.lstrip().split("\n", 1)[0]
    status = "blocked" if first.startswith("BLOCKED:") else "done"
    return 200, {"status": status, "text": reply}, "delegate"


# ---- the page chat: one lasting chat per member, streamed ----

PAGE_LINE = "[Reply format: shown as text on a page. Lists, headings and tables are fine.]\n"
_HEAD = re.compile(rf"\A(?:{_TAGS}[^\n]*\]\n)+")


def chat_session(member_id: str) -> str:
    """The member's one chat. Built from the member id here, so no caller can name another chat."""
    return "chat-" + hashlib.sha256(member_id.encode()).hexdigest()[:24]


def parse_chat_keys(raw: str) -> dict[str, str]:
    """"id:key,id:key" -> {key: member id}. A weak or shared key would let one member speak as another: refuse to start."""
    keys: dict[str, str] = {}
    for pair in filter(None, (p.strip() for p in raw.split(","))):
        member, _, key = pair.partition(":")
        if not member or len(key) < 32 or key in keys:
            raise ValueError("CHAT_KEYS: every entry needs a member id and its own key of 32 characters or more")
        keys[key] = member
    return keys


def chat_member(cfg: dict, header: str) -> tuple[str, str] | None:
    """(member id, name) of the key's owner."""
    found = None
    for key, member in cfg["chat_keys"].items():
        if _key_ok(header, key):
            found = member
    name = cfg["members"].get(found)
    return (found, name) if name else None


class Chats:
    """The chat turns in flight: one per member, with Hermes' run id once it is known."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._runs: dict[str, str] = {}
        self._stopped: set[str] = set()
        self._sent: set[str] = set()  # the stop is on its way to Hermes or there

    def begin(self, member: str) -> bool:
        with self._lock:
            if member in self._runs:
                return False
            self._runs[member] = ""
            return True

    def running(self, member: str, run_id: str) -> None:
        with self._lock:
            self._runs[member] = run_id

    def end(self, member: str) -> None:
        with self._lock:
            self._runs.pop(member, None)
            self._stopped.discard(member)
            self._sent.discard(member)

    def stop(self, member: str) -> str | None:
        """Marks the member's turn as stopped and returns its run (see run)."""
        with self._lock:
            if member in self._runs:
                self._stopped.add(member)
            return self._runs.get(member)

    def stopped(self, member: str) -> bool:
        with self._lock:
            return member in self._stopped

    def claim_stop(self, member: str) -> str:
        """The run a stop still has to reach, or "". The caller alone sends it (see send_stop)."""
        with self._lock:
            run = self._runs.get(member, "") if member in self._stopped - self._sent else ""
            if run:
                self._sent.add(member)
            return run

    def unsent(self, member: str) -> None:
        with self._lock:
            self._sent.discard(member)

    def run(self, member: str) -> str | None:
        """None: nothing runs. "": waiting for its turn."""
        with self._lock:
            return self._runs.get(member)


def _hermes(cfg: dict, method: str, path: str, body: dict | None = None, timeout: float = 15):
    req = urllib.request.Request(
        cfg["hermes_url"].rstrip("/") + path, method=method, data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {cfg['api_key']}", "Content-Type": "application/json",
                 "X-Hermes-Session-Key": "household"})
    return urllib.request.urlopen(req, timeout=timeout)


def _text_of(content) -> tuple[str, int]:
    """(text, number of photos) of a stored message."""
    if isinstance(content, list):
        parts = [p for p in content if isinstance(p, dict)]
        return "\n".join(p.get("text") or "" for p in parts if p.get("type") == "text"), sum("image" in str(p.get("type")) for p in parts)
    return content or "", 0


def chat_history(cfg: dict, member: str, cursor: str = "") -> dict:
    query = {"limit": CHAT_PAGE, "order": "latest", "include_compacted": "true"} | ({"before_cursor": cursor} if cursor else {})
    try:
        with _hermes(cfg, "GET", f"/api/sessions/{chat_session(member)}/messages?{urllib.parse.urlencode(query)}") as r:
            page = json.load(r)
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        page = {"data": []}  # nobody has written yet
    out = []
    for m in page["data"]:
        text, photos = _text_of(m.get("content"))
        if m.get("role") not in ("user", "assistant") or m.get("display_kind") == "hidden" or not (text or photos):
            continue
        if m["role"] == "user":
            text = _HEAD.sub("", text)
        out.append({"id": m["id"], "role": m["role"], "text": text, "photos": photos, "at": m.get("timestamp")})
    return {"messages": out, "older": (page.get("pagination") or {}).get("next_cursor"), "busy": cfg["chats"].run(member) is not None}


def _sse(stream):
    """(event, data) pairs of a server-sent event stream; keepalive comments come as (None, None)."""
    name = None
    for raw in stream:
        line = raw.decode("utf-8").rstrip("\r\n")
        if line.startswith("event: "):
            name = line[7:]
        elif line.startswith("data: "):
            yield name, json.loads(line[6:])
        elif line.startswith(":"):
            yield None, None


def chat_turn(cfg: dict, member: str, name: str, text: str, parts: list[dict], names: list[str], emit) -> str:
    """Runs one turn and passes it on through emit(event, data). The caller holds the member's place in cfg["chats"].
    emit never raises: when the page goes away the turn still runs to its end and stands in the history."""
    want_admin = member in cfg["admin_ids"] and cfg["roles"].path is not None
    seconds, wait = cfg.get("chat_timeout", CHAT_TIMEOUT), cfg.get("chat_wait", CHAT_WAIT)
    emit("waiting", {})
    with admitted(cfg, want_admin, seconds, member_wait=wait) as role:
        if role is None:
            emit("error", {"text": BUSY})
            return "busy"
        if cfg["chats"].stopped(member):
            emit("done", {"text": "", "stopped": True})
            return "stopped"
        head = f"[Household member: {name}]\n{time_line()}\n{access_line(role, want_admin)}{PAGE_LINE}"
        sid, deadline, finished = chat_session(member), time.monotonic() + seconds, False
        try:
            try:
                _hermes(cfg, "POST", "/api/sessions", {"id": sid}).close()
            except urllib.error.HTTPError as e:
                if e.code != 409:  # 409: the chat exists already
                    raise
            with _hermes(cfg, "POST", f"/api/sessions/{sid}/chat/stream", {"message": message_content(head, text, parts, names)},
                         timeout=60) as r:  # Hermes sends a keepalive at least every 30 s
                for event, data in _sse(r):
                    if time.monotonic() > deadline:
                        stop_turn(cfg, member)
                        raise TimeoutError("the turn took too long")
                    if event == "run.started":
                        cfg["chats"].running(member, data["run_id"])
                        emit("started", {})
                    elif event == "assistant.delta":
                        emit("text", {"delta": data["delta"]})
                    elif event in ("tool.started", "tool.completed", "tool.failed"):
                        emit("tool", {"name": data.get("tool_name"), "state": event[5:]})
                    elif event == "assistant.completed":
                        if data.get("interrupted"):
                            cfg["flight"].taint(STOP_QUARANTINE_S)
                        emit("done", {"text": data.get("content") or "", "stopped": bool(data.get("interrupted"))})
                    elif event == "error":
                        emit("error", {"text": UNREACHABLE})
                    elif event == "done":
                        finished = True
                    if not finished and (run := cfg["chats"].claim_stop(member)):
                        try:
                            send_stop(cfg, member, run)  # pressed before Hermes was ready for it
                        except HERMES_ERRORS:  # the answer goes on; the next event tries again
                            log.exception("stop not delivered")
            if not finished:
                raise OSError("Hermes closed the stream early")
        except Exception as e:  # whatever broke, Hermes may still be running the turn
            log.exception("chat turn failed")
            refused = not cfg["chats"].run(member) and isinstance(e, urllib.error.HTTPError) and 400 <= e.code < 500
            if not refused:
                cfg["flight"].taint()
            emit("error", {"text": UNREACHABLE})
            return "failed"
        return role


def stop_turn(cfg: dict, member: str) -> bool:
    """Stops the member's own turn, waiting or running. False: there is none."""
    run = cfg["chats"].stop(member)
    if run is None:
        return False
    if claimed := cfg["chats"].claim_stop(member):
        send_stop(cfg, member, claimed)
    return True


def send_stop(cfg: dict, member: str, run: str) -> None:
    try:
        _hermes(cfg, "POST", f"/v1/runs/{run}/stop", {}).close()
    except HERMES_ERRORS as e:
        cfg["chats"].unsent(member)  # the turn sends it again
        if not (isinstance(e, urllib.error.HTTPError) and e.code == 409):  # 409 run_not_active: agent not there yet
            raise


# path -> (config key holding the bearer key, handler). Adding an endpoint is one entry.
ROUTES = {
    "/v1/assist": ("assist_key", handle_assist),
    "/v1/delegate": ("delegate_key", handle_delegate),
}


def make_handler(cfg: dict):
    class Handler(BaseHTTPRequestHandler):
        timeout = cfg.get("socket_timeout", SOCKET_TIMEOUT)

        def log_message(self, *a):  # silence default access log
            pass

        def _send(self, code: int, obj: dict) -> None:
            data = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            path, _, query = self.path.partition("?")
            if path == "/health":
                self._send(200, {"ok": True})
            elif path == "/v1/chat/messages":
                who = chat_member(cfg, self.headers.get("Authorization", ""))
                if not who:
                    return self._send(401, {"ok": False})
                try:
                    self._send(200, {"me": who[1], **chat_history(cfg, who[0], urllib.parse.parse_qs(query).get("before", [""])[0])})
                except HERMES_ERRORS:
                    log.exception("chat history failed")
                    self._send(502, {"error": UNREACHABLE})
            else:
                self._send(404, {"ok": False})

        def _chat(self) -> None:
            """POST /v1/chat {text, images?} answers with an event stream; POST /v1/chat/stop ends the member's own turn."""
            t0 = time.time()
            who = chat_member(cfg, self.headers.get("Authorization", ""))
            if not who:
                return self._send(401, {"ok": False})
            member, name = who
            if self.path == "/v1/chat/stop":
                try:
                    return self._send(200, {"stopped": stop_turn(cfg, member)})
                except HERMES_ERRORS:
                    return self._send(502, {"error": UNREACHABLE})
            try:
                n = int(self.headers.get("Content-Length", "0"))
                if n < 0:
                    raise ValueError
                if n > MAX_ASSIST_BODY:
                    return self._send(413, {"error": "That message is too long."})
                body = json.loads(self.rfile.read(n) or b"{}")
                text = body["text"]
                images = body.get("images") or []
            except (ValueError, KeyError, TypeError, AttributeError):
                return self._send(400, {"error": "Bad request."})
            if not isinstance(text, str) or not (text.strip() or images):
                return self._send(400, {"error": "I did not get a message."})
            if len(text) > MAX_TEXT:
                return self._send(413, {"error": "That message is too long."})
            parts, names = _image_parts(images)
            if isinstance(parts, int):
                return self._send(parts, {"error": names})
            if not cfg["chats"].begin(member):
                return self._send(409, {"error": "Your last message is still being answered."})
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                gone = False

                def emit(event: str, data: dict) -> None:
                    nonlocal gone
                    if gone:
                        return
                    try:
                        self.wfile.write(f"event: {event}\ndata: {json.dumps(data)}\n\n".encode())
                    except OSError:
                        gone = True

                how = chat_turn(cfg, member, name, text, parts, names, emit)
                log.info("/v1/chat member=%s as=%s images=%d ms=%d", name, how, len(parts), (time.time() - t0) * 1000)
            finally:
                cfg["chats"].end(member)

        def do_POST(self):
            if self.path in ("/v1/chat", "/v1/chat/stop"):
                return self._chat()
            t0 = time.time()
            route = ROUTES.get(self.path)
            if not route:
                return self._send(404, {"ok": False})
            key_name, fn = route
            if not _key_ok(self.headers.get("Authorization", ""), cfg.get(key_name, "")):
                log.info("%s refused status=401", self.path)
                return self._send(401, {"ok": False})
            try:
                n = int(self.headers.get("Content-Length", "0"))
                if n < 0:
                    raise ValueError
                if n > (MAX_ASSIST_BODY if self.path == "/v1/assist" else MAX_TEXT * 4 + 2000):
                    return self._send(413, {"reply": "That message is too long."})
                body = json.loads(self.rfile.read(n) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                return self._send(400, {"reply": "Bad request."})
            code, out, who = fn(cfg, body)
            imgs = body.get("images")
            log.info("%s member=%s status=%d images=%d ms=%d", self.path, who, code,
                     len(imgs) if isinstance(imgs, list) else 0, (time.time() - t0) * 1000)
            self._send(code, out)

    return Handler


def serve(cfg: dict, binds: list[str], port: int) -> list[ThreadingHTTPServer]:
    servers = []
    for host in binds:
        srv = ThreadingHTTPServer((host, port), make_handler(cfg))
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
    return servers


class _Cfg(dict):
    """dict whose 'members' entry is the live Members object."""


def load_cfg() -> _Cfg:
    e = os.environ
    members = Members(e.get("MEMBERS_FILE", "/etc/household-ingress/members.json"))

    class MembersView:
        def get(self, user_id):
            return members.get(user_id)

    admin_ids = {i.strip() for i in e.get("ADMIN_IDS", "").split(",") if i.strip()}
    roles = RoleFile(e.get("ROLE_FILE", "/run/household-role/role.json") if admin_ids else None)
    if roles.path:
        roles.clear()  # a file left by a crash must not outlive the process that wrote it
    cfg = _Cfg(assist_key=e["ASSIST_KEY"], api_key=e["API_SERVER_KEY"], delegate_key=e.get("DELEGATE_KEY", ""),
                hermes_url=e.get("HERMES_URL", "http://127.0.0.1:8809"), members=MembersView(),
                admin_ids=admin_ids, roles=roles, flight=Flight(),
                chat_keys=parse_chat_keys(e.get("CHAT_KEYS", "")), chats=Chats())
    if set(cfg["chat_keys"]) & {cfg["assist_key"], cfg["delegate_key"], cfg["api_key"]}:
        raise ValueError("CHAT_KEYS: a chat key must not be another key")
    return cfg


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    cfg = load_cfg()
    binds = [b.strip() for b in os.environ.get("BIND", "127.0.0.1").split(",") if b.strip()]
    serve(cfg, binds, int(os.environ.get("PORT", "8808")))
    threading.Event().wait()


if __name__ == "__main__":
    main()
