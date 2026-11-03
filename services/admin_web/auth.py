"""Independent admin credentials and bounded, expiring browser sessions."""
import hashlib
import hmac
import secrets
import time
from dataclasses import dataclass, field

PASSWORD_ROUNDS = 600_000
SESSION_SECONDS = 12 * 3600


def password_hash(password):
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), PASSWORD_ROUNDS)
    return f"pbkdf2_sha256${PASSWORD_ROUNDS}${salt}${digest.hex()}"


def valid_password_hash(value):
    try:
        algorithm, rounds, salt, digest = value.split("$")
        return (algorithm == "pbkdf2_sha256" and int(rounds) == PASSWORD_ROUNDS
                and len(bytes.fromhex(salt)) == 16 and len(bytes.fromhex(digest)) == 32)
    except (ValueError, TypeError, AttributeError):
        return False


def verify_password(password, encoded):
    if not valid_password_hash(encoded):
        return False
    _, rounds, salt, expected = encoded.split("$")
    actual = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(rounds)).hex()
    return hmac.compare_digest(actual, expected)


@dataclass(frozen=True)
class Session:
    csrf_token: str = field(repr=False)
    expires_at: float


class BrowserSessions:
    def __init__(self, *, clock=time.time):
        self.clock = clock
        self.entries = {}

    @staticmethod
    def key(token):
        return hashlib.sha256(token.encode()).digest()

    def get(self, token):
        if not isinstance(token, str) or not 20 <= len(token) <= 128:
            return None
        session = self.entries.get(self.key(token))
        if session and session.expires_at > self.clock():
            return session
        self.entries.pop(self.key(token), None)
        return None

    def create(self):
        self.entries = {key: value for key, value in self.entries.items() if value.expires_at > self.clock()}
        if len(self.entries) >= 16:
            oldest = min(self.entries, key=lambda key: self.entries[key].expires_at)
            self.entries.pop(oldest)
        token = secrets.token_urlsafe(32)
        session = Session(secrets.token_urlsafe(32), self.clock() + SESSION_SECONDS)
        self.entries[self.key(token)] = session
        return token, session

    def revoke(self, token):
        if isinstance(token, str):
            self.entries.pop(self.key(token), None)


class LoginBudget:
    """Global bound remains effective behind a tunnel without trusting IP headers."""
    def __init__(self, *, clock=time.monotonic):
        self.clock = clock
        self.attempts = []

    def take(self):
        now = self.clock()
        self.attempts = [stamp for stamp in self.attempts if stamp > now - 60]
        if len(self.attempts) >= 8:
            return False
        self.attempts.append(now)
        return True
