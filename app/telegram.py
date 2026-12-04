"""Minimal Telegram Bot API client (standard library + certifi)."""
import json
import logging
import ssl
import urllib.error
import urllib.parse
import urllib.request

try:
    import certifi
    _SSL = ssl.create_default_context(cafile=certifi.where())
except ImportError:
    _SSL = ssl.create_default_context()

log = logging.getLogger("telegram")


class Telegram:
    """Owner: all messages and commands. Viewers: trade alerts and /status.
    Groups: trade alerts; commands there are judged by who typed them."""

    def __init__(self, token, owner_id, viewers=(), groups=()):
        self._base = f"https://api.telegram.org/bot{token}/"
        self.owner = str(owner_id)
        if self.owner.startswith("-"):
            raise SystemExit("TELEGRAM_CHAT_ID must be your personal ID. "
                             "Put group IDs in TELEGRAM_GROUP_IDS.")
        self.viewers = [str(x) for x in viewers if str(x) != self.owner]
        self.groups = [str(x) for x in groups]
        self.offset = None
        self.queues = {}  # chat id -> unsent messages

    def _call(self, method, params):
        data = urllib.parse.urlencode(params).encode()
        with urllib.request.urlopen(self._base + method, data=data,
                                    timeout=10, context=_SSL) as r:
            return json.load(r)

    def _queue(self, chat, text):
        queue = self.queues.setdefault(str(chat), [])
        queue.append(text)
        del queue[:-100]

    def send(self, text, chat=None):
        """Private message: to the owner unless another chat is given."""
        log.info("MESSAGE: %s", text.replace("\n", " | "))
        self._queue(chat or self.owner, text)
        self.flush()

    def broadcast(self, text, owner_extra=""):
        """Trade alert: owner, viewers and groups. owner_extra is owner-only."""
        log.info("ALERT: %s", text.replace("\n", " | "))
        self._queue(self.owner, text + owner_extra)
        for chat in dict.fromkeys(self.viewers + self.groups):
            self._queue(chat, text)
        self.flush()

    def flush(self):
        """Send queued messages in order. One failing chat never blocks the others."""
        for chat, queue in self.queues.items():
            while queue:
                try:
                    self._call("sendMessage", {"chat_id": chat, "text": queue[0][:4000]})
                except urllib.error.HTTPError as e:
                    log.warning("Telegram refused message to %s: HTTP %s", chat, e.code)
                    if e.code not in (400, 403):
                        break  # temporary: retry later
                except Exception as e:  # never let Telegram stop trading logic
                    log.warning("Telegram send failed: %s", type(e).__name__)
                    return  # network problem: retry later
                queue.pop(0)

    def commands(self):
        """Return new permitted commands as (command, reply chat, is owner)."""
        try:
            if self.offset is None:  # first call: discard old messages
                res = self._call("getUpdates", {"offset": -1, "timeout": 0})["result"]
                self.offset = res[-1]["update_id"] + 1 if res else 0
                return []
            res = self._call("getUpdates", {"offset": self.offset, "timeout": 0})["result"]
        except urllib.error.HTTPError as e:
            try:  # Telegram explains the error in the response body
                why = json.load(e).get("description", e.reason)
            except Exception:
                why = e.reason
            log.warning("Telegram poll failed: HTTP %s %s", e.code, why)
            return []
        except Exception as e:
            log.warning("Telegram poll failed: %s", type(e).__name__)
            return []
        out = []
        for u in res:
            self.offset = u["update_id"] + 1
            msg = u.get("message") or {}
            words = (msg.get("text") or "").strip().split()
            if not words or not words[0].startswith("/"):
                continue
            cmd = words[0].split("@")[0].lower()
            info = msg.get("chat") or {}
            chat = str(info.get("id"))
            user = str((msg.get("from") or {}).get("id"))
            private = info.get("type") == "private"
            is_owner = user == self.owner
            if cmd == "/id":  # helps with setup; shows only the sender's own chat
                if private or is_owner:
                    self.send(f"This chat ID: {chat}", chat)
                continue
            allowed_place = chat == user or chat in self.groups
            if allowed_place and (is_owner or user in self.viewers):
                out.append((cmd, chat, is_owner))
        return out
                               
