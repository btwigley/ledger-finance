"""AES-256-GCM encryption for Plaid access tokens.

Stores nonce (12 bytes) + ciphertext + GCM tag (16 bytes) as a single blob.
Key must be 32 bytes, provided as hex in PLAID_ENCRYPTION_KEY env var.
"""

import os
import logging

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .config import get_settings

logger = logging.getLogger(__name__)

_NONCE_SIZE = 12
_KEY_SIZE = 32


def _get_key() -> bytes:
    hex_key = get_settings().plaid_encryption_key
    if not hex_key:
        raise RuntimeError("PLAID_ENCRYPTION_KEY is not set")
    key = bytes.fromhex(hex_key)
    if len(key) != _KEY_SIZE:
        raise RuntimeError(
            f"PLAID_ENCRYPTION_KEY must be {_KEY_SIZE} bytes ({_KEY_SIZE * 2} hex chars)"
        )
    return key


def encrypt_token(plaintext: str) -> bytes:
    """Encrypt a Plaid access token. Returns nonce + ciphertext + tag."""
    key = _get_key()
    nonce = os.urandom(_NONCE_SIZE)
    aesgcm = AESGCM(key)
    ct = aesgcm.encrypt(nonce, plaintext.encode("utf-8"), None)
    return nonce + ct


def decrypt_token(blob: bytes) -> str:
    """Decrypt a Plaid access token from nonce + ciphertext + tag."""
    key = _get_key()
    nonce = blob[:_NONCE_SIZE]
    ct = blob[_NONCE_SIZE:]
    aesgcm = AESGCM(key)
    return aesgcm.decrypt(nonce, ct, None).decode("utf-8")


def generate_key_hex() -> str:
    """Generate a random 256-bit key as hex. Use once to set PLAID_ENCRYPTION_KEY."""
    return os.urandom(_KEY_SIZE).hex()
