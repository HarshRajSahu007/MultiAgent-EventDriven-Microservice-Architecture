"""The signing key and the access tokens made with it.

Ed25519 comes in two halves. The private half stays in this service and signs. The
public half is published, and everybody can use it to check a signature. So the
gateway can tell a real token from a fake one, but cannot make one.
"""

import base64
import hashlib
import time

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from common.config import env, secret

ACCESS_SECONDS = 600


def public_jwk(raw: bytes) -> dict:
    """A public key in the standard format for publishing (JSON Web Key)."""
    x = base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    key_id = hashlib.sha256(raw).hexdigest()[:16]
    return {"kty": "OKP", "crv": "Ed25519", "x": x, "kid": key_id, "alg": "EdDSA", "use": "sig"}


signing_key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(secret("JWT_SIGNING_KEY")))
published = [public_jwk(signing_key.public_key().public_bytes_raw())]
# To rotate: make a new signing key and put the old *public* key here for ten
# minutes. Tokens signed with the old key keep working until they run out.
if previous := env("JWT_PREVIOUS_PUBLIC_KEY", ""):
    published.append(public_jwk(base64.b64decode(previous)))


def access_token(user_id: str, tier: str) -> str:
    now = int(time.time())
    claims = {"iss": "auth", "aud": "llm-api", "sub": user_id, "tier": tier}
    claims |= {"iat": now, "exp": now + ACCESS_SECONDS}
    return jwt.encode(claims, signing_key, "EdDSA", {"kid": published[0]["kid"]})
