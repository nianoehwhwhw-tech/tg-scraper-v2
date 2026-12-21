"""Helper: ilista ang mga group/channel at ang ID (para sa TG_GROUP_ID).

    python list_dialogs.py

Pagkakasunod-sunod ng kukunin ang TG_SESSION:
  1. env var na TG_SESSION (kung meron)
  2. session.txt sa parehong folder (kung meron -- ito ang kusang sine-save ng make_session.py)
  3. hidden prompt (kung wala sa dalawa)
"""
import asyncio
import getpass
import os
import sys

try:
    from telethon import TelegramClient
    from telethon.sessions import StringSession
    from telethon.tl.types import Channel, Chat
except ImportError:
    sys.exit("Kulang ang telethon: patakbuhin muna ang  pip install telethon")

HERE = os.path.dirname(os.path.abspath(__file__))
SESSION_FILE = os.path.join(HERE, "session.txt")

# Pareho dapat sa main.py / make_session.py (consistent na device identity).
DEVICE_MODEL = os.environ.get("TG_DEVICE_MODEL", "Desktop")
SYSTEM_VERSION = os.environ.get("TG_SYSTEM_VERSION", "Windows 10")
APP_VERSION = os.environ.get("TG_APP_VERSION", "5.5.0 x64")


def clean(value: str) -> str:
    return value.strip().strip('"').strip("'").strip()


def ask(label: str, env: str, secret: bool = False) -> str:
    val = clean(os.environ.get(env, ""))
    if val:
        return val
    prompt = f"{label}: "
    return clean(getpass.getpass(prompt) if secret else input(prompt))


def load_session() -> str:
    raw = os.environ.get("TG_SESSION", "")
    source = "env TG_SESSION"
    if not raw.strip():
        if os.path.exists(SESSION_FILE):
            with open(SESSION_FILE, encoding="utf-8") as f:
                raw = f.read()
            source = SESSION_FILE
        else:
            raw = getpass.getpass("TG_SESSION: ")
            source = "prompt"

    s = "".join(raw.split())  # alisin ang newlines / spaces / tabs
    if not s:
        sys.exit(
            "Walang TG_SESSION.\n"
            "Patakbuhin muna ang make_session.py sa folder na ito para makagawa ng session.txt."
        )

    print(f"[i] Gumagamit ng session mula sa: {source} ({len(s)} chars)")
    return s


def get_valid_session_string(raw: str) -> str:
    """I-validate nang maaga ang format bago mag-connect."""
    def fail(reason: str) -> None:
        print()
        print(f"[x] Hindi ma-decode ang TG_SESSION ({reason}).")
        print(f"    Haba: {len(raw)} chars, first 3: {raw[:3]!r}, last 3: {raw[-3:]!r}")
        print("    Dapat: nagsisimula sa '1' at ~353 chars (IPv4) o ~369 chars (IPv6).")
        print("    Karaniwang sanhi: naputol ang paste sa hidden prompt, o kulang ang kinopya.")
        print()
        print("    Pinakamadaling solusyon (walang copy-paste):")
        print("      1) patakbuhin muli:  python make_session.py")
        print("         -> kusang ise-save ang session sa session.txt")
        print("      2) patakbuhin:       python list_dialogs.py")
        print("         -> kukunin na lang automatically ang session.txt")
        sys.exit(1)

    if raw[0] != "1":
        fail("dapat nagsisimula sa '1'")
    try:
        StringSession(raw)
    except Exception as e:  # binascii.Error (padding), ValueError, struct.error, ...
        fail(f"{type(e).__name__}: {e}")
    return raw


async def run(api_id: int, api_hash: str, session: str) -> None:
    client = TelegramClient(
        StringSession(session),
        api_id,
        api_hash,
        device_model=DEVICE_MODEL,
        system_version=SYSTEM_VERSION,
        app_version=APP_VERSION,
        lang_code="en",
        system_lang_code="en-US",
    )
    await client.connect()
    try:
        if not await client.is_user_authorized():
            sys.exit("Hindi authorized ang session. Ulitin ang make_session.py.")

        rows = []
        async for d in client.iter_dialogs():
            ent = d.entity
            if isinstance(ent, (Channel, Chat)):
                if getattr(ent, "broadcast", False):
                    kind = "channel"
                elif getattr(ent, "megagroup", False):
                    kind = "supergroup"
                else:
                    kind = "group"
                uname = f"@{ent.username}" if getattr(ent, "username", None) else ""
                rows.append((d.id, kind, d.name, uname))

        print(f"\n{'ID':>16}  {'TYPE':<8}  NAME / USERNAME")
        print("-" * 70)
        for did, kind, name, uname in rows:
            print(f"{did:>16}  {kind:<8}  {name}  {uname}")
        if not rows:
            print("(walang nahanap na group/channel -- i-join muna ang account sa target group)")
    finally:
        await client.disconnect()


def main() -> None:
    api_id = int(ask("API ID", "TG_API_ID"))
    api_hash = ask("API Hash", "TG_API_HASH", secret=True)
    raw_session = load_session()
    session = get_valid_session_string(raw_session)
    asyncio.run(run(api_id, api_hash, session))


if __name__ == "__main__":
    main()
