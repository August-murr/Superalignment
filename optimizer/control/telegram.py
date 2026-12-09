"""Small Telegram Bot API client and the message formats. Standard library only."""
import json
import os
import urllib.error
import urllib.request

LIMIT = 4000  # Telegram allows 4096 characters per message


def call(method, token=None, **params):
    token = token or os.environ["TELEGRAM_BOT_TOKEN"]
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(params).encode(), headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)["result"]
    except urllib.error.HTTPError as e:
        # Never let the token (part of the URL) end up in an error message.
        raise RuntimeError(f"Telegram {method} failed: {e.code} {e.read().decode(errors='replace')[:300]}") from None


def send(text, chat_id=None, token=None, reply_to=None):
    """Send plain text, split if long. Returns the last message id."""
    chat_id = chat_id or os.environ["TELEGRAM_CHAT_ID"]
    last = None
    for i in range(0, max(len(text), 1), LIMIT):
        params = {"chat_id": chat_id, "text": text[i:i + LIMIT], "link_preview_options": {"is_disabled": True}}
        if reply_to and i == 0:
            params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        last = call("sendMessage", token, **params)["message_id"]
    return last


def react(message_id, emoji, chat_id=None):
    try:
        call("setMessageReaction", chat_id=chat_id or os.environ["TELEGRAM_CHAT_ID"], message_id=message_id,
             reaction=[{"type": "emoji", "emoji": emoji}])
    except RuntimeError:
        pass  # cosmetic only


ICONS = {"say": "💬 ", "ask": "❓ ", "notice": ""}  # runner notices bring their own emoji


def format_out(task, kind, text):
    out = f"{ICONS.get(kind, '💬 ')}[{task}] {text}"
    if kind == "ask":
        out += "\n\n(Reply whenever you like. It keeps working on other things meanwhile.)"
    return out


def format_in(msg):
    """Text of an incoming Telegram message as Claude will see it."""
    text = msg.get("text") or msg.get("caption") or ""
    quoted = (msg.get("reply_to_message") or {}).get("text")
    if quoted:
        text = f"(In reply to: «{quoted[:300]}»)\n{text}"
    return text
