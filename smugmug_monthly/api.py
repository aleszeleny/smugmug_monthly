import getpass
import re
import time
import warnings
import webbrowser
from urllib.parse import urlsplit

import requests

from .i18n import format_decimal, tr
from .storage import AppError
from .output import emit, timestamped

ORIGIN = "https://api.smugmug.com"
OAUTH = ORIGIN + "/services/oauth/1.0a/"
RETRYABLE = {408, 429, 500, 502, 503, 504}
ID = r"[A-Za-z0-9]+"
IMAGE_ID = rf"{ID}(?:-[0-9]+)?"


class ApiError(AppError):
    def __init__(self, method, status=None):
        self.status = status
        detail = f"HTTP {status}" if status is not None else tr("bez ověřitelné odpovědi")
        super().__init__(tr("SmugMug {method} selhal ({detail}).").format(method=method, detail=detail))


def oauth_session(values, **kwargs):
    try:
        from requests_oauthlib import OAuth1Session
    except ImportError:
        raise AppError(tr("Chybí requests-oauthlib. Nainstalujte CLI podle README.")) from None
    return OAuth1Session(values["api_key"], client_secret=values["api_secret"], **kwargs)


def authorize(values):
    oauth = oauth_session(values, callback_uri="oob")
    try:
        # The library's token helpers use redirects by default unless disabled.
        oauth.fetch_request_token(OAUTH + "getRequestToken", timeout=30, allow_redirects=False)
        url = oauth.authorization_url(OAUTH + "authorize", Access="Full", Permissions="Modify")
        emit(tr("Přihlaste se na stránce SmugMug a schvalte přístup Full / Modify."))
        if not webbrowser.open(url):
            with open("/dev/tty", "w", encoding="utf-8") as terminal:
                terminal.write(tr("Otevřete v prohlížeči tento jednorázový autorizační odkaz.\n") + url + "\n")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            verifier = getpass.getpass(timestamped(tr("Šestimístný kód OAuth od SmugMugu: "))).strip()
        if not re.fullmatch(r"[0-9]{6}", verifier):
            raise AppError(tr("Ověřovací kód OAuth musí mít šest číslic."))
        token = oauth.fetch_access_token(OAUTH + "getAccessToken", verifier=verifier, timeout=30,
                                         allow_redirects=False)
        return {**values, "access_token": token["oauth_token"],
                "access_token_secret": token["oauth_token_secret"]}
    except getpass.GetPassWarning:
        raise AppError(tr("Pro autorizaci je potřeba terminál se skrytým vstupem.")) from None
    except (OSError, requests.RequestException, ValueError, KeyError):
        raise AppError(tr("Autorizace OAuth selhala. Spusťte authorize znovu.")) from None
    finally:
        oauth.close()


def api_uri(value):
    if not isinstance(value, str) or not value.isascii() or any(ord(char) < 33 for char in value):
        raise AppError(tr("Neplatný odkaz v odpovědi SmugMug."))
    parsed = urlsplit(value)
    if (parsed.netloc or parsed.scheme) and (parsed.scheme != "https" or parsed.netloc != "api.smugmug.com"):
        raise AppError(tr("SmugMug vrátil odkaz mimo api.smugmug.com."))
    if parsed.fragment or not re.match(r"^/api/v2(?:[!/]|$)", parsed.path):
        raise AppError(tr("Neplatný odkaz API v2."))
    return parsed.path + ("?" + parsed.query if parsed.query else "")


def link(item, name):
    return api_uri(item["Uris"][name]["Uri"])


class Api:
    def __init__(self, session):
        self.session = session
        self.not_before = 0.0
        self.report_wait = None

    @classmethod
    def from_credentials(cls, values):
        return cls(oauth_session(values, resource_owner_key=values["access_token"],
                                 resource_owner_secret=values["access_token_secret"]))

    def request(self, method, uri, *, params=None, payload=None):
        uri = api_uri(uri)
        attempts = 4 if method in {"GET", "OPTIONS"} else 1
        for attempt in range(attempts):
            delay = max(0, self.not_before - time.monotonic())
            if self.report_wait is not None and (delay >= 1 or attempt):
                seconds = format_decimal(f"{delay:.1f}")
                if attempt:
                    self.report_wait(tr("SmugMug nevrátil použitelnou odpověď · další pokus za {delay} s.").format(
                        delay=seconds))
                else:
                    self.report_wait(tr("Čekám podle limitu SmugMugu · další požadavek za {delay} s.").format(
                        delay=seconds))
            time.sleep(delay)
            response = None
            try:
                request_body = {} if payload is None else {"data": payload}
                response = self.session.request(method, ORIGIN + uri, params=params,
                                                headers={"Accept": "application/json"},
                                                timeout=30, allow_redirects=False, **request_body)
            except requests.RequestException:
                pass
            self.not_before = time.monotonic() + 0.5
            status = response.status_code if response is not None else None
            if response is not None:
                try:
                    if response.headers.get("X-RateLimit-Remaining") == "0":
                        reset = int(response.headers["X-RateLimit-Reset"]) - time.time()
                        self.not_before = max(self.not_before, time.monotonic() + reset)
                    if status in RETRYABLE and "Retry-After" in response.headers:
                        delay = int(response.headers["Retry-After"])
                        self.not_before = max(self.not_before, time.monotonic() + delay)
                except (KeyError, ValueError):
                    pass
            if status is not None and 200 <= status < 300:
                try:
                    result = response.json()
                    if not isinstance(result, dict) or result.get("Code", status) not in range(200, 300):
                        raise ValueError
                    return status, result
                except ValueError:
                    if status in {202, 204}:
                        return status, {}
                    raise ApiError(method) from None
            if attempt + 1 == attempts or (status is not None and status not in RETRYABLE):
                raise ApiError(method, status)
            self.not_before = max(self.not_before, time.monotonic() + 2 ** attempt)
        raise AssertionError("unreachable")

    def get(self, uri, *, params=None):
        _, result = self.request("GET", uri, params=params)
        return result["Response"]

    def pages(self, uri, locator, *, before_page=None):
        current = api_uri(uri)
        path = urlsplit(current).path
        visited = set()
        while current:
            if current in visited or urlsplit(current).path != path:
                raise AppError(tr("SmugMug vrátil neplatný odkaz na další stránku."))
            visited.add(current)
            if before_page is not None:
                before_page(len(visited))
            result = self.get(current, params={"count": 100} if len(visited) == 1 else None)
            pages = result.get("Pages", {})
            items = result.get(locator, [])
            if not isinstance(items, list) or (not items and pages.get("NextPage")):
                raise AppError(tr("SmugMug vrátil neplatnou stránku."))
            yield from items
            next_page = pages.get("NextPage")
            current = api_uri(next_page) if next_page else None

    def album(self, uri):
        return self.get(uri)["Album"]

    def node(self, uri):
        return self.get(uri)["Node"]

    def objects(self, locator, uris):
        prefix, _, _ = uris[0].rpartition("/")
        keys = [uri.rsplit("/", 1)[1] for uri in uris]
        if any(uri != f"{prefix}/{key}" or not re.fullmatch(ID, key)
               for uri, key in zip(uris, keys)):
            raise AppError(tr("Neplatné odkazy pro dávkové čtení SmugMugu."))
        if len(set(uris)) != len(uris):
            raise AppError(tr("Duplicitní odkazy pro dávkové čtení SmugMugu."))
        result = self.get(f"{prefix}/" + ",".join(keys)).get(locator)
        if not isinstance(result, list) or not all(isinstance(item, dict) for item in result):
            raise AppError(tr("SmugMug nevrátil platnou dávkovou odpověď."))
        objects = {item.get("Uri"): item for item in result}
        if len(result) != len(uris) or objects.keys() != set(uris):
            raise AppError(tr("SmugMug nevrátil přesně požadované objekty."))
        return objects

    def album_images(self, album, image_ids):
        prefix = album + "/image/"
        params = {
            "_filter": "Uri,ImageKey,IsVideo,Processing,Origin,Movable,DateTimeOriginal,FileName",
            "_filteruri": "ImageMetadata,AlbumImageMetadata",
        }
        result = self.get(prefix + ",".join(image_ids), params=params)
        items = result.get("AlbumImage")
        if isinstance(items, dict):
            items = [items]
        keys = {image_id.split("-", 1)[0] for image_id in image_ids}
        images = {}
        if not isinstance(items, list):
            raise AppError(tr("SmugMug nevrátil platný seznam položek dávky."))
        for item in items:
            key = item.get("ImageKey")
            uri = item.get("Uri", "")
            if (key not in keys or key in images
                    or not re.fullmatch(rf"{re.escape(prefix + key)}(?:-[0-9]+)?", uri)):
                raise AppError(tr("SmugMug vrátil neplatnou nebo opakovanou položku dávky."))
            images[key] = item
        if images.keys() != keys:
            raise AppError(tr("SmugMug nevrátil všechny požadované položky dávky."))
        return images

    def image_modified(self, image):
        uris = image.get("Uris", {})
        if "ImageMetadata" in uris:
            uri = link(image, "ImageMetadata")
            key = re.escape(image["ImageKey"])
            if not re.fullmatch(rf"/api/v2/image/{key}(?:-[0-9]+)?!metadata", uri):
                raise AppError(tr("Odkaz na metadata neodpovídá snímku."))
            locator = "ImageMetadata"
        else:
            expected_uri = image["Uri"] + "!metadata"
            uri = link(image, "AlbumImageMetadata") if "AlbumImageMetadata" in uris else expected_uri
            if uri != expected_uri:
                raise AppError(tr("Odkaz na metadata neodpovídá snímku."))
            locator = "AlbumImageMetadata"
        try:
            response = self.get(uri, params={"_filter": "DateTimeModified"})
        except ApiError as error:
            if error.status in {403, 404}:
                return None
            raise
        metadata = response.get(locator)
        value = metadata.get("DateTimeModified") if isinstance(metadata, dict) else None
        return value if isinstance(value, str) and value.strip() else None

    def move_options(self, album_uri):
        _, result = self.request("OPTIONS", album_uri + "!moveimages")
        options = result.get("Options", {})
        parameters = options.get("Parameters", {}).get("POST", [])
        if ("POST" not in options.get("Methods", []) or not any(
                isinstance(field, dict) and field.get("Name") == "MoveUris" for field in parameters)):
            raise AppError(tr("OPTIONS nepotvrdil POST s parametrem MoveUris. Přesun byl zastaven."))

    def create(self, parent, kind, name, privacy):
        _, result = self.request("POST", parent + "!children",
                                 payload={"Type": kind, "Name": name, "UrlName": name, "Privacy": privacy})
        return result["Response"]["Node"]

    def move(self, target, source_uris):
        return self.request("POST", target + "!moveimages",
                            payload={"MoveUris": ",".join(source_uris)})
