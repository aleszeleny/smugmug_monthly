import re
from collections import Counter
from datetime import UTC, datetime
from urllib.parse import unquote, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from .api import ID, IMAGE_ID, ApiError, link
from .storage import AppError

ZONE = "Europe/Prague"
MONTH = r"[0-9]{4}-(?:0[1-9]|1[0-2])"
STAMP = (r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}"
         r"(?:\.[0-9]+)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?")
ANDROID_FILENAME = (r"(?:IMG|VID)_([0-9]{8})_([0-9]{6})(?:[0-9]{3})?"
                    r"(?:_[^/\\]+)?\.[A-Za-z0-9]+")
MISSING_TAKEN = "chybí datum pořízení"


def matches(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def node_uri(value):
    return matches(value, rf"/api/v2/node/{ID}")


def album_uri(value):
    return matches(value, rf"/api/v2/album/{ID}")


def image_uri(uri, album, key):
    return matches(uri, rf"{re.escape(album)}/image/{IMAGE_ID}") and uri.rsplit("/", 1)[1].split("-")[0] == key


def photo_month(value, timezone_name=ZONE):
    if not value:
        return None, MISSING_TAKEN, None
    if not matches(value, STAMP):
        return None, "neplatný formát data a času pořízení", None
    zone = ZoneInfo(timezone_name)
    try:
        taken = datetime.fromisoformat(value)
        if taken.tzinfo is None:
            # The month is based on the local calendar. Do not invent a UTC
            # instant when the local clock is repeated or skipped at a DST change.
            local = taken
            basis = "assumed_configured_timezone"
        else:
            local = taken.astimezone(zone)
            basis = "api_offset"
    except (ValueError, OverflowError):
        return None, "neplatné datum pořízení", None
    assignment = {"basis": basis, "timezone": timezone_name, "local_taken": local.isoformat()}
    return f"{local.year:04d}-{local.month:02d}", None, assignment


def filename_datetime(value):
    match = re.fullmatch(ANDROID_FILENAME, value, re.IGNORECASE) if isinstance(value, str) else None
    if match is None:
        return None
    try:
        return datetime.fromisoformat(f"{match[1]}T{match[2]}")
    except ValueError:
        return None


def assign_date(taken, filename, modified, timezone_name):
    if taken or not modified:
        return photo_month(taken, timezone_name)
    if not isinstance(modified, str):
        return None, "neplatné datum úpravy", None
    normalized = re.sub(r"^([0-9]{4}):([0-9]{2}):([0-9]{2})(?=[T ])", r"\1-\2-\3", modified.strip())
    month, reason, assignment = photo_month(normalized, timezone_name)
    if reason:
        return None, "neplatné datum úpravy", None
    filename_time = filename_datetime(filename)
    modified_time = datetime.fromisoformat(normalized).replace(tzinfo=None, microsecond=0)
    if filename_time != modified_time:
        return None, "datum úpravy nesouhlasí s časem v názvu souboru", None
    assignment.update(source="modified_and_filename", filename_time=filename_time.isoformat())
    return month, None, assignment


def classify(image, timezone_name=ZONE, *, modified=None):
    if not isinstance(image.get("IsVideo"), bool) or image.get("Processing") is not False:
        return None, "nejasný typ média nebo probíhá zpracování", None
    if image.get("Origin") != "Album" or image.get("Movable") is not True:
        return None, "virtuální kopie nebo položka bez povolení k přesunu", None
    return assign_date(image.get("DateTimeOriginal"), image.get("FileName"), modified, timezone_name)


def protected(value):
    return "automaticiosuploads" in {
        re.sub(r"[^a-z0-9]", "", segment.casefold()) for segment in unquote(value).split("/")
    }


def validate_node(node, kind, owner):
    if (node.get("Type") != kind or node.get("Privacy") != "Private"
            or not node_uri(node.get("Uri")) or link(node, "User") != owner):
        raise AppError(f"Očekává se soukromý uzel typu {kind} přihlášeného účtu.")
    if protected(node["Name"]) or protected(node["UrlPath"]):
        raise AppError("Cesta zasahuje do chráněné struktury Automatic iOS Uploads.")


def validate_ancestry(api, node, root):
    if node["Uri"] == root:
        raise AppError("Jako cílový kořen zvolte soukromou složku uvnitř účtu.")
    nodes = list(api.pages(link(node, "ParentNodes"), "Node"))
    if not any(item.get("Uri") == root for item in nodes):
        raise AppError("Nepodařilo se ověřit umístění uzlu v účtu.")
    if any(protected(item.get("Name", "")) or protected(item.get("UrlPath", "")) for item in nodes):
        raise AppError("Cesta zasahuje do chráněné struktury Automatic iOS Uploads.")


def account(api):
    user = api.get("/api/v2!authuser")["User"]
    if not matches(user.get("Uri"), rf"/api/v2/user/{ID}"):
        raise AppError("API nevrátilo identitu přihlášeného účtu.")
    return user


def child_map(api, parent):
    children = {}
    for item in api.pages(parent + "!children", "Node"):
        slug = item["UrlName"].casefold()
        if slug in children:
            raise AppError("Pod složkou se nacházejí nejednoznačné cíle.")
        children[slug] = item
    return children


def resolve_node(api, argument, user):
    parsed = urlsplit(argument)
    if parsed.scheme != "https" or parsed.username or parsed.password or parsed.port is not None:
        raise AppError("Zadejte URL SmugMug přes HTTPS nebo příslušné ID.")
    segments = [unquote(segment) for segment in parsed.path.split("/") if segment]
    if parsed.hostname in {"www.smugmug.com", "smugmug.com"} and segments[:2] == ["app", "organize"]:
        segments = segments[2:]
    elif parsed.hostname not in {urlsplit(user.get("WebUri", "")).hostname,
                                  user["Uri"].rsplit("/", 1)[1].casefold() + ".smugmug.com"}:
        raise AppError("URL nepatří přihlášenému účtu SmugMug.")
    if segments and matches(segments[-1], rf"n-{ID}"):
        return api.node("/api/v2/node/" + segments[-1][2:])
    uri = link(user, "Node")
    for segment in segments:
        child = child_map(api, uri).get(segment.casefold())
        if child is None:
            raise AppError("Cestu URL nelze jednoznačně najít. Použijte AlbumKey zdroje nebo NodeID cíle.")
        uri = child["Uri"]
    return api.node(uri)


def validate_album(album, owner):
    if not album_uri(album.get("Uri")) or album.get("Privacy") != "Private" or link(album, "User") != owner:
        raise AppError("Očekává se soukromá galerie přihlášeného účtu.")


class GalleryChanged(AppError):
    pass


def snapshot(api, uri, *, emit=None, start=None):
    if start is None:
        if emit is not None:
            emit("Zjišťuji počet položek ve zdrojové galerii.")
        start = api.album(uri)
    images = {}
    images_endpoint = link(start, "AlbumImages")
    if images_endpoint != uri + "!images":
        raise AppError("Odkaz na snímky neodpovídá ověřované galerii.")
    def report_page(page):
        emit(f"Načítám stránku {page} zdrojové galerie · dosud {len(images)}/{start['ImageCount']} položek")

    before_page = report_page if emit is not None else None
    for item in api.pages(images_endpoint, "AlbumImage", before_page=before_page):
        key = item["ImageKey"]
        if not matches(key, ID) or key in images or not image_uri(item["Uri"], uri, key):
            raise AppError("API vrátilo neplatný nebo opakovaný identifikátor snímku.")
        images[key] = item
    if emit is not None:
        emit(f"Načteno {len(images)} položek · ověřuji, že se zdrojová galerie během čtení nezměnila.")
    end = api.album(uri)
    if start.get("ImageCount") != len(images) or end.get("ImageCount") != len(images):
        raise GalleryChanged(f"Nesouhlasí počty položek galerie · před čtením {start.get('ImageCount')} · "
                             f"načteno {len(images)} · po čtení {end.get('ImageCount')}.")
    if images and not start.get("ImagesLastUpdated"):
        raise GalleryChanged("SmugMug nevrátil čas poslední změny galerie.")
    if start.get("ImagesLastUpdated") != end.get("ImagesLastUpdated"):
        raise GalleryChanged("SmugMug vrátil odlišný čas poslední změny galerie před čtením a po něm.")
    return images


def target_album(api, node, owner, *, album=None):
    uri = link(node, "Album")
    if album is None:
        album = api.album(uri)
    validate_album(album, owner)
    if album["Uri"] != uri or link(album, "Node") != node["Uri"]:
        raise AppError("Galerie neodpovídá cílovému uzlu.")
    return album


def existing_node(api, child, kind, name, owner, *, node=None):
    if node is None:
        node = api.node(child["Uri"])
    validate_node(node, kind, owner)
    if node["UrlName"] != name or node["Uri"] != child["Uri"]:
        raise AppError("Cílový uzel neodpovídá očekávané cestě.")
    return node


def browser_url(value):
    if not isinstance(value, str) or not value.isprintable():
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme in {"http", "https"} and parsed.hostname and not (parsed.username or parsed.password):
            return urlunsplit(("https", parsed.netloc, parsed.path, "", ""))
    except ValueError:
        pass
    return None


def photo_metadata(image, gallery_url):
    key = image["ImageKey"]
    web_uri = browser_url(image.get("WebUri"))
    if not web_uri or f"i-{key}" not in urlsplit(web_uri).path.split("/"):
        web_uri = f"{gallery_url.rstrip('/')}/i-{key}" if gallery_url else None
    return {"key": key, "uri": image["Uri"], "web_uri": web_uri, "filename": image.get("FileName"),
            "title": image.get("Title"), "taken": image.get("DateTimeOriginal"),
            "uploaded": image.get("DateTimeUploaded"), "format": image.get("Format"),
            "is_video": image.get("IsVideo"), "origin": image.get("Origin"),
            "processing": image.get("Processing"), "movable": image.get("Movable")}


def make_plan(api, source_arg, target_arg, *, timezone_name=ZONE, emit=None):
    ZoneInfo(timezone_name)
    if emit is not None:
        emit(f"Časová zóna pro určení měsíce {timezone_name}")
        emit("Ověřuji účet SmugMug.")
    user = account(api)
    owner = user["Uri"]
    root = link(user, "Node")
    if emit is not None:
        emit("Vyhledávám zdrojovou galerii a ověřuji její umístění a soukromí.")
    if matches(source_arg, ID):
        source = api.album("/api/v2/album/" + source_arg)
        source_node = api.node(link(source, "Node"))
    else:
        source_node = resolve_node(api, source_arg, user)
        validate_node(source_node, "Album", owner)
        source = api.album(link(source_node, "Album"))
    validate_album(source, owner)
    validate_node(source_node, "Album", owner)
    validate_ancestry(api, source_node, root)
    if emit is not None:
        emit("Vyhledávám cílovou kořenovou složku a ověřuji její umístění a soukromí.")
    target = api.node("/api/v2/node/" + target_arg) if matches(target_arg, ID) else resolve_node(api, target_arg, user)
    validate_node(target, "Folder", owner)
    validate_ancestry(api, target, root)

    plan = {"zone": timezone_name, "account": owner, "source": source["Uri"],
            "source_path": source_node["UrlPath"], "target": target["Uri"], "target_path": target["UrlPath"],
            "years": {}, "months": {}, "skipped": []}
    gallery_url = browser_url(source.get("WebUri")) or browser_url(source_node.get("WebUri"))
    images = snapshot(api, source["Uri"], emit=emit, start=source)
    for key in sorted(images):
        image = images[key]
        month, reason, assignment = classify(image, timezone_name)
        metadata = photo_metadata(image, gallery_url)
        if reason == MISSING_TAKEN and filename_datetime(metadata["filename"]) is not None:
            if emit is not None:
                emit(f"Ověřuji datum úpravy v metadatech položky {key}.")
            metadata["modified"] = api.image_modified(image)
            month, reason, assignment = classify(image, timezone_name, modified=metadata["modified"])
        if reason:
            plan["skipped"].append({**metadata, "reason": reason})
        else:
            group = plan["months"].setdefault(month, {"node": None, "album": None, "photos": []})
            group["photos"].append({**metadata, "date_assignment": assignment})

    if emit is not None and plan["months"]:
        emit(f"Prověřuji existující cílové složky a galerie pro {len(plan['months'])} měsíců.")
    years = child_map(api, target["Uri"]) if plan["months"] else {}
    year_children = {}
    plan["months"] = dict(sorted(plan["months"].items()))
    for month, group in plan["months"].items():
        year = month[:4]
        if year not in year_children:
            folder = existing_node(api, years[year], "Folder", year, owner) if year in years else None
            plan["years"][year] = folder["Uri"] if folder else None
            year_children[year] = child_map(api, folder["Uri"]) if folder else {}
        child = year_children[year].get(month)
        if child:
            node = existing_node(api, child, "Album", month, owner)
            group["node"] = node["Uri"]
            group["album"] = target_album(api, node, owner)["Uri"]
            if group["album"] == source["Uri"]:
                raise AppError("Zdrojová galerie je zároveň cílem v plánu.")
    return {"version": 1, "created_at": datetime.now(UTC).isoformat(timespec="seconds"), **plan}


def validate_plan(plan):
    if (plan["version"] != 1 or not isinstance(plan["zone"], str) or not plan["zone"] or not album_uri(plan["source"])
            or not node_uri(plan["target"]) or not matches(plan["account"], rf"/api/v2/user/{ID}")):
        raise AppError("Neplatná nebo nepodporovaná hlavička plánu.")
    ZoneInfo(plan["zone"])
    if set(plan["years"]) != {month[:4] for month in plan["months"]}:
        raise AppError("Neplatný seznam roků v plánu.")
    for year, uri in plan["years"].items():
        if not matches(year, r"[0-9]{4}") or (uri is not None and not node_uri(uri)):
            raise AppError("Neplatná roční složka v plánu.")
    seen = set()
    for month, group in plan["months"].items():
        if not matches(month, MONTH) or not group["photos"]:
            raise AppError("Neplatný měsíc v plánu.")
        node, album = group["node"], group["album"]
        if (node is not None or album is not None) and (
            not node_uri(node) or not album_uri(album) or album == plan["source"] or not plan["years"][month[:4]]
        ):
            raise AppError("Neplatná cílová galerie v plánu.")
        for photo in group["photos"]:
            key = photo["key"]
            assigned_month, _, assignment = assign_date(photo["taken"], photo.get("filename"),
                                                         photo.get("modified"), plan["zone"])
            if (not matches(key, ID) or key in seen or not image_uri(photo["uri"], plan["source"], key)
                    or assigned_month != month or photo.get("date_assignment", assignment) != assignment):
                raise AppError("Neplatný nebo duplicitní snímek v plánu.")
            seen.add(key)
    for skipped in plan["skipped"]:
        key = skipped["key"]
        if not matches(key, ID) or key in seen:
            raise AppError("Neplatná přeskočená položka v plánu.")
        seen.add(key)


def media_count(count):
    label = "položka" if count == 1 else "položky" if 2 <= count <= 4 else "položek"
    return f"{count} {label}"


def show_plan(plan, remaining=None, emit=print):
    counts = {month: len(group["photos"]) for month, group in sorted(plan["months"].items())}
    years = Counter()
    pending = Counter()
    for month, count in counts.items():
        years[month[:4]] += count
        if remaining is not None:
            pending[month[:4]] += remaining[month]
    emit(f"K přesunu podle plánu {sum(counts.values())} · přeskočeno při plánování {len(plan['skipped'])}")
    for year, count in sorted(years.items()):
        suffix = "" if remaining is None else f" · zbývá {pending[year]}"
        emit(f"{year}  {media_count(count)}{suffix}")
        for month, amount in counts.items():
            if month[:4] == year:
                suffix = "" if remaining is None else f" · zbývá {remaining[month]}"
                emit(f"  {month}  {media_count(amount)}{suffix}")
    if remaining is None:
        for skipped in plan["skipped"]:
            title = [f"Přeskočeno {skipped['key']}", skipped["reason"]]
            details = []
            for field, label, line in (
                ("filename", "soubor", title), ("taken", "pořízeno", details), ("modified", "upraveno", details),
                ("uploaded", "nahráno", details),
                ("title", "titulek", details), ("web_uri", "otevřít", details),
            ):
                value = skipped.get(field)
                if isinstance(value, str) and value.strip():
                    line.append(f"{label} {display_path(value)}")
            message = " · ".join(title)
            if details:
                message += "\n    " + " · ".join(details)
            emit(message)


def display_path(path):
    return "".join(char for char in path if char.isprintable())


def move_preflight(api, uri):
    try:
        api.move_options(uri)
    except ApiError as error:
        raise AppError(f"Nelze ověřit dávkový přesun přes OPTIONS ({error}). Účet se v tomto kroku nemění.") from None
