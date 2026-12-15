"""Map Teams activities to xPerfect's channel routes, and the outbox back to Teams."""
from __future__ import annotations

import asyncio
import base64
import logging
from typing import Any, Awaitable, Callable

import httpx

logger = logging.getLogger("xperfect_teams")

# Microsoft can refuse a brand-new bot's socket (HTTP 401 or 403) until its registration has reached every
# region: in the first real test, one region refused it twice and the third start held, 8 s after the first.
FIRST_START_WAITS = (2, 4, 8, 15, 30, 60)  # about two minutes in all


def refused_as_final(error: BaseException) -> bool:
    """Microsoft's final refusal of the socket (HTTP 401 or 403), read from the SDK's fields, never its words."""
    return getattr(error, "terminal", False) is True and getattr(error, "status_code", None) in (401, 403)


async def start_with_retries(start: Callable[[], Awaitable[Any]], held: Callable[[], bool], *,
                             waits: tuple[float, ...] = FIRST_START_WAITS,
                             sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
                             gave_up: Callable[[BaseException], Awaitable[Any]] | None = None) -> Any:
    """Start serving. Until the socket has held once, a final refusal is tried again after growing waits, within
    a fixed budget; any other error, a refusal after the socket held, or the budget spent is raised as before.
    A final refusal that is raised is first handed to gave_up, once, so the owner can be told in its words."""
    for wait in (*waits, None):
        try:
            return await start()
        except Exception as error:
            final = refused_as_final(error)
            if wait is None or held() or not final:
                if final and gave_up is not None:
                    try:
                        await gave_up(error)
                    except Exception:  # telling the owner must never hide the refusal itself
                        logger.warning("could not report the refusal", exc_info=True)
                raise
            logger.warning("Microsoft refused the Teams socket (HTTP %s); a new bot can take a few minutes to reach "
                           "every region. Trying again in %s s.", error.status_code, wait)
            await sleep(wait)


class Readiness:
    """Whether the Teams socket has held once. Replies are claimed, and the package reports itself online, only
    after that: a reply Teams refuses is final. It stays held, because the SDK's overall status drops for a
    moment whenever one region reconnects. Without a socket (served over HTTP) there is nothing to wait for."""

    def __init__(self, status: Callable[[], Any] | None) -> None:
        self._status = status
        self.held = status is None

    def check(self) -> bool:
        if not self.held and str(self._status()) == "ready":
            self.held = True
        return self.held


class RuntimeClient:
    """The channel routes of one xPerfect runtime, with the owner's runtime credential."""

    def __init__(self, base_url: str, token: str, binding_id: str, *, timeout: float = 30.0,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.binding_id = binding_id
        self._http = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=timeout, transport=transport,
                                       headers={"Authorization": f"Bearer {token}"})

    async def _post(self, path: str, body: dict | None = None) -> dict:
        response = await self._http.post(path, json=body or {})
        response.raise_for_status()
        return response.json()

    async def package(self) -> dict:
        response = await self._http.get(f"/v1/channels/{self.binding_id}/package")
        response.raise_for_status()
        return response.json()

    async def heartbeat(self, socket: str = "", error: str = "") -> dict:
        """socket: "connecting" until Microsoft's socket has held once, then "ready"; "refused", with the refusal,
        once, when the package gives up."""
        body = {"socket": socket, **({"error": error[:400]} if error else {})} if socket else None
        return await self._post(f"/v1/channels/{self.binding_id}/heartbeat", body)

    async def inbound(self, message: dict) -> dict:
        return await self._post(f"/v1/channels/{self.binding_id}/inbound", message)

    async def claim(self, limit: int = 10, wait: float = 0.0) -> list[dict]:
        """Ready messages to send; with wait, the core answers as soon as one is ready (at most that long)."""
        query = f"limit={limit}" + (f"&wait={wait:g}" if wait else "")
        return (await self._post(f"/v1/channels/{self.binding_id}/deliveries/claim?{query}")).get("items", [])

    async def delivered(self, delivery_id: str, state: str, platform_message_id: str = "", error: str = "") -> dict:
        return await self._post(f"/v1/channels/{self.binding_id}/deliveries/{delivery_id}",
                                {"state": state, "platform_message_id": platform_message_id, "error": error[:2000]})

    async def close(self) -> None:
        await self._http.aclose()


def _value(obj: Any, *names: str) -> Any:
    for name in names:
        if obj is None:
            return None
        obj = obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)
    return obj


# The pictures the core passes to the AI: its own types and limits for a picture in a message.
PICTURE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
PICTURE_MAX_BYTES = 8 * 1024 * 1024
PICTURES_PER_MESSAGE = 4


def _personal_from_person(activity: Any, bot_id: str = "") -> bool:
    """A message a person wrote in a personal chat. Personal chats only for now: a reply in a group chat or a
    channel would be read by people the owner never listed. An unknown chat type is treated as shared."""
    sender = _value(activity, "from_") or _value(activity, "from")
    sender_id = str(_value(sender, "aad_object_id") or _value(sender, "id") or "")
    if not sender_id or (bot_id and str(_value(sender, "id") or "").endswith(bot_id)):
        return False
    conversation = _value(activity, "conversation")
    kind = str(_value(conversation, "conversation_type") or _value(conversation, "conversationType") or "")
    return kind == "personal" and _value(conversation, "is_group") is not True


def _reply_chain(activity: Any) -> dict | None:
    """The Teams thread a message was written in: its chat and the message at the thread's start."""
    root = str(_value(activity, "channel_data", "reply_chain", "id") or "")
    chat = str(_value(activity, "channel_data", "chat", "id") or "")
    if not root or not chat or root == str(_value(activity, "id") or ""):
        return None
    return {"chat_id": chat, "root_id": root}


def inbound_message(activity: Any, bot_id: str = "", pictures: list[dict] | None = None,
                    unreadable_pictures: int = 0) -> dict | None:
    """One Teams message as the core's typed inbound message; None for anything else. A message may be only
    pictures; pictures that could not be read are counted, so the AI is told rather than left guessing."""
    text = str(_value(activity, "text") or "").strip()
    pictures = pictures or []
    if not (text or pictures or unreadable_pictures) or not _personal_from_person(activity, bot_id):
        return None
    sender = _value(activity, "from_") or _value(activity, "from")
    sender_id = str(_value(sender, "aad_object_id") or _value(sender, "id") or "")
    conversation = _value(activity, "conversation")
    conversation_id = str(_value(conversation, "id") or "")
    tenant = str(_value(conversation, "tenant_id") or _value(activity, "channel_data", "tenant", "id") or "")
    timestamp = _value(activity, "timestamp")
    chain = _reply_chain(activity)
    return {
        "activity_id": str(_value(activity, "id") or ""),
        "person": {"id": sender_id, "name": str(_value(sender, "name") or "")[:200], "tenant": tenant},
        # One conversation per person and per Teams chat; a thread inside the chat stays in that conversation.
        "thread_key": f"{sender_id}:{conversation_id}",
        "thread_ref": {"conversation_id": conversation_id, "service_url": str(_value(activity, "service_url") or ""),
                       "tenant": tenant},
        "text": text,
        "sent_at": timestamp.isoformat() if hasattr(timestamp, "isoformat") else str(timestamp or ""),
        **({"pictures": pictures} if pictures else {}),
        **({"unreadable_pictures": unreadable_pictures} if unreadable_pictures else {}),
        **({"reply_chain": chain} if chain else {}),
    }


async def read_pictures(files: Any) -> tuple[list[dict], int]:
    """The pictures on a message, read with the Teams SDK's own file access (ctx.files): each as its type and
    bytes, within the core's limits. Returns the pictures and how many could not be read."""
    try:
        listed = await files.list()
    except Exception:
        logger.warning("could not list the message's files", exc_info=True)
        return [], 0
    candidates = [item for item in listed if getattr(item, "attachment_style", "") == "inlineImage"
                  or str(getattr(item, "content_type", "") or "").lower() in PICTURE_TYPES]
    pictures: list[dict] = []
    unreadable = max(0, len(candidates) - PICTURES_PER_MESSAGE)
    for item in candidates[:PICTURES_PER_MESSAGE]:
        try:
            downloaded = await item.download()
            data, kind = bytes(downloaded.bytes), str(downloaded.content_type or "").lower()
            if kind not in PICTURE_TYPES or not data or len(data) > PICTURE_MAX_BYTES:
                raise ValueError(f"not a picture the AI can read ({kind or 'unknown type'}, {len(data)} bytes)")
        except Exception:
            logger.warning("could not read a picture on the message", exc_info=True)
            unreadable += 1
            continue
        pictures.append({"name": str(getattr(item, "name", "") or "picture")[:200], "content_type": kind,
                         "data_base64": base64.b64encode(data).decode("ascii")})
    return pictures, unreadable


async def send_reply(app: Any, thread_ref: dict, text: str) -> str:
    """Send one message where its answer belongs: into the Teams thread of the message it answers when there is
    one, else to the chat. A thread Teams refuses outright (4xx) falls back to the chat; an unknown outcome is
    raised, so a message is never posted twice."""
    service_url = thread_ref.get("service_url") or None
    chat, root = thread_ref.get("chat_id"), thread_ref.get("reply_chain_id")
    if chat and root:
        try:
            sent = await app.reply(chat, root, text, service_url=service_url)
            return str(getattr(sent, "id", "") or "")
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if not (isinstance(status, int) and 400 <= status < 500):
                raise
            logger.warning("Teams refused the reply in its thread (%s); sending it to the chat", status)
    sent = await app.send(thread_ref["conversation_id"], text, service_url=service_url)
    return str(getattr(sent, "id", "") or "")


class Bridge:
    def __init__(self, client: RuntimeClient, *, bot_id: str = "") -> None:
        self.client, self.bot_id = client, bot_id

    async def on_message(self, activity: Any, show_typing: Callable[[], Awaitable[Any]] | None = None,
                         files: Any = None) -> dict:
        pictures, unreadable = [], 0
        if files is not None and _value(activity, "attachments") and _personal_from_person(activity, self.bot_id):
            pictures, unreadable = await read_pictures(files)
        message = inbound_message(activity, self.bot_id, pictures, unreadable)
        # Which parts arrived, never their content: what a real message carries is known from the first one.
        logger.info("teams message: text=%s pictures=%d unreadable=%d attachments=%s thread=%s",
                    bool(str(_value(activity, "text") or "").strip()), len(pictures), unreadable,
                    [str(_value(item, "content_type") or "") for item in (_value(activity, "attachments") or [])],
                    _reply_chain(activity) is not None)
        if message is None or not message["activity_id"]:
            return {"accepted": False, "reason": "not_a_message"}
        result = await self.client.inbound(message)
        # A person who is not listed gets no answer; the owner sees them in xPerfect.
        if result.get("accepted") and not result.get("duplicate") and show_typing is not None:
            try:
                await show_typing()
            except Exception:  # Typing is only a courtesy.
                logger.debug("typing indicator failed", exc_info=True)
        return result

    async def deliver_once(self, send: Callable[[dict, str], Awaitable[str]], *, wait: float = 0.0) -> int:
        """Send each claimed message once. An unknown outcome is never resent by this package. Returns how many
        were claimed; with wait, the claim itself waits for a message to be ready."""
        claimed = await self.client.claim(wait=wait)
        for delivery in claimed:
            try:
                platform_id = await send(delivery["thread_ref"], delivery["text"])
            except Exception as exc:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if isinstance(status, int) and 400 <= status < 500:
                    # Teams refused it outright, so it was not delivered.
                    await self.client.delivered(delivery["delivery_id"], "failed", error=f"Teams refused the message ({status})")
                else:
                    # It may or may not have arrived. The core marks it not confirmed and shows the owner.
                    logger.warning("send outcome unknown for %s", delivery["delivery_id"])
                continue
            await self.client.delivered(delivery["delivery_id"], "sent", platform_message_id=str(platform_id or ""))
        return len(claimed)
