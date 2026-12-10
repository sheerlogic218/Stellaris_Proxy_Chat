"""Makes dist/ProxyChatClient.zip: everything another PC needs to run the client's window.

  python tools/make_client_zip.py

Unzip it there and run start_client.bat (needs Python 3.11+). It holds only the
client's code: no Discord token, config, campaign state or keys.
"""

import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FILES = ["start_client.bat", "requirements/relay.txt"]
PACKAGES = ["proxychat_core", "proxychat_relay"]
README = """Proxy Chat client
=================

Reads Stellaris's game.log on this PC and sends Proxy Chat's events to the server.

1. Needs Python 3.11 or newer, from python.org, and ZeroTier on the same network as the server.
2. Run start_client.bat. The first run sets itself up, which takes a minute.
3. Enter the host's ZeroTier IP, your name, and the pairing code from the server's window. Press Pair.
   You only need to do this once.
4. Press Start sending whenever you play.
"""


def contents():
    """{path in the zip: file}."""
    paths = [ROOT / f for f in FILES] + [p for package in PACKAGES for p in sorted((ROOT / package).glob("*.py"))]
    return {p.relative_to(ROOT).as_posix(): p for p in paths}


def build(target):
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as z:
        for name, path in contents().items():
            z.write(path, f"ProxyChatClient/{name}")
        z.writestr("ProxyChatClient/README.txt", README.replace("\n", "\r\n"))
    return target


if __name__ == "__main__":
    print(build(ROOT / "dist" / "ProxyChatClient.zip"))
