"""Minimal Telegram Bot API client (standard library + certifi)."""
import json
import logging
import ssl
import urllib.parse
import urllib.request

try:
    import certifi
    _SSL = ssl.create_default_context(cafile=certifi.where())
except ImportError:
    _SSL = ssl.create_default_context()

log = logging.getLogger("telegram")


class Telegram:
    def __init__(self, token, chat_id):
        self._base = f"https://api.telegram.org/bot{token}/"
        self.chat_id = str(chat_id)
        self.offset = None
        self.outbox = []

    def _call(self, method, params):
        data = urllib.parse.urlencode(params).encode()
        with urllib.request.urlopen(self._base + method, data=data,
                                    timeout=10, context=_SSL) as r:
            return json.load(r)

    def send(self, text):
        log.info("ALERT: %s", text.replace("\n", " | "))
        self.outbox.append(text)
        del self.outbox[:-100]
        self.flush()

    def flush(self):
        """Send queued messages in order; keep them for retry if Telegram fails."""
        while self.outbox:
            try:
                self._call("sendMessage", {"chat_id": self.chat_id,
                                           "text": self.outbox[0][:4000]})
            except Exception as e:  # never let Telegram stop trading logic
                log.warning("Telegram send failed: %s", type(e).__name__)
                return
            self.outbox.pop(0)

    def commands(self):
        """Return new commands from the authorised chat only."""
        try:
            if self.offset is None:  # first call: discard old messages
                res = self._call("getUpdates", {"offset": -1, "timeout": 0})["result"]
                self.offset = res[-1]["update_id"] + 1 if res else 0
                return []
            res = self._call("getUpdates", {"offset": self.offset, "timeout": 0})["result"]
        except Exception as e:
            log.warning("Telegram poll failed: %s", type(e).__name__)
            return []
        out = []
        for u in res:
            self.offset = u["update_id"] + 1
            msg = u.get("message") or {}
            if str((msg.get("chat") or {}).get("id")) != self.chat_id:
                continue
            words = (msg.get("text") or "").strip().split()
            if words and words[0].startswith("/"):
                out.append(words[0].split("@")[0].lower())
        return out
