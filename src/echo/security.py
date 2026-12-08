"""Password hashing. Argon2 via argon2-cffi."""

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

_hasher = PasswordHasher()

# Fixed, precomputed Argon2 hash with no corresponding real user. Used to run
# a verify of the same cost as a real login attempt when the username is
# unknown, so response latency doesn't leak whether a username exists.
DUMMY_PASSWORD_HASH = (
    "$argon2id$v=19$m=65536,t=3,p=4$B7MSFbGLM7+QHn4m8Iu5Tg$"
    "XRJZ3bPiWqSZ3EtHcXd1BGoPbs0+4fZQWaKjxpije5o"
)


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, hashed: str) -> bool:
    try:
        return _hasher.verify(hashed, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False
