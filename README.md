# hermes-assist

Carries Home Assistant Assist chat messages to the household Hermes assistant, with the sender's Home Assistant user id.

- `custom_components/hermes_assist/`: Home Assistant integration (a conversation agent). Install with HACS (custom repository) or copy the folder. Config: ingress URL and Assist key.
- `ingress/household_ingress.py`: box-side service (stdlib only). `POST /v1/assist` checks the user id against `members.json`, then calls the household Hermes API server with the member's name. `POST /v1/delegate` (separate key) takes cards from personal Hermes. `/v1/chat` is the page chat (below). `GET /health` needs no key.

Messages without a member's user id (voice satellites, automations, strangers) are refused with a plain sentence and never forwarded.

Tests: `python3 -m unittest discover -s tests -p 'test_ingress.py'` and `python3 -m unittest tests.test_chat` (ingress, stdlib) and `uv run --with-requirements requirements-test.txt python -m pytest tests/test_conversation.py` (integration; pytest-socket blocks the ingress tests, so they run separately).

## Photos

A member uploads a photo in the Home Assistant Media panel (Local media > Household > their name) and asks in Assist within 15 minutes. `hermes_assist` attaches up to 3 of that member's photos (shrunk to 2048 px) to the question; the ingress forwards them to household Hermes as `image_url` parts. Sent photos move to `sent/` and are deleted after 30 days. PDFs are not supported; HEIC files that Pillow cannot read are reported in the question text and left in place.

## Admin role (ingress)

`ADMIN_IDS` (comma list of Home Assistant user ids) and `ROLE_FILE` (default `/run/household-role/role.json`, in a directory only the ingress user can write) turn on admin rights for those members. While an admin member's request runs, the ingress writes `{"role": "admin", "expires": ...}` there (atomic rename, removed in a `finally`, removed at start too) and runs that request alone: it waits up to 10 s for other requests to finish, otherwise the message runs with standard rights and says so. While it runs, every other request, `/v1/delegate` included, waits (members get a "busy" answer after 25 s). A request that ends without a reply (timeout, Hermes down) may still be running inside Hermes, and the guard cannot tell its tool calls from a later request's, so it starts a 15-minute quarantine (`QUARANTINE_S`): no admin rights until it passes; messages in that time run as standard and say so. Without `ADMIN_IDS` nobody is admin. `ha-guard` reads the file; see `leonkastner/ha-guard-mcp`.

## Page chat (ingress)

One lasting, streamed chat per member, for a page. `CHAT_KEYS` in the env file holds `member id:key` pairs (comma list, keys of 32 characters or more, one per member; a bad list stops the start). The key alone decides who speaks, which chat opens and whether admin rights apply; a name, user id or chat id in the request is ignored. All routes take `Authorization: Bearer <chat key>`.

- `GET /v1/chat/messages?before=<cursor>` returns `{"me", "messages": [{"id", "role", "text", "photos", "at"}], "older": cursor or null, "busy"}`.
- `POST /v1/chat` with `{"text", "images": [{"name", "data"}]}` returns an event stream: `waiting`, `started`, `text {delta}`, `tool {name, state}`, `done {text, stopped}`, `error {text}`. 409 while the member's last message is still being answered. A closed page does not stop the answer. Photos may total about 9.5 MB of base64.
- `POST /v1/chat/stop` returns `{"stopped": bool}` and ends only the member's own turn, a waiting one too. After a stopped turn, admin rights stay off for 2 minutes.
