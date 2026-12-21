import argparse
import gettext
import locale
import os
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from threading import RLock

LOCALES = Path(__file__).with_name("locale")
LANGUAGES = ("cs", "en")
LOCALE_SETTINGS = ("language", "lc_date", "lc_time", "lc_numeric")

_messages = gettext.translation("smugmug_monthly", LOCALES, languages=["cs"], fallback=True)
_date = ("%Y-%m-%d", "C")
_time = ("%H:%M:%S", "C")
_decimal = "."
_iso_time = True
_time_lock = RLock()


def N_(message):
    """Mark a stored message for translation at display time."""
    return message


def tr(message):
    return _messages.gettext(message)


def ngettext(singular, plural, count):
    return _messages.ngettext(singular, plural, count)


def language_code(value):
    return value.split(".", 1)[0].split("@", 1)[0].replace("-", "_").split("_", 1)[0].lower()


def selected_language(settings, override):
    if override is not None or settings.get("language"):
        return override or settings["language"]
    name = os.environ.get("LC_ALL") or os.environ.get("LC_MESSAGES") or os.environ.get("LANG", "")
    if language_code(name) not in {"c", "posix"}:
        for value in os.environ.get("LANGUAGE", "").split(":"):
            if language_code(value) in LANGUAGES:
                return language_code(value)
    return "cs" if language_code(name) == "cs" else "en"


def format_settings(name):
    code = language_code(name)
    if code in {"", "c", "posix"}:
        return ("%Y-%m-%d", "%H:%M:%S", "C")
    try:
        resolved = locale.setlocale(locale.LC_TIME, name)
    except (locale.Error, ValueError):
        date = "%-d.%-m.%Y" if code == "cs" else "%Y-%m-%d"
        return (date, "%H:%M:%S", "C")
    return (locale.nl_langinfo(locale.D_FMT), locale.nl_langinfo(locale.T_FMT), resolved)


@contextmanager
def localized(settings, *, language=None):
    global _messages, _date, _time, _decimal, _iso_time

    previous = (_messages, _date, _time, _decimal, _iso_time, argparse._, argparse.ngettext)
    old_time = locale.setlocale(locale.LC_TIME)
    old_numeric = locale.setlocale(locale.LC_NUMERIC)
    base = os.environ.get("LANG") or "C"
    all_categories = os.environ.get("LC_ALL")
    time_name = settings.get("lc_time") or all_categories or os.environ.get("LC_TIME") or base
    date_name = settings.get("lc_date") or all_categories or os.environ.get("LC_DATE") or time_name
    numeric_name = settings.get("lc_numeric") or all_categories or os.environ.get("LC_NUMERIC") or base
    try:
        _messages = gettext.translation("smugmug_monthly", LOCALES,
                                        languages=[selected_language(settings, language)], fallback=True)
        argparse._, argparse.ngettext = tr, ngettext
        date_format, _, date_locale = format_settings(date_name)
        _, time_format, time_locale = format_settings(time_name)
        locale.setlocale(locale.LC_TIME, old_time)
        _date, _time = (date_format, date_locale), (time_format, time_locale)
        _iso_time = all(language_code(value) in {"", "c", "posix"} for value in (date_name, time_name))
        try:
            locale.setlocale(locale.LC_NUMERIC, numeric_name)
        except (locale.Error, ValueError):
            _decimal = "," if language_code(numeric_name) == "cs" else "."
        else:
            _decimal = locale.localeconv()["decimal_point"]
        yield
    finally:
        _messages, _date, _time, _decimal, _iso_time, argparse._, argparse.ngettext = previous
        locale.setlocale(locale.LC_TIME, old_time)
        locale.setlocale(locale.LC_NUMERIC, old_numeric)


def format_timestamp(moment: datetime):
    if _iso_time:
        return moment.isoformat(timespec="seconds")
    date_format, date_locale = _date
    time_format, time_locale = _time
    with _time_lock:
        previous = locale.setlocale(locale.LC_TIME)
        try:
            locale.setlocale(locale.LC_TIME, date_locale)
            date = moment.strftime(date_format)
            locale.setlocale(locale.LC_TIME, time_locale)
            time = moment.strftime(time_format)
        finally:
            locale.setlocale(locale.LC_TIME, previous)
    return f"{date} {time} {moment.strftime('%z')}"


def format_decimal(value):
    return value.replace(".", _decimal)
