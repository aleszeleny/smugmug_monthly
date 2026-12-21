import json
import os
import shlex
import stat
import tempfile
import tomllib
from pathlib import Path
from threading import TIMEOUT_MAX

from .i18n import LANGUAGES, LOCALE_SETTINGS, tr


FIELDS = ("api_key", "api_secret", "access_token", "access_token_secret")
PLAN_PATH_FIELD = "plan_path"
TARGET_PRIVACY_FIELD = "target_privacy"
PRIVACY_LEVELS = ("Private", "Unlisted", "Public")
TARGET_PRIVACY_MODES = ("private", "unlisted", "public", "inherit")
TEXT_SETTINGS = ("source", "target", PLAN_PATH_FIELD, "timezone", TARGET_PRIVACY_FIELD) + LOCALE_SETTINGS
PROGRESS_FIELD = "progress_interval_seconds"
DEFAULT_PROGRESS_INTERVAL = 30
BATCH_SIZE_FIELD = "batch_size"
MAX_BATCH_SIZE = 100
DEFAULT_BATCH_SIZE = 100


class AppError(Exception):
    """An error whose message is safe for the terminal."""


class PlanExists(AppError):
    def __init__(self, path):
        quoted_path = shlex.quote(str(path.absolute()))
        message = tr("Výstupní plán už existuje. Pro jiný soubor použijte --output.\n{quoted_path}")
        super().__init__(message.format(quoted_path=quoted_path))


def config_path():
    root = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return root / "smugmug-monthly" / "credentials.toml"


def private_directory(path, *, create=False):
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise AppError(tr("Adresář s přihlašovacími údaji musí patřit aktuálnímu uživateli a mít práva 0700."))


def read_credentials(path):
    if not path.exists() and not path.is_symlink():
        return {}
    private_directory(path.parent)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise AppError(tr("Soubor s přihlašovacími údaji musí patřit aktuálnímu uživateli a mít práva 0600."))
        try:
            values = tomllib.load(stream)
        except (ValueError, UnicodeError):
            raise AppError(tr("Chybný formát TOML v souboru s přihlašovacími údaji.")) from None
    for key in TEXT_SETTINGS:
        if key in values and not isinstance(values[key], str):
            raise AppError(tr("Hodnota {key} v konfiguraci musí být text.").format(key=key))
    for key in (PLAN_PATH_FIELD, "timezone") + LOCALE_SETTINGS:
        if key in values and not values[key].strip():
            raise AppError(tr("Hodnota {key} v konfiguraci nesmí být prázdná.").format(key=key))
    if "language" in values and values["language"] not in LANGUAGES:
        raise AppError(tr("Hodnota language musí být cs nebo en."))
    if TARGET_PRIVACY_FIELD in values and values[TARGET_PRIVACY_FIELD] not in TARGET_PRIVACY_MODES:
        raise AppError(tr("Hodnota target_privacy musí být private, unlisted, public nebo inherit."))
    config = {key: values[key] for key in FIELDS + TEXT_SETTINGS if isinstance(values.get(key), str)}
    if PROGRESS_FIELD in values:
        interval = values[PROGRESS_FIELD]
        if type(interval) is not int or not 1 <= interval <= TIMEOUT_MAX:
            raise AppError(tr("Hodnota {PROGRESS_FIELD} musí být kladný celý počet sekund.").format(PROGRESS_FIELD=PROGRESS_FIELD))
        config[PROGRESS_FIELD] = interval
    if BATCH_SIZE_FIELD in values:
        size = values[BATCH_SIZE_FIELD]
        if type(size) is not int or not 1 <= size <= MAX_BATCH_SIZE:
            raise AppError(tr("Hodnota {BATCH_SIZE_FIELD} musí být celé číslo od 1 do {MAX_BATCH_SIZE}.").format(
                BATCH_SIZE_FIELD=BATCH_SIZE_FIELD, MAX_BATCH_SIZE=MAX_BATCH_SIZE))
        config[BATCH_SIZE_FIELD] = size
    return config


def credentials(path, *, authorize=False, settings=None):
    required = FIELDS[:2] if authorize else FIELDS
    environment = {key: os.environ["SMUGMUG_" + key.upper()] for key in FIELDS
                   if os.environ.get("SMUGMUG_" + key.upper())}
    values = read_credentials(path) if settings is None else settings.copy()
    values.update(environment)
    if any(not values.get(key) for key in required):
        if authorize:
            raise AppError(tr("Chybí API klíč nebo secret. Nastavte je podle README."))
        raise AppError(tr("Chybí autorizace SmugMug. Spusťte smugmug-monthly authorize."))
    return values


def atomic_write(path, content, *, replace=True):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=path.name + ".", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            os.replace(temporary, path)
        else:
            os.link(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except FileExistsError:
        if not replace:
            raise PlanExists(path) from None
        raise AppError(tr("Místní soubor se nepodařilo bezpečně uložit.")) from None
    except OSError:
        raise AppError(tr("Místní soubor se nepodařilo bezpečně uložit.")) from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def write_json(path, value, *, replace=True):
    atomic_write(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n", replace=replace)


def save_credentials(path, values):
    private_directory(path.parent, create=True)
    config = read_credentials(path)
    config.update({key: values[key] for key in FIELDS})
    # Basic TOML strings use the JSON escapes emitted here for ASCII secrets.
    atomic_write(path, "".join(f"{key} = {json.dumps(config[key], ensure_ascii=False)}\n"
                              for key in FIELDS + TEXT_SETTINGS + (PROGRESS_FIELD, BATCH_SIZE_FIELD) if key in config))
