"""Independent admin credentials and bounded, expiring browser sessions."""
import hashlib
import secrets
import time
from dataclasses import dataclass, field

from packages.core.passwords import PASSWORD_ROUNDS, password_hash, valid_password_hash, verify_password  # noqa: F401
SESSION_SECONDS = 12 * 3600


@dataclass(frozen=True)
class Session:
    csrf_token: str = field(repr=False)
    expires_at: float
    device: str = ""


class BrowserSessions:
    def __init__(self, *, clock=time.time):
        self.clock = clock
        self.entries = {}
        self.device_active = lambda identifier: True
        self.on_drop = lambda session: None

    @staticmethod
    def key(token):
        return hashlib.sha256(token.encode()).digest()

    def get(self, token):
        if not isinstance(token, str) or not 20 <= len(token) <= 128:
            return None
        session = self.entries.get(self.key(token))
        if session and session.expires_at > self.clock() and self.device_active(session.device):
            return session
        self.revoke(token)
        return None

    def create(self, device=""):
        for key, value in list(self.entries.items()):
            if value.expires_at <= self.clock():
                self.on_drop(self.entries.pop(key))
        if len(self.entries) >= 16:
            oldest = min(self.entries, key=lambda key: self.entries[key].expires_at)
            self.on_drop(self.entries.pop(oldest))
        token = secrets.token_urlsafe(32)
        session = Session(secrets.token_urlsafe(32), self.clock() + SESSION_SECONDS, device)
        self.entries[self.key(token)] = session
        return token, session

    def revoke(self, token):
        if isinstance(token, str) and (s := self.entries.pop(self.key(token), None)):
            self.on_drop(s)

    def invalidate(self, device):
        for key, s in list(self.entries.items()):
            if device == "all" or s.device == device:
                self.on_drop(self.entries.pop(key))


class LoginBudget:
    """Global bound remains effective behind a tunnel without trusting IP headers."""
    def __init__(self, *, clock=time.monotonic, maximum=8):
        self.clock = clock
        self.maximum = maximum
        self.attempts = []

    def take(self):
        now = self.clock()
        self.attempts = [stamp for stamp in self.attempts if stamp > now - 60]
        if len(self.attempts) >= self.maximum:
            return False
        self.attempts.append(now)
        return True
