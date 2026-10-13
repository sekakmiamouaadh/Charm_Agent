"""Short-lived worker credentials for the local LiveKit voice bridge.

Dispatch metadata is included in the participant JWT, so it must contain only
the non-secret room and account identifiers. The worker derives this bearer
from the LiveKit server secret after receiving its job.
"""

import hashlib
import hmac
import re
import time


_TOKEN = re.compile(r"v1\.([0-9]{1,18})\.(charm-local-[0-9a-f]{32})\.([0-9]{10,11})\.([0-9a-f]{64})")
_ROOM = re.compile(r"charm-local-[0-9a-f]{32}")
_USER = re.compile(r"[0-9]{1,18}")


def _digest(secret, message):
    return hmac.new(secret.encode("utf-8"),
                    b"charm-local-voice-worker-v2:" + message.encode("ascii"),
                    hashlib.sha256).hexdigest()


def make_worker_bearer(user_id, room, secret, issued_at=None):
    user_id = str(user_id)
    if not _USER.fullmatch(user_id) or not _ROOM.fullmatch(room) or not secret:
        raise ValueError("Invalid local voice worker identity")
    stamp = int(time.time() if issued_at is None else issued_at)
    message = f"v1.{user_id}.{room}.{stamp}"
    return message + "." + _digest(secret, message)


def verify_worker_bearer(token, secret, max_age, now=None):
    if not isinstance(token, str) or not secret:
        return None
    match = _TOKEN.fullmatch(token)
    if match is None:
        return None
    user_id, room, stamp, received = match.groups()
    current = int(time.time() if now is None else now)
    age = current - int(stamp)
    if age < -30 or age > max_age:
        return None
    message = f"v1.{user_id}.{room}.{stamp}"
    if not hmac.compare_digest(received, _digest(secret, message)):
        return None
    return user_id, room
