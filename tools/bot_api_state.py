#!/usr/bin/env python3
"""Encrypted persistence for the Telegram Local Bot API working directory.

The archive is AES-256-GCM encrypted before it is written to the state branch.
The key is derived from the existing TG_API_HASH secret; no new secret is needed.
"""
import argparse
import io
import os
import secrets
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

MAGIC = b"TGBA1"
SALT_LEN = 16
NONCE_LEN = 12
INFO = b"tg-scraper/local-bot-api-state/v1"


def encryption_key(salt: bytes):
    secret = os.environ.get("TG_API_HASH", "").strip()
    if len(secret) < 20:
        raise RuntimeError("TG_API_HASH is required to encrypt/decrypt Bot API state.")
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=INFO).derive(secret.encode())


def safe_members(tf):
    for member in tf.getmembers():
        p = PurePosixPath(member.name)
        if p.is_absolute() or ".." in p.parts or member.issym() or member.islnk() or not (member.isfile() or member.isdir()):
            raise RuntimeError("Unsafe path or file type in encrypted Bot API archive.")
    return tf.getmembers()


def save(source: Path, archive: Path):
    if not source.is_dir():
        raise RuntimeError(f"Bot API data directory does not exist: {source}")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for item in sorted(source.iterdir()):
            tf.add(item, arcname=item.name, recursive=True)
    plaintext = buf.getvalue()
    salt, nonce = secrets.token_bytes(SALT_LEN), secrets.token_bytes(NONCE_LEN)
    ciphertext = AESGCM(encryption_key(salt)).encrypt(nonce, plaintext, MAGIC + salt)
    archive.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="bot-api-state-", dir=str(archive.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(MAGIC + salt + nonce + ciphertext)
        os.replace(tmp_name, archive)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    print(f"Encrypted Bot API state saved ({len(ciphertext)} bytes).")


def restore(archive: Path, destination: Path):
    if not archive.is_file():
        print("No saved Local Bot API state yet; starting with an empty data directory.")
        destination.mkdir(parents=True, exist_ok=True)
        return
    raw = archive.read_bytes()
    header_len = len(MAGIC) + SALT_LEN + NONCE_LEN
    if len(raw) <= header_len or raw[:len(MAGIC)] != MAGIC:
        raise RuntimeError("Invalid encrypted Bot API state archive.")
    salt = raw[len(MAGIC):len(MAGIC) + SALT_LEN]
    nonce = raw[len(MAGIC) + SALT_LEN:header_len]
    plaintext = AESGCM(encryption_key(salt)).decrypt(nonce, raw[header_len:], MAGIC + salt)
    destination.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(plaintext), mode="r:gz") as tf:
        members = safe_members(tf)
        # Refuse to merge into a non-empty directory: avoids stale/corrupt mixed state.
        if any(destination.iterdir()):
            raise RuntimeError("Restore destination is not empty; refusing unsafe merge.")
        tf.extractall(destination, members=members, filter="data")
    print(f"Restored encrypted Local Bot API state ({len(members)} entries).")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("action", choices=("save", "restore"))
    p.add_argument("--source", default="/tmp/tg-bot-api-data")
    p.add_argument("--archive", default="/tmp/bot-api-state.enc")
    p.add_argument("--destination", default="/tmp/tg-bot-api-data")
    a = p.parse_args()
    try:
        if a.action == "save":
            save(Path(a.source), Path(a.archive))
        else:
            restore(Path(a.archive), Path(a.destination))
    except Exception as exc:
        print(f"Bot API state {a.action} failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
