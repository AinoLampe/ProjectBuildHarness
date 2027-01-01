"""The SHA-256 digests the harness writes down and compares."""

import hashlib


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    """The digest of `text` as UTF-8."""
    return sha256_bytes(text.encode("utf-8"))
