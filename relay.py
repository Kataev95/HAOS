"""Rebuild room messages without Telegram sender, forward, or reply metadata."""

from collections import Counter, defaultdict
from dataclasses import dataclass
import re
import unicodedata


NICK_RE = re.compile(r"[A-Za-zА-Яа-яЁё0-9][A-Za-zА-Яа-яЁё0-9 _-]{1,23}")
SAFE_ENTITIES = {
    "bold", "italic", "underline", "strikethrough", "spoiler", "code", "pre",
    "blockquote", "expandable_blockquote",
}
MEDIA = {
    "live_photo": "sendLivePhoto", "photo": "sendPhoto", "animation": "sendAnimation",
    "video": "sendVideo", "audio": "sendAudio", "document": "sendDocument",
    "voice": "sendVoice", "video_note": "sendVideoNote", "sticker": "sendSticker",
}
ALBUM_TYPES = {"photo", "live_photo", "video", "audio", "document"}
PHOTO_VIDEO = {"photo", "live_photo", "video"}
NO_CAPTION = {"video_note", "sticker"}
NICK_LABEL = "Ник: "
RICH_INLINE = ("code", "italic", "underline", "strikethrough", "spoiler")
RICH_BLOCK = {"pre", "blockquote", "expandable_blockquote"}


def nickname(value):
    nick = re.sub(r" +", " ", unicodedata.normalize("NFKC", value).strip())
    if not NICK_RE.fullmatch(nick):
        raise ValueError("Ник: 2–24 символа. Подойдут русские и латинские буквы, цифры, пробел, _ и -.")
    if nick.casefold() in {"admin", "админ", "moderator", "модератор", "система", "комната", "бот", "bot"}:
        raise ValueError("Этот ник зарезервирован. Выбери другой.")
    return nick


def utf16(text):
    return len(text.encode("utf-16-le")) // 2


def safe_entities(items, shift=0):
    out = []
    for item in items:
        kind = item["type"]
        if kind in SAFE_ENTITIES:
            entity = {"type": kind, "offset": item["offset"] + shift, "length": item["length"]}
            if kind == "pre" and item.get("language"):
                entity["language"] = item["language"]
            out.append(entity)
    return out


@dataclass(frozen=True)
class Part:
    id: int
    type: str
    text: str
    entities: list
    file: str = ""
    photo: str = ""
    spoiler: bool = False


def unpack(message):
    if message.get("has_protected_content"):
        return None
    for kind in MEDIA:
        value = message.get(kind)
        if not value:
            continue
        file = value[-1]["file_id"] if kind == "photo" else value["file_id"]
        photo = ""
        if kind == "live_photo":
            sizes = value.get("photo") or message.get("photo") or []
            if not sizes:
                # The API may omit the still needed by sendLivePhoto.
                kind = "live_copy"
            else:
                photo = sizes[-1]["file_id"]
        return Part(
            message["message_id"], kind, message.get("caption", ""),
            safe_entities(message.get("caption_entities", [])), file, photo,
            bool(message.get("has_media_spoiler")),
        )
    if "text" in message:
        return Part(
            message["message_id"], "text", message["text"],
            safe_entities(message.get("entities", [])),
        )
    return None


def _rich_span(raw, start, end, spans):
    """Render inherited inline formatting using Telegram's UTF-16 offsets."""
    events = defaultdict(Counter, {start: Counter(), end: Counter()})
    for left, right, entity in spans:
        if right > start and left < end:
            events[max(start, left)][entity["type"]] += 1
            events[min(end, right)][entity["type"]] -= 1
    active = Counter()
    pieces = []
    edges = sorted(events)
    for left, right in zip(edges, edges[1:]):
        active.update(events[left])
        piece = raw[left:right].decode("utf-16-le")
        for kind in RICH_INLINE:
            if active[kind] > 0:
                piece = {"type": kind, "text": piece}
        pieces.append(piece)
    return pieces[0] if len(pieces) == 1 else pieces


def rich_post(nick, part):
    """Build a compact marked heading and bold body; user text stays literal."""
    raw = part.text.encode("utf-16-le")
    inline, structured = [], []
    for entity in part.entities:
        start = entity["offset"] * 2
        end = start + entity["length"] * 2
        kind = entity["type"]
        if not 0 <= start < end <= len(raw):
            return None
        if kind in RICH_INLINE:
            inline.append((start, end, entity))
        elif kind in RICH_BLOCK:
            structured.append((start, end, entity))

    def paragraph(start, end):
        return {"type": "paragraph", "text": {"type": "bold", "text": _rich_span(raw, start, end, inline)}}

    blocks = [{"type": "heading", "size": 3, "text": [NICK_LABEL, {"type": "marked", "text": nick}]}]
    cursor = 0
    try:
        for start, end, entity in sorted(structured, key=lambda span: span[:2]):
            if start < cursor:
                return None  # Keep the original formatting in the regular fallback.
            if cursor < start:
                blocks.append(paragraph(cursor, start))
            if entity["type"] == "pre":
                block = {"type": "pre", "text": _rich_span(raw, start, end, inline)}
                if entity.get("language"):
                    block["language"] = entity["language"]
                blocks.append(block)
            else:
                blocks.append({"type": entity["type"], "blocks": [paragraph(start, end)]})
            cursor = end
        if cursor < len(raw):
            blocks.append(paragraph(cursor, len(raw)))
    except UnicodeDecodeError:
        return None  # A malformed span must not split an emoji.
    return {"blocks": blocks}


def nick_header(nick):
    return {
        "text": NICK_LABEL + nick,
        "entities": [{"type": "bold", "offset": utf16(NICK_LABEL), "length": utf16(nick)}],
    }


def labeled(nick, text, entities, limit):
    header = nick_header(nick)
    prefix = header["text"] + ("\n" if text else "")
    if len(prefix) + len(text) > limit:
        return (text, entities), header
    return (prefix + text, [*header["entities"], *safe_entities(entities, utf16(prefix))]), None


def enough_for_album(parts):
    types = {part.type for part in parts}
    return (
        2 <= len(parts) <= 10
        and (types <= PHOTO_VIDEO or types == {"audio"} or types == {"document"})
    )


def media_fields(part, album=False):
    fields = {"media" if album else part.type: part.file}
    if part.type == "live_photo":
        fields["photo"] = part.photo
    if part.spoiler and part.type in PHOTO_VIDEO | {"animation"}:
        fields["has_spoiler"] = True
    return fields


def delivery_plan(nick, parts):
    """Return (method, payload) calls; only room-local reply IDs are added later."""
    first = parts[0]
    if enough_for_album(parts):
        (caption, entities), header = labeled(nick, first.text, first.entities, 1024)
        items = []
        for i, part in enumerate(parts):
            body, spans = (part.text, part.entities) if i else (caption, entities)
            items.append({
                "type": part.type, **media_fields(part, album=True),
                "caption": body, "caption_entities": spans,
            })
        return ([("sendMessage", header)] if header else []) + [("sendMediaGroup", {"media": items})]

    calls = []
    for part in parts:
        if part.type == "text":
            (body, entities), header = labeled(nick, part.text, part.entities, 4096)
            if header:
                calls.append(("sendMessage", header))
            calls.append(("sendMessage", {"text": body, "entities": entities}))
        elif part.type in NO_CAPTION:
            calls.extend([
                ("sendMessage", nick_header(nick)),
                (MEDIA[part.type], media_fields(part)),
            ])
        else:
            (body, entities), header = labeled(nick, part.text, part.entities, 1024)
            if header:
                calls.append(("sendMessage", header))
            fallback = part.type == "live_copy"
            fields = {"message_id": part.id} if fallback else media_fields(part)
            calls.append(("copyMessage" if fallback else MEDIA[part.type], {
                **fields, "caption": body, "caption_entities": entities,
            }))
    return calls
