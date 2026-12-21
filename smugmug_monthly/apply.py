import fcntl
import hashlib
import json
import os
import signal
import time
from contextlib import contextmanager

from .i18n import tr
from .api import ApiError, link
from .organizer import (GalleryChanged, account, child_map, classify, display_path, existing_node, media_count,
                        move_preflight, node_uri, plan_privacy, show_plan, snapshot, target_album, validate_album,
                        validate_ancestry, validate_node, validate_plan, validate_target_root, year_privacy)
from .output import Progress, timestamped
from .storage import AppError, DEFAULT_PROGRESS_INTERVAL, write_json


class Stopped(Exception):
    pass


class StopRequest:
    def __init__(self, config=None):
        self.requested = False
        self.waiting_for_confirmation = False
        self.config = config

    def handle(self, _signum, _frame):
        if self.requested:
            message = tr("Konec apply · vynucené ukončení. Rozpracovanou operaci ověří další apply.")
            if self.config is not None:
                message += tr(" Konfigurace {config}").format(config=self.config)
            os.write(2, (timestamped(message) + "\n").encode())
            os._exit(130)
        self.requested = True
        message = timestamped(tr("Zastavení vyžádáno. Dokončuji ověření rozpracované operace."))
        os.write(2, (message + "\n").encode())
        if self.waiting_for_confirmation:
            raise Stopped

    def check(self):
        if self.requested:
            raise Stopped


@contextmanager
def locked_plan(path):
    descriptor = os.open(path.with_name(path.name + ".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "rb") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AppError(tr("Tento plán se už zpracovává.")) from None
        yield


class Journal:
    def __init__(self, path, raw_plan):
        self.path = path
        digest = hashlib.sha256(raw_plan).hexdigest()
        self.data = {"plan": digest, "nodes": {}, "batch": None}
        if path.exists():
            self.data = json.loads(path.read_bytes())
            if self.data["plan"] != digest or not isinstance(self.data["nodes"], dict):
                raise AppError(tr("Soubor průběhu patří k jinému plánu."))
            if not all(uri is None or node_uri(uri) for uri in self.data["nodes"].values()):
                raise AppError(tr("Neplatný cílový uzel v souboru průběhu."))

    def save(self):
        write_json(self.path, self.data)


def target_node(api, journal, path, parent, kind, expected, children, owner, privacy, *, node=None):
    name = path.rsplit("/", 1)[-1]
    recorded = journal.data["nodes"].get(path)
    child = children.get(name.casefold())
    wanted = expected or recorded
    if wanted and (child is None or child["Uri"] != wanted):
        raise AppError(tr("Cíl {path} byl odstraněn, přesunut nebo nahrazen.").format(path=path))
    if child is None:
        return None
    if wanted is None and path not in journal.data["nodes"]:
        raise AppError(tr("Cíl {path} vznikl po sestavení plánu. Vytvořte nový plán.").format(path=path))
    node = existing_node(api, child, kind, name, owner, privacy, node=node)
    parent_node = api.get(node["Uri"] + "!parent")["Node"]
    if parent_node["Uri"] != parent or link(parent_node, "User") != owner:
        raise AppError(tr("Cíl {path} změnil rodiče.").format(path=path))
    if wanted is None:
        # A create may have reached SmugMug before its response reached us.
        # Only recover an empty child after verifying its location and visibility.
        if (kind == "Folder" and child_map(api, node["Uri"])) or (
            kind == "Album"
            and snapshot(api, link(node, "Album"), start=target_album(api, node, owner, privacy))
        ):
            raise AppError(tr("Nepotvrzený cíl {path} obsahuje položky. Zkontrolujte jej a vytvořte nový plán.").format(path=path))
    return node


def ensure_node(api, journal, path, parent, kind, expected, owner, privacy, stop, emit):
    node = target_node(api, journal, path, parent, kind, expected, child_map(api, parent), owner, privacy)
    if node is not None:
        if expected is None and journal.data["nodes"].get(path) is None:
            journal.data["nodes"][path] = node["Uri"]
            journal.save()
            emit(tr("Ověřeno založení {path} z předchozího běhu").format(path=path))
        return node
    stop.check()
    journal.data["nodes"][path] = None
    journal.save()
    stop.check()
    name = path.rsplit("/", 1)[-1]
    created = None
    failure = None
    label = tr("složku") if kind == "Folder" else tr("galerii")
    emit(tr("Zakládám {label} {path}.").format(label=label, path=path))
    try:
        created = api.create(parent, kind, name, privacy["level"])
    except ApiError as error:
        failure = error
    emit(tr("Ověřuji založení cíle {path}.").format(path=path))
    node = target_node(api, journal, path, parent, kind, created["Uri"] if created else None,
                       child_map(api, parent), owner, privacy)
    if node is not None:
        journal.data["nodes"][path] = node["Uri"]
        journal.save()
        label = tr("složka") if kind == "Folder" else tr("galerie")
        emit(tr("Založena {label} {path}").format(label=label, path=path))
    if failure:
        raise failure
    if node is None:
        raise AppError(tr("Založení cíle {path} se nepodařilo ověřit.").format(path=path))
    stop.check()
    return node


def state_of(api, photo, source, destination, month, timezone_name, emit):
    key = photo["key"]
    expected_video = photo.get("is_video")
    if key in source and key not in destination:
        item = source[key]
        modified = photo.get("modified")
        if (item["Uri"] != photo["uri"] or item.get("DateTimeOriginal") != photo["taken"]
                or (expected_video is not None and item.get("IsVideo") is not expected_video)
                or (modified is not None and item.get("FileName") != photo["filename"])
                or classify(item, timezone_name, modified=modified)[0] != month):
            raise AppError(tr("Snímek {key} už neodpovídá plánu.").format(key=key))
        if modified is not None:
            emit(tr("Ověřuji datum úpravy v metadatech položky {key}.").format(key=key))
            if api.image_modified(item) != modified:
                raise AppError(tr("Snímek {key} už neodpovídá plánu.").format(key=key))
        return "pending"
    if key not in source and key in destination:
        item = destination[key]
        if (item.get("Origin") != "Album" or item.get("DateTimeOriginal") != photo["taken"]
                or (photo.get("modified") is not None and item.get("FileName") != photo["filename"])
                or (expected_video is not None and item.get("IsVideo") is not expected_video)):
            raise AppError(tr("Cílová položka {key} neodpovídá původnímu snímku v plánu.").format(key=key))
        return "done"
    raise AppError(tr("Snímek {key} je v obou galeriích nebo chybí v obou. Ověřte jeho umístění.").format(key=key))


def target_structure(api, journal, plan, privacy, emit):
    owner = plan["account"]
    root = plan["target"]
    children = child_map(api, root) if plan["years"] else {}
    names = {}
    folders = {}
    for year, expected in sorted(plan["years"].items()):
        if year.casefold() in children:
            emit(tr("Ověřuji cílovou složku {year}.").format(year=year))
        folder = target_node(api, journal, year, root, "Folder", expected, children, owner, year_privacy(privacy, year))
        folders[year] = folder
        names[year] = child_map(api, folder["Uri"]) if folder else {}
    for month, group in sorted(plan["months"].items()):
        year = month[:4]
        folder = folders[year]
        policy = year_privacy(privacy, year)
        if month.casefold() in names[year]:
            emit(tr("Ověřuji cílovou galerii {year}/{month}.").format(year=year, month=month))
        node = target_node(api, journal, f"{year}/{month}", folder["Uri"], "Album", group["node"],
                           names[year], owner, policy) if folder else None
        if folder is None and journal.data["nodes"].get(f"{year}/{month}"):
            raise AppError(tr("Záznam cíle {month} nemá odpovídající roční složku.").format(month=month))
        album = target_album(api, node, owner, policy) if node else None
        uri = album["Uri"] if album else None
        if (group["album"] and uri != group["album"]) or uri == plan["source"]:
            raise AppError(tr("Galerie {month} neodpovídá plánu.").format(month=month))
        yield month, (folder, node, album)


def read_gallery(api, uri, label, emit, *, pages=False, start=None):
    if not pages:
        emit(tr("Načítám seznam položek · {label}.").format(label=label))
    try:
        return snapshot(api, uri, emit=emit if pages else None, start=start)
    except GalleryChanged as error:
        emit(tr("{label}. Opakuji čtení. {error}").format(label=label, error=error))
    try:
        return snapshot(api, uri, emit=emit if pages else None)
    except GalleryChanged as error:
        raise GalleryChanged(f"{label} · {error}") from None


def verify_moved_batch(api, target_uri, batch, image_ids, month, timezone_name, emit):
    delays = (0, 1, 2, 4)
    for attempt, delay in enumerate(delays, 1):
        if delay:
            emit(tr("Výsledek dávky ještě není potvrzen · další kontrola za {delay} s.").format(delay=delay))
            time.sleep(delay)
        emit(tr("Ověřuji položky dávky přímo v cílové galerii {month}.").format(month=month))
        try:
            destination = api.album_images(target_uri, image_ids)
        except ApiError as error:
            # Multi-get returns 404 for the entire request if a single member
            # is missing, and may redirect if the image's serial has changed.
            if error.status not in {301, 302, 307, 308, 404}:
                raise
            if error.status == 404 and attempt < len(delays):
                continue
            destination = read_gallery(api, target_uri, tr("cílová galerie {month}").format(month=month), emit)
        states = {}
        errors = []
        for photo in batch:
            if photo["key"] not in destination:
                continue
            try:
                states[photo["key"]] = state_of(api, photo, {}, destination, month, timezone_name, emit)
            except AppError as error:
                errors.append(error)
        if len(states) == len(batch):
            break
    return states, errors


def verify_account(api, plan, privacy):
    user = account(api)
    if user["Uri"] != plan["account"]:
        raise AppError(tr("Přihlášený účet neodpovídá plánu."))
    source = api.album(plan["source"])
    validate_album(source, user["Uri"])
    source_node_uri = link(source, "Node")
    nodes = api.objects("Node", (source_node_uri, plan["target"]))
    source_node = nodes[source_node_uri]
    validate_node(source_node, "Album", user["Uri"])
    target = nodes[plan["target"]]
    validate_node(target, "Folder", user["Uri"])
    validate_target_root(target, privacy)
    account_root = link(user, "Node")
    for node, field in ((source_node, "source_path"), (target, "target_path")):
        if node["UrlPath"] != plan[field]:
            raise AppError(tr("Zdroj nebo cílový kořen změnil cestu."))
        validate_ancestry(api, node, account_root)
    return account_root, source


def execute(api, plan, journal, size, stop, stats, emit, confirm, progress):
    owner = plan["account"]
    source_uri = plan["source"]
    root = plan["target"]
    timezone_name = plan["zone"]
    privacy = plan_privacy(plan)
    stop.check()
    emit(tr("Ověřuji účet, umístění zdroje a cíle a viditelnost cíle."))
    account_root, source_album = verify_account(api, plan, privacy)
    source = read_gallery(api, source_uri, tr("zdrojová galerie"), emit, pages=True, start=source_album)
    emit(tr("Kontroluji existující cílové složky a galerie podle plánu."))
    structure = {}
    targets = {}
    destinations = {}
    for month, (folder, node, album) in target_structure(api, journal, plan, privacy, emit):
        structure[month] = folder, node
        uri = album["Uri"] if album else None
        targets[month] = uri
        label = tr("cílová galerie {month}").format(month=month)
        destinations[month] = read_gallery(api, uri, label, emit, start=album) if uri else {}
    todo = {}
    for month, group in sorted(plan["months"].items()):
        destination = destinations[month]
        todo[month] = [photo for photo in group["photos"]
                       if state_of(api, photo, source, destination, month, timezone_name, emit) == "pending"]
        stats["previous"] += len(group["photos"]) - len(todo[month])

    pending = journal.data["batch"]
    if pending:
        month = pending["month"]
        keys = set(pending["keys"])
        if (month not in targets or pending["target"] != targets[month] or not keys
                or not keys <= {photo["key"] for photo in plan["months"][month]["photos"]}):
            raise AppError(tr("Rozpracovaná dávka neodpovídá cíli v plánu."))
        if pending.get("async") and any(photo["key"] in keys for photo in todo[month]):
            raise AppError(tr("SmugMug přijal předchozí dávku asynchronně. Zatím není celá ověřena, spusťte apply později."))

    show_plan(plan, {month: len(photos) for month, photos in todo.items()}, emit)
    emit(tr("Již v cíli {previous} · k provedení {remaining}").format(
        previous=stats["previous"], remaining=sum(map(len, todo.values()))))
    progress.prepare(plan, todo, size)
    stop.check()
    if not any(todo.values()):
        if todo:
            progress.update(next(reversed(todo)))
        return
    emit(tr("Zjišťuji, zda SmugMug podporuje dávkový přesun."))
    preflight_target = next((targets[month] for month, photos in todo.items() if photos and targets[month]), source_uri)
    move_preflight(api, preflight_target)
    stop.check()
    stop.waiting_for_confirmation = True
    try:
        stop.check()
        if not confirm():
            raise AppError(tr("Přesun nebyl potvrzen."))
    finally:
        stop.waiting_for_confirmation = False
    stop.check()
    emit(tr("Přesun potvrzen · zbývající dávky {batches} · nejvýše {size} na dávku.").format(
        batches=progress.batches, size=media_count(size)))
    progress.begin()
    journal.data["batch"] = None
    journal.save()

    for month, photos in todo.items():
        if not photos:
            continue
        stop.check()
        year = month[:4]
        policy = year_privacy(privacy, year)
        group = plan["months"][month]
        path = f"{year}/{month}"
        folder, node = structure[month]
        if node is None or not (group["node"] or journal.data["nodes"].get(path)):
            emit(tr("Připravuji cílovou složku a galerii {path}.").format(path=path))
            if privacy["mode"] == "inherit":
                validate_target_root(api.node(root), privacy)
            folder = ensure_node(api, journal, year, root, "Folder", plan["years"][year], owner, policy, stop, emit)
            node = ensure_node(api, journal, path, folder["Uri"], "Album", group["node"], owner, policy, stop, emit)
        target = link(node, "Album")
        if target == source_uri or (group["album"] and group["album"] != target):
            raise AppError(tr("Cílová galerie neodpovídá plánu."))
        emit(tr("Ověřuji umístění zdroje a cíle {path} a viditelnost cíle.").format(path=path))
        albums = api.objects("Album", (source_uri, target))
        current_source = albums[source_uri]
        validate_album(current_source, owner)
        source_node_uri = link(current_source, "Node")
        if source_node_uri != link(source_album, "Node"):
            raise AppError(tr("Zdrojová galerie změnila svůj uzel."))
        nodes = api.objects("Node", (root, source_node_uri, folder["Uri"], node["Uri"]))
        current = nodes[root]
        validate_node(current, "Folder", owner)
        validate_target_root(current, privacy)
        if current["UrlPath"] != plan["target_path"]:
            raise AppError(tr("Cílový kořen změnil cestu."))
        validate_ancestry(api, current, account_root)
        source_node = nodes[source_node_uri]
        validate_node(source_node, "Album", owner)
        if source_node["UrlPath"] != plan["source_path"]:
            raise AppError(tr("Zdrojová galerie změnila cestu."))
        validate_ancestry(api, source_node, account_root)
        checked_folder = target_node(api, journal, year, root, "Folder", folder["Uri"],
                                     child_map(api, root), owner, policy, node=nodes[folder["Uri"]])
        checked_node = target_node(api, journal, path, checked_folder["Uri"], "Album", node["Uri"],
                                   child_map(api, checked_folder["Uri"]), owner, policy, node=nodes[node["Uri"]])
        checked_album = target_album(api, checked_node, owner, policy, album=albums[target])
        if target != preflight_target:
            emit(tr("Ověřuji podporu dávkového přesunu do galerie {path}.").format(path=path))
            move_preflight(api, target)

        batches = (len(photos) + size - 1) // size
        for offset in range(0, len(photos), size):
            stop.check()
            number = offset // size + 1
            batch = photos[offset:offset + size]
            image_ids = [photo["uri"].rsplit("/", 1)[1] for photo in batch]
            destination = read_gallery(api, target, tr("cílová galerie {month}").format(month=month), emit,
                                       start=checked_album if offset == 0 else None)
            emit(tr("Ověřuji {count} dávky přímo ve zdrojové galerii.").format(count=media_count(len(batch))))
            try:
                source = api.album_images(source_uri, image_ids)
            except ApiError as error:
                if error.status in {301, 302, 307, 308, 404}:
                    raise AppError(tr("Zdrojové položky už neodpovídají plánu. Spusťte stejný plán znovu.")) from None
                raise
            for photo in batch:
                state_of(api, photo, source, destination, month, timezone_name, emit)
            stop.check()
            record = {"month": month, "target": target, "keys": [photo["key"] for photo in batch], "async": False}
            journal.data["batch"] = record
            journal.save()
            stop.check()
            emit(tr("Přesouvám {target}/{path} · dávka {number}/{batches} · {count}").format(
                target=display_path(plan["target_path"]), path=path, number=number,
                batches=batches, count=media_count(len(batch))))
            progress.update(month)
            with progress.reporting():
                failure = None
                try:
                    status, _ = api.move(target, [source[photo["key"]]["Uri"] for photo in batch])
                    if status == 202:
                        record["async"] = True
                        journal.save()
                except ApiError as error:
                    failure = error
                emit(tr("Ověřuji výsledek přesunu do galerie {path} · dávka {number}/{batches}.").format(
                    path=path, number=number, batches=batches))
                try:
                    states, errors = verify_moved_batch(api, target, batch, image_ids, month, timezone_name, emit)
                except (AppError, KeyError, TypeError):
                    stats["failed"] += len(batch)
                    raise
            done = sum(state == "done" for state in states.values())
            stats["moved"] += done
            progress.update(month, done, completed=done == len(batch))
            progress.print_current()
            if done == len(batch):
                journal.data["batch"] = None
                journal.save()
            else:
                stats["failed"] += len(batch) - done
            if failure:
                raise failure
            if errors:
                raise errors[0]
            if done != len(batch):
                raise AppError(tr("Dávka {number}/{batches} pro {month} byla ověřena jen zčásti. "
                                  "Spusťte apply znovu.").format(number=number, batches=batches, month=month))
            stop.check()


def apply_plan(api, path, size, confirm, emit, *, config=None, progress_interval=DEFAULT_PROGRESS_INTERVAL):
    with locked_plan(path):
        raw_plan = path.read_bytes()
        plan = json.loads(raw_plan)
        validate_plan(plan)
        emit(tr("Zdrojová galerie {source} · cílový kořen {target}").format(
            source=display_path(plan["source_path"]), target=display_path(plan["target_path"])))
        emit(tr("Časová zóna plánu {zone}").format(zone=plan['zone']))
        journal = Journal(path.with_name(path.name + ".state.json"), raw_plan)
        unexpected = set(journal.data["nodes"]) - (
            set(plan["years"]) | {f"{month[:4]}/{month}" for month in plan["months"]})
        if unexpected:
            raise AppError(tr("Soubor průběhu obsahuje cíle mimo plán."))
        stats = {"total": sum(len(group["photos"]) for group in plan["months"].values()),
                 "previous": 0, "moved": 0, "failed": 0}
        stop = StopRequest(config)
        progress = Progress(progress_interval, emit)
        previous_handler = signal.signal(signal.SIGINT, stop.handle)
        try:
            try:
                execute(api, plan, journal, size, stop, stats, emit, confirm, progress)
                stop.check()
            except Stopped:
                emit(tr("Přesun zastaven na žádost uživatele."))
                return 130
            except AppError as error:
                if not stop.requested:
                    raise
                emit(tr("Přesun zastaven. Ověření rozpracované operace skončilo chybou. {error}").format(error=error))
                return 130
        finally:
            progress.finish()
            remaining = stats["total"] - stats["previous"] - stats["moved"]
            signal.signal(signal.SIGINT, previous_handler)
            emit(tr("Přesunuto {moved} · dříve dokončeno {previous} · přeskočeno {skipped} "
                    "· chybné nebo neověřené {failed} · zbývá {remaining}").format(
                moved=stats["moved"], previous=stats["previous"], skipped=len(plan["skipped"]),
                failed=stats["failed"], remaining=remaining))
    return 0
