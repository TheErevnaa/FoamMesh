"""Which programs may drive FoamMesh over its local API.

The token in the discovery file proves only that a program runs as this user
on this PC. Any program that does can read it. So the token buys a handshake
and nothing else: the API sends a single-use challenge, the client signs it
with a private key whose public half FoamMesh trusts, and only then gets the
session token every other route needs.

FoamMesh ships public keys only. The private keys stay with whoever runs the
client, so a stock build answers only the clients those keys belong to.
"""
from __future__ import annotations

import base64
import secrets
import time
from dataclasses import dataclass, field

#: The text a client signs is this, a newline, then the challenge.
CONTEXT = b'foammesh-local-api-handshake-v1'

#: Key id -> raw Ed25519 public key, base64.
TRUSTED_CLIENT_KEYS = {
    'erevnaa-2026-10': 'usRqtHPxQuFCVzPs4MGlro+TJGaudkCcLCREEQAvP/E=',
}

CHALLENGE_SECONDS = 60.0

#: DP-6565. At most this many challenges wait for an answer at once; a client
#: that asks for more before answering any is refused until some expire.
MAX_OUTSTANDING_CHALLENGES = 64

#: DP-6565. A session token unused for this long is forgotten, and a client
#: holding it pairs again (the 401 ``unauthorized`` it then meets says so).
SESSION_IDLE_SECONDS = 4 * 3600.0

#: DP-6565. At most this many sessions are held; pairing beyond it forgets
#: the one used least recently.
MAX_SESSIONS = 32


def same_secret(given, held) -> bool:
    """Whether *given* is *held*, in constant time. Compared as bytes:
    ``compare_digest`` raises for a text with letters outside ASCII, and a
    wrong token was answered as a fault of FoamMesh (DP-7767)."""
    return secrets.compare_digest(
        *(str(value).encode('utf-8', 'surrogatepass') for value in (given, held)))


class TooManyChallenges(RuntimeError):
    """More challenges wait for an answer than :data:`MAX_OUTSTANDING_CHALLENGES`."""


def signed_message(challenge: str) -> bytes:
    """What the client signs for ``challenge``."""
    return CONTEXT + b'\n' + challenge.encode('ascii')


@dataclass
class ClientTrust:
    """Challenges handed out, the keys that may answer them, and the sessions won."""

    keys: dict[str, str]
    clock: object = time.monotonic
    _challenges: dict[str, float] = field(default_factory=dict)
    #: Session token -> when it was last used (DP-6565).
    _sessions: dict[str, float] = field(default_factory=dict)

    @classmethod
    def erevnaa(cls) -> 'ClientTrust':
        return cls(dict(TRUSTED_CLIENT_KEYS))

    def challenge(self) -> dict:
        now = self.clock()
        # Forget the ones nobody answered.
        self._challenges = {c: t for c, t in self._challenges.items() if t > now}
        if len(self._challenges) >= MAX_OUTSTANDING_CHALLENGES:
            raise TooManyChallenges(
                f'{len(self._challenges)} handshake challenges are waiting for '
                f'an answer; answer one, or ask again within '
                f'{CHALLENGE_SECONDS:.0f} s when they have expired')
        value = secrets.token_urlsafe(32)
        self._challenges[value] = now + CHALLENGE_SECONDS
        return {'challenge': value, 'expires_in': CHALLENGE_SECONDS,
                'key_ids': sorted(self.keys), 'signs': CONTEXT.decode() + '\\n<challenge>',
                'algorithm': 'Ed25519'}

    def answer(self, challenge: str, key_id: str, signature: str) -> str | None:
        """A session token when ``signature`` is a trusted key's, else None.

        A challenge is spent by its first answer, right or wrong.
        """
        expires = self._challenges.pop(str(challenge), None)
        if expires is None or expires <= self.clock():
            return None
        public = self.keys.get(str(key_id))
        if public is None:
            return None
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        try:
            key = Ed25519PublicKey.from_public_bytes(base64.b64decode(public))
            key.verify(base64.b64decode(signature, validate=True), signed_message(challenge))
        except (InvalidSignature, ValueError, TypeError):
            return None
        session = secrets.token_urlsafe(32)
        now = self.clock()
        self._forget_idle(now)
        while len(self._sessions) >= MAX_SESSIONS:
            oldest = min(self._sessions, key=self._sessions.get)
            del self._sessions[oldest]
        self._sessions[session] = now
        return session

    def _forget_idle(self, now: float) -> None:
        self._sessions = {held: used for held, used in self._sessions.items()
                          if now - used < SESSION_IDLE_SECONDS}

    def session_valid(self, session: str | None) -> bool:
        """Whether *session* is a live session token; a use keeps it alive."""
        if session is None:
            return False
        now = self.clock()
        self._forget_idle(now)
        for held in self._sessions:
            if same_secret(session, held):
                self._sessions[held] = now
                return True
        return False

    def session_held(self, session: str | None) -> bool:
        """Whether *session* is a live session token, without using it.

        DP-7290. For a stream that asks again while it runs: asking must not
        keep alive a session nobody uses.
        """
        if session is None:
            return False
        self._forget_idle(self.clock())
        return any([same_secret(session, held) for held in self._sessions])

    def revoke(self, session: str | None = None) -> None:
        """Forget *session*, or every session when none is named (DP-6565)."""
        if session is None:
            self._sessions.clear()
            return
        for held in list(self._sessions):
            if same_secret(session, held):
                del self._sessions[held]
