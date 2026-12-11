"""Shared salted password hashes; compatible with existing admin credentials."""
import hashlib
import hmac
import secrets

PASSWORD_ROUNDS = 600_000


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


