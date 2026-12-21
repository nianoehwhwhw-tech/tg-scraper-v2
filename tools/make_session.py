"""One-time helper: gumawa ng Telethon StringSession para sa personal account.

Patakbuhin sa PC mo (hindi sa GitHub Actions):
    pip install telethon
    python make_session.py

Kung ayaw gumana ang paste sa "API Hash:" prompt (hidden kasi), gamitin ang env vars:
    set TG_API_ID=12345678
    set TG_API_HASH=0123456789abcdef0123456789abcdef
    set TG_PHONE=+639xxxxxxxxx
    python make_session.py

Pagka-login, ang session ay:
  - ipi-print sa screen (kopyahin para sa GitHub Secret na TG_SESSION), at
  - kusang ise-save sa session.txt sa parehong folder (para gamitin ng list_dialogs.py).

ITAGO ITO -- parang password. Huwag i-commit, huwag i-screenshot, huwag i-chat.
"""
import asyncio
import getpass
import os
import re
import sys

try:
    from telethon import TelegramClient
    from telethon.sessions import StringSession
    from telethon.errors import ApiIdInvalidError, FloodWaitError
except ImportError:
    sys.exit("Kulang ang telethon: patakbuhin muna ang  pip install telethon")

HERE = os.path.dirname(os.path.abspath(__file__))
SESSION_FILE = os.path.join(HERE, "session.txt")

# Pareho dapat ito sa TG_DEVICE_MODEL / TG_SYSTEM_VERSION / TG_APP_VERSION sa main.py
# para ang session ay may pare-parehong "device" identity sa PC at sa GitHub Actions.
DEVICE_MODEL = os.environ.get("TG_DEVICE_MODEL", "Desktop")
SYSTEM_VERSION = os.environ.get("TG_SYSTEM_VERSION", "Windows 10")
APP_VERSION = os.environ.get("TG_APP_VERSION", "5.5.0 x64")


def clean(value: str) -> str:
    """Alisin ang whitespace at possible quotes kapag na-paste."""
    return value.strip().strip('"').strip("'").strip()


def ask(label: str, env: str, secret: bool = False) -> str:
    val = clean(os.environ.get(env, ""))
    if val:
        return val
    prompt = f"{label}: "
    return clean(getpass.getpass(prompt) if secret else input(prompt))


def two_factor_password() -> str:
    """Tinatawag lang ng Telethon kung naka-enable ang 2FA sa account."""
    return getpass.getpass("2FA password: ")


async def run(api_id: int, api_hash: str, phone: str) -> None:
    client = TelegramClient(
        StringSession(),
        api_id,
        api_hash,
        device_model=DEVICE_MODEL,
        system_version=SYSTEM_VERSION,
        app_version=APP_VERSION,
        lang_code="en",
        system_lang_code="en-US",
    )
    try:
        # start() -> magpapadala ng OTP code, hihingi ng code (input),
        # at hihingi ng 2FA password kung meron.
        await client.start(phone=phone, password=two_factor_password)
        me = await client.get_me()
        session = client.session.save()
    finally:
        await client.disconnect()

    name = getattr(me, "first_name", None) or "(no name)"
    username = f"(@{me.username})" if getattr(me, "username", None) else f"(id {me.id})"
    print(f"\nLogin OK: {name} {username}")
    print(f"\nSession length: {len(session)} chars (dapat ~353 kung IPv4, ~369 kung IPv6)")

    with open(SESSION_FILE, "w", encoding="utf-8") as f:
        f.write(session)

    print("\nTG_SESSION (ilagay sa GitHub Secret, huwag ipakita kanino man):\n")
    print(session)
    print(f"\n[+] Naka-save din sa: {SESSION_FILE}")
    print("    -> Gamitin na lang ng list_dialogs.py ito automatically (walang copy-paste).")
    print("\nNext: i-save sa GitHub -> Settings -> Secrets -> Actions -> TG_SESSION")


def main() -> None:
    api_id_raw = ask("API ID", "TG_API_ID")
    if not api_id_raw.isdigit():
        sys.exit(f"Mali ang API ID: dapat number lang (nakuha: {api_id_raw!r}).")
    api_id = int(api_id_raw)

    api_hash = "".join(ask("API Hash", "TG_API_HASH", secret=True).split())
    if not re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
        sys.exit(
            f"Mukhang mali/incomplete ang API Hash: {len(api_hash)} chars (dapat 32 hex).\n"
            "Madalas ito kapag hindi pumasok ang paste sa hidden prompt.\n"
            "Subukan ito sa cmd/PowerShell:\n"
            "    set TG_API_ID=%s\n"
            "    set TG_API_HASH=<i-paste ang buong 32-char hash>\n"
            "    set TG_PHONE=<phone number>\n"
            "    python make_session.py" % api_id_raw
        )

    phone = ask("Phone number (hal. +639xxxxxxxxx)", "TG_PHONE")

    try:
        asyncio.run(run(api_id, api_hash, phone))
    except ApiIdInvalidError:
        sys.exit(
            "Invalid ang API ID + API Hash pair (tinanggihan ng Telegram).\n"
            "I-double check sa https://my.telegram.org -> API development tools:\n"
            "  - App api_id (number)\n"
            "  - App api_hash (32 chars, walang space)\n"
            "Kopyahin ulit pareho, tapos patakbuhin muli."
        )
    except FloodWaitError as e:
        sys.exit(f"FloodWait: hinihiling ng Telegram na maghintay ng {e.seconds} seconds bago ulitin.")


if __name__ == "__main__":
    main()
