"""Local endpoint settings. Never persist credentials in a tape or a URL in output."""
import getpass
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from urllib.parse import urlsplit
import warnings

from .pump import ENDPOINT


def location():
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home()/".config")/"sniper"/"quicknode.json"


def validate(base, token):
    if not isinstance(base, str) or not re.fullmatch(
            r"https://[a-zA-Z0-9-]+(?:\.solana(?:-mainnet)?)?\.quiknode\.pro/?", base):
        raise ValueError("Нужен HTTPS Base URL QuickNode без токена и пути")
    if not isinstance(token, str) or not re.fullmatch(r"[a-zA-Z0-9._~-]{1,512}", token):
        raise ValueError("Нужен только Auth Token, без URL")
    return urlsplit(base).hostname


def save(base, token):
    validate(base, token)
    path = location()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w") as f:
            os.fchmod(f.fileno(), 0o600)
            json.dump(dict(base=base, token=token), f)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def setup(base):
    if base == "forget":
        location().unlink(missing_ok=True)
        print("Настройки QuickNode удалены с этого компьютера.")
        return
    base = base or input("QuickNode HTTPS Base URL без токена > ").strip()
    validate(base, "check")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            token = getpass.getpass("QuickNode Auth Token (ввод скрыт) > ").strip()
        except (getpass.GetPassWarning, EOFError) as exc:
            raise ValueError("Запусти setup в интерактивном терминале") from exc
    save(base, token)
    print("QuickNode сохранён локально (0600). Теперь live выберет его автоматически.")


def endpoint(choice):
    if choice == "public":
        return "public", ENDPOINT
    path = location()
    if choice == "quicknode" or path.exists():
        if not path.exists():
            raise ValueError("Сначала выполни bash run.sh setup")
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Небезопасные права файла QuickNode. Повтори setup")
        data = json.loads(path.read_text())
        host = validate(data["base"], data["token"])
        return "quicknode", f"wss://{host}/{data['token']}/"
    url = os.environ.get("SOLANA_WS_URL", ENDPOINT)
    if not url.startswith(("wss://", "ws://127.0.0.1:", "ws://localhost:")):
        raise ValueError("Для удалённого SOLANA_WS_URL нужен wss://")
    return ("public" if url == ENDPOINT else "custom"), url
