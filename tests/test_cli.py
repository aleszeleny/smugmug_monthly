import contextlib
import io
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import requests

from smugmug_monthly.api import Api, ApiError, authorize
from smugmug_monthly.apply import apply_plan
from smugmug_monthly.cli import confirm, main
from smugmug_monthly.i18n import format_timestamp, localized
from smugmug_monthly.organizer import make_plan, photo_month
from smugmug_monthly.output import fraction
from smugmug_monthly.storage import DEFAULT_BATCH_SIZE, AppError, read_credentials, save_credentials, write_json

OWNER = "/api/v2/user/demo"
ROOT = "/api/v2/node/Root"
SOURCE = "/api/v2/album/Source"
TARGET = "/api/v2/node/Android"


def relations(**kwargs):
    return {name: {"Uri": uri} for name, uri in kwargs.items()}


def response(data, status=200, **headers):
    reply = Mock()
    reply.status_code = status
    reply.headers = headers
    reply.json.return_value = {"Code": status, **data}
    return reply


class SmugMugFixture:
    def __init__(self):
        self.nodes = {}
        self.albums = {}
        self.parents = {}
        self.calls = []
        self.moves = []
        self.creations = []
        self.revision = 1
        self.options_enabled = True
        self.move_action = None
        self.create_timeout = False
        self.modified_dates = {}
        self.add_node(ROOT, None, "Folder", "")
        self.add_node("/api/v2/node/Source", ROOT, "Album", "Android-Auto-Upload", SOURCE)
        self.add_node(TARGET, ROOT, "Folder", "Android-Ales")
        self.add_node("/api/v2/node/Ios", ROOT, "Folder", "Automatic-iOS-Uploads")
        self.albums[SOURCE] = {"JuneA": self.photo(), "JuneB": self.photo(),
                               "JulyA": self.photo("2024-07-14T12:00:00+00:00"),
                               "VideoA": self.photo(taken=None, video=True), "UnknownA": self.photo(taken=None),
                               "BoundaryA": self.photo("2024-06-31T22:30:00+00:00")}
        self.albums[SOURCE]["VideoA"].update(
            FileName="VID_123.mp4", Title="Procházka", Format="MP4",
            DateTimeUploaded="2024-06-16T13:00:00Z",
            WebUri="https://demo.smugmug.com/Android-Auto-Upload/i-VideoA?extra=private-value",
        )
        self.albums[SOURCE]["JuneA"].update(FileName="IMG_123.jpg", DateTimeUploaded="2024-06-16T13:05:00Z")

    @staticmethod
    def photo(taken="2024-06-14T12:00:00+00:00", video=False):
        result = {"IsVideo": video, "Processing": False, "Origin": "Album", "Movable": True}
        if taken:
            result["DateTimeOriginal"] = taken
        return result

    def add_node(self, uri, parent, kind, name, album=None):
        path = self.nodes[parent]["UrlPath"] + "/" + name if parent else ""
        node = {"Uri": uri, "Type": kind, "Name": name, "UrlName": name, "UrlPath": path,
                "Privacy": "Private", "Uris": relations(User=OWNER, ParentNodes=uri + "!parents")}
        if album:
            node["Uris"]["Album"] = {"Uri": album}
            self.albums[album] = {}
        self.nodes[uri] = node
        self.parents[uri] = parent
        return node

    def request(self, method, url, *, params=None, data=None, **_kwargs):
        parsed = urlsplit(url)
        path = parsed.path
        self.calls.append((method, path))
        assert parsed.netloc == "api.smugmug.com"
        if path == "/api/v2!authuser":
            return response({"Response": {"User": {"Uri": OWNER, "WebUri": "https://demo.smugmug.com/",
                                                  "Uris": relations(Node=ROOT)}}})
        base, _, action = path.partition("!")
        if method == "OPTIONS":
            assert action == "moveimages"
            if not self.options_enabled:
                return response({}, 405)
            return response({"Options": {"Methods": ["OPTIONS", "POST"],
                                         "Parameters": {"POST": [{"Name": "MoveUris"}]}}})
        if action == "children":
            return self.children(method, base, data, parsed)
        if action == "parent":
            return response({"Response": {"Node": self.nodes[self.parents[base]]}})
        if action == "parents":
            parents = []
            node = base
            while node:
                parents.append(self.nodes[node])
                node = self.parents[node]
            return self.page("Node", parents, parsed)
        if action == "images":
            items = [{"Uri": base + "/image/" + key + "-7", "ImageKey": key, **photo}
                     for key, photo in self.albums[base].items()]
            return self.page("AlbumImage", items, parsed)
        if "/image/" in base and not action:
            album, ids = base.split("/image/")
            keys = [image_id.split("-")[0] for image_id in ids.split(",")]
            if any(key not in self.albums[album] for key in keys):
                return response({}, 404)
            items = [{"Uri": album + "/image/" + key + "-7", "ImageKey": key, **self.albums[album][key]}
                     for key in keys]
            return response({"Response": {"AlbumImage": items[0] if len(items) == 1 else items}})
        if action == "metadata":
            key = base.rsplit("/", 1)[-1].split("-")[0]
            assert params == {"_filter": "DateTimeModified"}
            return response({"Response": {"AlbumImageMetadata": {
                "DateTimeModified": self.modified_dates.get(key),
            }}})
        if action == "moveimages":
            assert method == "POST"
            uris = data["MoveUris"].split(",")
            self.moves.append((base, uris))
            if self.move_action:
                return self.move_action(base, uris)
            self.move_keys(base, uris)
            return response({"Response": {}})
        if "," in base:
            prefix, _, keys = base.rpartition("/")
            uris = [prefix + "/" + key for key in reversed(keys.split(","))]
            if prefix == "/api/v2/node" and all(uri in self.nodes for uri in uris):
                return response({"Response": {"Node": [self.nodes[uri] for uri in uris]}})
            if prefix == "/api/v2/album" and all(uri in self.albums for uri in uris):
                return response({"Response": {"Album": [self.album_data(uri) for uri in uris]}})
            return response({}, 404)
        if base in self.nodes:
            return response({"Response": {"Node": self.nodes[base]}})
        if base in self.albums:
            return response({"Response": {"Album": self.album_data(base)}})
        raise AssertionError((method, path))

    def album_data(self, uri):
        node = next(key for key, item in self.nodes.items() if item["Uris"].get("Album", {}).get("Uri") == uri)
        return {"Uri": uri, "Privacy": self.nodes[node]["Privacy"],
                "WebUri": "https://demo.smugmug.com" + self.nodes[node]["UrlPath"],
                "ImageCount": len(self.albums[uri]), "ImagesLastUpdated": str(self.revision),
                "Uris": relations(User=OWNER, AlbumImages=uri + "!images", Node=node)}

    def children(self, method, base, data, parsed):
        if method == "GET":
            nodes = [self.nodes[uri] for uri, parent in self.parents.items() if parent == base]
            return self.page("Node", nodes, parsed)
        assert method == "POST" and data["Privacy"] in {"Private", "Unlisted", "Public"}
        name = data["UrlName"]
        serial = len(self.creations)
        self.creations.append(name)
        kind = data["Type"]
        album = f"/api/v2/album/Album{serial}" if kind == "Album" else None
        node = self.add_node(f"/api/v2/node/New{serial}", base, kind, name, album)
        node["Privacy"] = data["Privacy"]
        if self.create_timeout:
            self.create_timeout = False
            raise requests.Timeout
        return response({"Response": {"Node": node}}, 201)

    @staticmethod
    def page(kind, items, parsed):
        start = int(parse_qs(parsed.query).get("start", ["0"])[0])
        end = start + 2
        pages = {"NextPage": parsed.path + f"?start={end}"} if end < len(items) else {}
        return response({"Response": {kind: items[start:end], "Pages": pages}})

    def move_keys(self, base, uris):
        for uri in uris:
            assert uri.startswith(SOURCE + "/image/") and uri.endswith("-7")
            key = uri.rsplit("/", 1)[-1].split("-")[0]
            self.albums[base][key] = self.albums[SOURCE].pop(key)
        self.revision += 1

    def close(self):
        pass


class CliTests(unittest.TestCase):
    def setUp(self):
        test_locale = patch.dict(os.environ, {"LANG": "C.UTF-8", "LC_ALL": "", "LANGUAGE": "",
                                              "LC_MESSAGES": "cs_CZ.UTF-8", "LC_TIME": "C",
                                              "LC_DATE": "C", "LC_NUMERIC": "C"})
        test_locale.start()
        self.addCleanup(test_locale.stop)
        self.workspace = tempfile.TemporaryDirectory()
        self.addCleanup(self.workspace.cleanup)
        self.directory = Path(self.workspace.name)
        self.path = self.directory / "android-plan.json"
        self.fixture = SmugMugFixture()
        self.api = Api(self.fixture)
        sleeper = patch("time.sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)

    def plan(self, *, target_privacy="private"):
        result = make_plan(self.api, "https://www.smugmug.com/app/organize/Android-Auto-Upload",
                           "https://demo.smugmug.com/Android-Ales", target_privacy=target_privacy)
        write_json(self.path, result)
        return result

    def apply(self, size=DEFAULT_BATCH_SIZE, confirm=lambda: True):
        lines = []
        result = apply_plan(self.api, self.path, size, confirm, lines.append)
        return result, "\n".join(lines)

    def test_timezone_and_invalid_dates(self):
        self.assertEqual(photo_month("2024-01-15T00:00:00Z")[0], "2024-01")
        self.assertEqual(photo_month("2024-07-14T12:00:00-03:30")[0], "2024-07")
        self.assertEqual(photo_month("2024-12-31T23:30:00Z")[0], "2025-01")
        self.assertEqual(photo_month("2024-06-30T22:30:00Z")[0], "2024-07")
        self.assertEqual(photo_month("2024-06-30T22:30:00")[0], "2024-06")
        for value in ("2024-06-16", "2024-02-30T10:00:00+00:00", "2024-06-15T12:00:00+01:60", None):
            with self.subTest(value=value):
                self.assertIsNone(photo_month(value)[0])

    def test_plan_command_is_read_only_and_prints_totals(self):
        with patch("smugmug_monthly.cli.credentials", return_value={}), \
             patch("smugmug_monthly.cli.Api.from_credentials", return_value=self.api), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            result = main(["--source", "Source", "--target", "Android", "--output", str(self.path)])
        self.assertEqual(result, 0)
        self.assertIn("2024-06  2 položky", output.getvalue())
        self.assertIn("Přeskočeno VideoA · chybí datum pořízení · soubor VID_123.mp4\n"
                      "    nahráno 2024-06-16T13:00:00Z · titulek Procházka · "
                      "otevřít https://demo.smugmug.com/Android-Auto-Upload/i-VideoA", output.getvalue())
        self.assertIn("Přeskočeno BoundaryA · neplatné datum pořízení\n"
                      "    pořízeno 2024-06-31T22:30:00+00:00", output.getvalue())
        self.assertNotIn("private-value", output.getvalue())
        self.assertIn("Načítám stránku 3 zdrojové galerie · dosud 4/6 položek", output.getvalue())
        self.assertIn("Načteno 6 položek", output.getvalue())
        if os.environ.get("SMUGMUG_SHOW_FIXTURE_PLAN") == "1":
            print(output.getvalue(), end="")
        plan = json.loads(self.path.read_bytes())
        self.assertEqual(datetime.fromisoformat(plan["created_at"]).tzinfo, UTC)
        self.assertEqual(list(plan["months"]), ["2024-06", "2024-07"])
        self.assertEqual({key["key"] for key in plan["skipped"]}, {"BoundaryA", "UnknownA", "VideoA"})
        video = next(item for item in plan["skipped"] if item["key"] == "VideoA")
        self.assertEqual(video["uri"], SOURCE + "/image/VideoA-7")
        self.assertTrue(video["is_video"])
        self.assertEqual(video["uploaded"], "2024-06-16T13:00:00Z")
        photo = plan["months"]["2024-06"]["photos"][0]
        self.assertEqual(photo["filename"], "IMG_123.jpg")
        self.assertEqual(photo["uploaded"], "2024-06-16T13:05:00Z")
        self.assertEqual(photo["web_uri"], "https://demo.smugmug.com/Android-Auto-Upload/i-JuneA")
        self.assertEqual([call for call in self.fixture.calls if call[1] == SOURCE + "!images"],
                         [("GET", SOURCE + "!images")] * 3)
        self.assertTrue(all(method == "GET" for method, _ in self.fixture.calls))

    def test_gallery_config_defaults_and_independent_overrides(self):
        config = self.directory / "config" / "credentials.toml"
        keys = {"api_key": "test-key", "api_secret": "test-secret",
                "access_token": "test-token", "access_token_secret": "test-token-secret"}
        save_credentials(config, keys)
        settings = [
            ("Source", "Android", []),
            ("OtherSource", "Android",
             ["--source", "https://demo.smugmug.com/Android-Auto-Upload?extra=private-value"]),
            ("Source", "OtherTarget", ["--target", "Android"]),
        ]
        start = config.read_text(encoding="utf-8")
        for index, (source, target, args) in enumerate(settings):
            with self.subTest(source=source, target=target):
                config.write_text(start + f'source = "{source}"\ntarget = "{target}"\n', encoding="utf-8")
                output_path = self.directory / f"override-{index}-plan.json"
                with patch("smugmug_monthly.cli.Api.from_credentials", return_value=self.api), \
                     contextlib.redirect_stdout(io.StringIO()) as output:
                    code = main(["--config", str(config), "plan", "--output", str(output_path), *args])
                self.assertEqual(code, 0)
                lines = output.getvalue().splitlines()
                self.assertIn(f"Start plan · konfigurace {config}", lines[0])
                expected_source = "https://demo.smugmug.com/Android-Auto-Upload" if "--source" in args else "Source"
                self.assertIn(f"Zdrojová galerie {expected_source} · cílový kořen Android", lines[1])
                self.assertNotIn("private-value", output.getvalue())
                self.assertIn(f"Konec plan · konfigurace {config}", lines[-1])
                for line in lines:
                    if line.startswith("    "):
                        continue
                    self.assertRegex(line, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2} ")
                result = json.loads(output_path.read_bytes())
                self.assertEqual((result["source"], result["target"]), (SOURCE, TARGET))

    def test_config_path_is_reported_when_command_fails(self):
        config = self.directory / "missing.toml"
        with patch.dict(os.environ, clear=True), contextlib.redirect_stdout(io.StringIO()) as output, \
             contextlib.redirect_stderr(io.StringIO()) as error:
            code = main(["--config", str(config), "plan"])
        self.assertEqual(code, 1)
        self.assertIn(f"Start plan · configuration {config}", output.getvalue())
        self.assertIn(f"End plan · configuration {config}", output.getvalue())
        self.assertIn("SmugMug authorization is missing", error.getvalue())

    def test_language_from_environment_config_and_cli(self):
        config = self.directory / "config" / "credentials.toml"
        config.parent.mkdir(mode=0o700)
        config.touch(mode=0o600)
        args = ["--config", str(config), "--help"]
        with patch.dict(os.environ, {"LANG": "en_US.UTF-8", "LC_MESSAGES": ""}):
            with contextlib.redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit) as exit:
                main(args)
            self.assertEqual(exit.exception.code, 0)
            self.assertIn("Sort photos and videos", output.getvalue())
            config.write_text('language = "cs"\n')
            with contextlib.redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit):
                main(args)
            self.assertIn("použití:", output.getvalue())
            self.assertIn("Třídění fotek a videí", output.getvalue())
            with contextlib.redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit):
                main(["--language", "en", *args])
            self.assertIn("Sort photos and videos", output.getvalue())

    def test_english_plan_output_keeps_stored_reasons_stable(self):
        with patch("smugmug_monthly.cli.credentials", return_value={}), \
             patch("smugmug_monthly.cli.Api.from_credentials", return_value=self.api), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            result = main(["--language", "en", "--source", "Source", "--target", "Android",
                           "--output", str(self.path)])
        self.assertEqual(result, 0)
        self.assertIn("Skipped VideoA · capture date missing", output.getvalue())
        self.assertIn("2 items", output.getvalue())
        skipped = {item["key"]: item["reason"] for item in json.loads(self.path.read_bytes())["skipped"]}
        self.assertEqual(skipped["VideoA"], "chybí datum pořízení")
        with patch("smugmug_monthly.cli.credentials", return_value={}), \
             patch("smugmug_monthly.cli.Api.from_credentials", return_value=self.api), \
             patch("smugmug_monthly.cli.confirm", return_value=True), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            result = main(["--language", "en", "apply", "--plan", str(self.path)])
        self.assertEqual(result, 0)
        self.assertIn("Moving to /Android-Ales/2024/2024-06 · batch 1/1", output.getvalue())
        self.assertIn("Moved 3 · previously completed 0", output.getvalue())
        with localized({"language": "en"}), patch("sys.stdin.isatty", return_value=True), \
             patch("builtins.input", return_value="MOVE") as prompt:
            self.assertTrue(confirm())
        self.assertIn("Type MOVE", prompt.call_args.args[0])

    def test_date_time_and_numeric_locale_overrides(self):
        moment = datetime(2026, 7, 15, 17, 8, 9, tzinfo=UTC)
        settings = {"lc_date": "cs_CZ.UTF-8", "lc_time": "C", "lc_numeric": "cs_CZ.UTF-8"}
        with patch.dict(os.environ, {"LC_ALL": "C"}), localized(settings):
            self.assertEqual(format_timestamp(moment), "15.7.2026 17:08:09 +0000")
            self.assertEqual(fraction(1, 4), "1/4 (25,00%)")

    def test_configured_plan_path_is_shared_by_plan_and_apply(self):
        config = self.directory / "config" / "credentials.toml"
        keys = {"api_key": "test-key", "api_secret": "test-secret",
                "access_token": "test-token", "access_token_secret": "test-token-secret"}
        save_credentials(config, keys)
        with config.open("a", encoding="utf-8") as settings:
            settings.write('source = "Source"\ntarget = "Android"\nplan_path = "android\'s plan.json"\n'
                           'timezone = "Asia/Tokyo"\n')
        command = ["--config", str(config)]
        configured = config.parent / "android's plan.json"
        override = self.directory / "different-plan.json"
        with patch("smugmug_monthly.cli.Api.from_credentials", return_value=self.api), \
             patch("smugmug_monthly.cli.confirm", return_value=True), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main([*command, "plan"]), 0)
            self.assertEqual(main([*command, "plan", "--output", str(override)]), 0)
            settings = config.read_text(encoding="utf-8").replace('"Asia/Tokyo"', '"Europe/Prague"')
            config.write_text(settings, encoding="utf-8")
            self.assertEqual(main([*command, "apply"]), 0)
        self.assertIn(f"Plán uložen do {configured}", output.getvalue())
        self.assertIn(f"Plán uložen do {override}", output.getvalue())
        self.assertEqual(json.loads(configured.read_bytes())["zone"], "Asia/Tokyo")
        self.assertIn("Časová zóna plánu Asia/Tokyo", output.getvalue())
        self.assertTrue(configured.with_name(configured.name + ".state.json").exists())
        self.assertFalse(override.with_name(override.name + ".state.json").exists())
        with patch("smugmug_monthly.cli.Api.from_credentials") as api, \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(main([*command, "plan"]), 1)
        api.assert_not_called()
        self.assertIn("Výstupní plán už existuje", error.getvalue())
        self.assertEqual(shlex.split(error.getvalue().splitlines()[-1]), [str(configured)])
        with self.assertRaises(AppError) as collision:
            write_json(configured, {}, replace=False)
        self.assertEqual(shlex.split(str(collision.exception).splitlines()[-1]), [str(configured)])

    def test_bulk_move_and_restart(self):
        plan = self.plan()
        del plan["created_at"]
        del plan["target_privacy"]
        write_json(self.path, plan)
        code, output = self.apply()
        self.assertEqual(code, 0)
        self.assertEqual([len(uris) for _, uris in self.fixture.moves], [2, 1])
        self.assertEqual(self.fixture.creations, ["2024", "2024-06", "2024-07"])
        self.assertEqual(output.splitlines()[0], "Zdrojová galerie /Android-Auto-Upload · cílový kořen /Android-Ales")
        self.assertIn("Založena galerie 2024/2024-06", output)
        self.assertIn("Přesouvám /Android-Ales/2024/2024-06 · dávka 1/1", output)
        self.assertLess(output.index("Načítám stránku 1 zdrojové galerie"), output.index("K přesunu podle plánu"))
        self.assertLess(output.index("Přesun potvrzen"), output.index("Zakládám složku 2024"))
        self.assertLess(output.index("Přesouvám"), output.index("Postup"))
        self.assertIn("uplynulo ", output)
        self.assertIn("odhad ", output)
        self.assertIn("do konce plánu 0:00:00", output)
        self.assertIn("celkem 3/3 (100.00%)", output)
        code, output = self.apply()
        self.assertEqual(code, 0)
        self.assertEqual(len(self.fixture.moves), 2)
        self.assertIn("dříve dokončeno 3", output)
        self.assertEqual(set(self.fixture.albums[SOURCE]), {"BoundaryA", "UnknownA", "VideoA"})

    def test_batch_size_and_progress(self):
        self.fixture.albums[SOURCE] = {f"Photo{index:03d}": self.fixture.photo() for index in range(220)}
        self.plan()
        self.fixture.calls.clear()
        code, output = self.apply()
        self.assertEqual(code, 0)
        self.assertEqual([len(uris) for _, uris in self.fixture.moves], [100, 100, 20])
        self.assertIn("dávka 2/3 · 100 položek", output)
        self.assertIn("celkem 220/220 (100.00%) · rok 2024 220/220 (100.00%)", output)
        self.assertEqual(output.count("Ověřuji umístění zdroje a cíle 2024/2024-06 a viditelnost cíle."), 1)
        # The fixture returns two items per page. The source is paginated once at startup.
        self.assertEqual(self.fixture.calls.count(("GET", SOURCE + "!images")), 110)
        source_batches = [path for method, path in self.fixture.calls
                          if method == "GET" and path.startswith(SOURCE + "/image/")]
        self.assertEqual([len(path.rsplit("/", 1)[1].split(",")) for path in source_batches], [100, 100, 20])
        target = self.fixture.moves[0][0]
        self.assertEqual(sum(method == "GET" and path.startswith(target + "/image/")
                             for method, path in self.fixture.calls), 3)
        node_reads = [path for method, path in self.fixture.calls
                      if method == "GET" and path.startswith("/api/v2/node/") and "," in path]
        self.assertEqual([len(path.rsplit("/", 1)[1].split(",")) for path in node_reads], [2, 4])
        self.assertEqual(self.fixture.calls.count(("GET", SOURCE + "," + target.rsplit("/", 1)[1])), 1)
        self.assertEqual(self.fixture.calls.count(("GET", target)), 5)

    def test_apply_batch_size_configuration_and_cli_override(self):
        config = self.directory / "config" / "credentials.toml"
        keys = {"api_key": "test-key", "api_secret": "test-secret",
                "access_token": "test-token", "access_token_secret": "test-token-secret"}
        save_credentials(config, keys)
        args = ["--config", str(config), "apply", "--plan", str(self.path)]
        with patch("smugmug_monthly.cli.Api.from_credentials", return_value=self.api), \
             patch("smugmug_monthly.cli.apply_plan", return_value=0) as apply, \
             patch("smugmug_monthly.cli.emit"):
            self.assertEqual(main(args), 0)
            self.assertEqual(apply.call_args.args[2], 100)
            with config.open("a", encoding="utf-8") as settings:
                settings.write("batch_size = 80\n")
            save_credentials(config, keys)
            self.assertEqual(main(args), 0)
            self.assertEqual(apply.call_args.args[2], 80)
            self.assertEqual(main(args + ["--batch-size", "25"]), 0)
            self.assertEqual(apply.call_args.args[2], 25)
        settings = config.read_text()
        for value in ("true", "0", "101"):
            with self.subTest(value=value):
                config.write_text(settings.replace("batch_size = 80", f"batch_size = {value}"))
                with self.assertRaisesRegex(AppError, "batch_size"):
                    read_credentials(config)

    def test_batch_reads_current_source_dates_after_confirmation(self):
        self.plan()

        def confirm():
            self.fixture.albums[SOURCE]["JuneA"]["DateTimeOriginal"] = "2024-06-17T12:00:00Z"
            return True

        with self.assertRaisesRegex(AppError, "JuneA už neodpovídá plánu"):
            self.apply(confirm=confirm)
        self.assertFalse(self.fixture.moves)

    def test_existing_target_is_rechecked_once_after_confirmation(self):
        folder = "/api/v2/node/Year2024"
        node = "/api/v2/node/June"
        album = "/api/v2/album/June"
        self.fixture.add_node(folder, TARGET, "Folder", "2024")
        self.fixture.add_node(node, folder, "Album", "2024-06", album)
        self.plan()
        confirmed_at = 0

        def confirm():
            nonlocal confirmed_at
            confirmed_at = len(self.fixture.calls)
            return True

        def move(base, uris):
            if base == album:
                calls = self.fixture.calls[confirmed_at:]
                self.assertEqual(calls.count(("GET", TARGET + "!children")), 1)
                self.assertEqual(calls.count(("GET", folder + "!children")), 1)
                self.assertEqual(calls.count(("GET", album)), 1)
                self.assertEqual(self.fixture.calls.count(("OPTIONS", album + "!moveimages")), 1)
            self.fixture.move_keys(base, uris)
            return response({"Response": {}})

        self.fixture.move_action = move
        self.assertEqual(self.apply(confirm=confirm)[0], 0)

    def test_video_uses_planned_timezone_and_moves_with_photos(self):
        timestamp = "2024-06-30T16:30:00Z"
        self.assertEqual(photo_month(timestamp, "Europe/Prague")[0], "2024-06")
        self.assertEqual(photo_month(timestamp, "Asia/Tokyo")[0], "2024-07")
        self.fixture.albums[SOURCE]["VideoWithDate"] = self.fixture.photo(timestamp, video=True)
        self.fixture.albums[SOURCE]["VideoAtBoundary"] = self.fixture.photo("2024-06-30T12:00:00Z", video=True)
        plan = make_plan(self.api, "Source", "Android", timezone_name="Asia/Tokyo")
        write_json(self.path, plan)
        self.assertEqual({photo["key"] for photo in plan["months"]["2024-07"]["photos"]}, {"JulyA", "VideoWithDate"})
        skipped = {item["key"]: item["reason"] for item in plan["skipped"]}
        self.assertEqual({photo["key"] for photo in plan["months"]["2024-06"]["photos"]},
                         {"JuneA", "JuneB", "VideoAtBoundary"})
        self.assertEqual(skipped["VideoA"], "chybí datum pořízení")
        code, output = self.apply()
        self.assertEqual(code, 0)
        self.assertIn("Časová zóna plánu Asia/Tokyo", output)
        self.assertTrue(any(set(uris) == {SOURCE + "/image/JulyA-7", SOURCE + "/image/VideoWithDate-7"}
                            for _, uris in self.fixture.moves))
        self.assertNotIn("VideoWithDate", self.fixture.albums[SOURCE])
        self.assertNotIn("VideoAtBoundary", self.fixture.albums[SOURCE])

    def test_missing_offset_assignment_is_recorded_separately_from_api_offset(self):
        self.fixture.albums[SOURCE]["SmugMugTime"] = self.fixture.photo("2026-07-31T17:48:36+00:00")
        self.fixture.albums[SOURCE]["LocalTime"] = self.fixture.photo("2026-07-31 23:48:36")
        plan = self.plan()
        self.assertEqual(plan["years"]["2026"], None)
        assignments = {item["key"]: item["date_assignment"] for item in plan["months"]["2026-07"]["photos"]}
        self.assertEqual(assignments["SmugMugTime"],
                         {"basis": "api_offset", "timezone": "Europe/Prague", "local_taken": "2026-07-31T19:48:36+02:00"})
        self.assertEqual(assignments["LocalTime"],
                         {"basis": "assumed_configured_timezone", "timezone": "Europe/Prague",
                          "local_taken": "2026-07-31T23:48:36"})
        self.assertEqual(self.apply()[0], 0)
        self.assertNotIn("LocalTime", self.fixture.albums[SOURCE])

    def test_missing_taken_uses_modified_only_when_android_filename_agrees(self):
        examples = {"Lh4pJT7": "092152", "Conflicting": "092153", "NoMetadata": "092152"}
        for key, clock in examples.items():
            item = self.fixture.photo(taken=None)
            item.update(FileName=f"IMG_20250227_{clock}683.jpg", LastUpdated="2025-02-27T09:21:52+00:00")
            self.fixture.albums[SOURCE][key] = item
        self.fixture.modified_dates.update(Lh4pJT7="2025:02:27 09:21:52", Conflicting="2025-02-27 09:21:52")
        self.fixture.albums[SOURCE]["JuneA"]["FileName"] = "IMG_20250227_092152683.jpg"
        plan = self.plan()
        photo, = plan["months"]["2025-02"]["photos"]
        self.assertEqual(photo["key"], "Lh4pJT7")
        self.assertIsNone(photo["taken"])
        self.assertEqual(photo["modified"], "2025:02:27 09:21:52")
        self.assertEqual(photo["date_assignment"]["source"], "modified_and_filename")
        self.assertEqual(photo["date_assignment"]["filename_time"], "2025-02-27T09:21:52")
        self.assertEqual(photo["date_assignment"]["basis"], "assumed_configured_timezone")
        skipped = {item["key"]: item["reason"] for item in plan["skipped"]}
        self.assertEqual(skipped["Conflicting"], "datum úpravy nesouhlasí s časem v názvu souboru")
        self.assertEqual(skipped["NoMetadata"], "chybí datum pořízení")
        self.assertNotIn(("GET", SOURCE + "/image/JuneA-7!metadata"), self.fixture.calls)
        self.fixture.modified_dates["Lh4pJT7"] = "2025:02:27 09:21:53"
        with self.assertRaisesRegex(AppError, "Lh4pJT7 už neodpovídá plánu"):
            self.apply()
        self.assertFalse(any(method == "POST" for method, _ in self.fixture.calls))
        self.fixture.modified_dates["Lh4pJT7"] = photo["modified"]
        self.assertEqual(self.apply()[0], 0)
        self.assertNotIn("Lh4pJT7", self.fixture.albums[SOURCE])

    def test_configured_progress_ticks_while_second_year_batch_is_waiting(self):
        self.fixture.albums[SOURCE]["JulyA"]["DateTimeOriginal"] = "2025-07-14T12:00:00Z"
        self.plan()
        config = self.directory / "config" / "credentials.toml"
        keys = {"api_key": "test-key", "api_secret": "test-secret",
                "access_token": "test-token", "access_token_secret": "test-token-secret"}
        save_credentials(config, keys)
        with config.open("a", encoding="utf-8") as settings:
            settings.write("progress_interval_seconds = 1\n")
        tick = Event()
        messages = []
        expected = "celkem 2/3 (66.67%) · rok 2025 0/1 (0.00%) · měsíc 2025-07 0/1 (0.00%)"

        def capture(message, **_kwargs):
            messages.append(message)
            if expected in message and sum(expected in previous for previous in messages) == 2:
                tick.set()

        def move(base, uris):
            if uris == [SOURCE + "/image/JulyA-7"]:
                self.assertTrue(tick.wait(4), "periodic progress must print before the API response")
            self.fixture.move_keys(base, uris)
            return response({"Response": {}})

        self.fixture.move_action = move
        with patch("smugmug_monthly.cli.Api.from_credentials", return_value=self.api), \
             patch("smugmug_monthly.cli.confirm", return_value=True), patch("smugmug_monthly.cli.emit", capture):
            code = main(["--config", str(config), "apply", "--plan", str(self.path)])
        self.assertEqual(code, 0)
        self.assertTrue(any("měsíc 2025-07 1/1 (100.00%)" in message for message in messages))

    def test_source_change_after_planning_blocks_all_writes(self):
        self.plan()
        self.fixture.albums[SOURCE]["JuneA"]["DateTimeOriginal"] = "2024-06-17T12:00:00Z"
        with self.assertRaisesRegex(AppError, "neodpovídá plánu"):
            self.apply()
        self.assertFalse(any(method == "POST" for method, _ in self.fixture.calls))

    def test_apply_retries_an_inconsistent_gallery_listing(self):
        self.plan()
        self.fixture.calls.clear()
        request = self.fixture.request
        inconsistent_read = True

        def stale_count(method, url, **kwargs):
            nonlocal inconsistent_read
            reply = request(method, url, **kwargs)
            if (inconsistent_read and urlsplit(url).path == SOURCE
                    and ("GET", SOURCE + "!images") in self.fixture.calls):
                reply.json.return_value["Response"]["Album"]["ImageCount"] += 1
                inconsistent_read = False
            return reply

        with patch.object(self.fixture, "request", side_effect=stale_count):
            code, output = self.apply()
        self.assertEqual(code, 0)
        self.assertIn("zdrojová galerie. Opakuji čtení.", output)
        self.assertEqual(len(self.fixture.moves), 2)

    def test_overlapping_target_appears_after_plan(self):
        self.plan()
        self.fixture.add_node("/api/v2/node/Unexpected", TARGET, "Folder", "2024")
        with self.assertRaisesRegex(AppError, "vznikl po sestavení"):
            self.apply()
        self.assertFalse(any(method == "POST" for method, _ in self.fixture.calls))

    def test_unlisted_source_can_move_into_private_destination(self):
        self.fixture.nodes["/api/v2/node/Source"]["Privacy"] = "Unlisted"
        self.plan()
        self.assertEqual(self.apply()[0], 0)
        self.assertEqual(self.fixture.nodes["/api/v2/node/Source"]["Privacy"], "Unlisted")
        self.assertEqual(self.fixture.nodes["/api/v2/node/New1"]["Privacy"], "Private")

    def test_existing_destination_reports_visibility_mismatch(self):
        folder = self.fixture.add_node("/api/v2/node/Year2024", TARGET, "Folder", "2024")
        folder["Privacy"] = "Unlisted"
        with localized({"language": "en"}):
            with self.assertRaisesRegex(AppError, r"visibility as Unlisted\. Private visibility is required"):
                self.plan()
        self.assertFalse(any(method == "POST" for method, _ in self.fixture.calls))

    def test_inherit_uses_parent_effective_visibility(self):
        self.fixture.nodes[TARGET].update(Privacy="Public", EffectivePrivacy="Unlisted")
        plan = self.plan(target_privacy="inherit")
        self.assertEqual(plan["target_privacy"], {"mode": "inherit", "level": "Unlisted"})
        self.assertEqual(self.apply()[0], 0)
        self.assertEqual([self.fixture.nodes[f"/api/v2/node/New{index}"]["Privacy"] for index in range(3)],
                         ["Unlisted", "Unlisted", "Unlisted"])
        self.assertEqual(self.fixture.nodes[TARGET]["Privacy"], "Public")

    def test_inherit_detects_parent_change_after_confirmation(self):
        self.fixture.nodes[TARGET]["Privacy"] = "Unlisted"
        self.plan(target_privacy="inherit")

        def confirm():
            self.fixture.nodes[TARGET]["Privacy"] = "Public"
            return True

        with self.assertRaisesRegex(AppError, "Public.*Unlisted"):
            self.apply(confirm=confirm)
        self.assertFalse(any(method == "POST" for method, _ in self.fixture.calls))

    def test_inherit_copies_existing_year_visibility_for_new_albums(self):
        self.fixture.nodes[TARGET]["Privacy"] = "Public"
        folder = self.fixture.add_node("/api/v2/node/Year2024", TARGET, "Folder", "2024")
        folder["Privacy"] = "Private"
        plan = self.plan(target_privacy="inherit")
        self.assertEqual(plan["target_privacy"], {"mode": "inherit", "level": "Public",
                                                  "years": {"2024": "Private"}})
        code, output = self.apply()
        self.assertEqual(code, 0)
        self.assertIn("viditelnost Private", output)
        self.assertEqual([self.fixture.nodes[f"/api/v2/node/New{index}"]["Privacy"] for index in range(2)],
                         ["Private", "Private"])

    def test_cli_target_privacy_overrides_configuration_and_is_saved_in_plan(self):
        config = self.directory / "config" / "credentials.toml"
        keys = {"api_key": "test-key", "api_secret": "test-secret",
                "access_token": "test-token", "access_token_secret": "test-token-secret"}
        save_credentials(config, keys)
        with config.open("a", encoding="utf-8") as settings:
            settings.write('target_privacy = "unlisted"\n')
        self.fixture.nodes[TARGET]["Privacy"] = "Public"
        args = ["--config", str(config), "plan", "--source", "Source", "--target", "Android"]
        second = self.path.with_name("override-plan.json")
        with patch("smugmug_monthly.cli.Api.from_credentials", return_value=self.api), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main([*args, "--output", str(self.path)]), 0)
            self.assertEqual(main([*args, "--target-privacy", "public", "--output", str(second)]), 0)
        self.assertEqual(json.loads(self.path.read_bytes())["target_privacy"]["level"], "Unlisted")
        self.assertEqual(json.loads(second.read_bytes())["target_privacy"]["level"], "Public")

    def test_requires_confirmation_and_verified_move_options(self):
        self.plan()
        with self.assertRaisesRegex(AppError, "nebyl potvrzen"):
            self.apply(confirm=lambda: False)
        self.fixture.options_enabled = False
        with self.assertRaisesRegex(AppError, "OPTIONS"):
            self.apply()
        self.assertFalse(any(method == "POST" for method, _ in self.fixture.calls))

    def test_restart_after_creation_response_is_lost(self):
        self.plan()
        self.fixture.create_timeout = True
        with self.assertRaises(ApiError):
            self.apply()
        self.assertEqual(self.fixture.creations, ["2024"])
        code, _ = self.apply()
        self.assertEqual(code, 0)
        self.assertEqual(self.fixture.creations, ["2024", "2024-06", "2024-07"])

    def test_restart_after_partial_write_and_timeout(self):
        self.plan()

        def move_one(base, uris):
            self.fixture.move_keys(base, uris[:1])
            raise requests.Timeout

        self.fixture.move_action = move_one
        with self.assertRaises(ApiError):
            self.apply()
        target = self.fixture.moves[0][0]
        self.assertEqual(self.fixture.calls.count(("GET", target + "!images")), 2)
        record = json.loads(self.path.with_name(self.path.name + ".state.json").read_bytes())["batch"]
        self.assertEqual(record["keys"], ["JuneA", "JuneB"])
        self.fixture.move_action = None
        code, output = self.apply()
        self.assertEqual(code, 0)
        self.assertIn("dříve dokončeno 1", output)
        self.assertEqual(self.fixture.moves[1][1], [SOURCE + "/image/JuneB-7"])

    def test_first_ctrl_c_verifies_current_batch_then_stops(self):
        self.plan()

        def interrupt_after_move(base, uris):
            self.fixture.move_keys(base, uris)
            signal.raise_signal(signal.SIGINT)
            return response({"Response": {}})

        self.fixture.move_action = interrupt_after_move
        code, output = self.apply(size=1)
        self.assertEqual(code, 130)
        self.assertEqual(len(self.fixture.moves), 1)
        self.assertIn("celkem 1/3 (33.33%)", output)
        self.assertIn("zbývá 2", output)
        self.fixture.move_action = None
        self.assertEqual(self.apply()[0], 0)

    def test_second_ctrl_c_exits_even_inside_batch(self):
        code = ("import signal; from smugmug_monthly.apply import StopRequest;"
                "s=StopRequest('/tmp/credentials.toml');signal.signal(signal.SIGINT,s.handle);"
                "signal.raise_signal(signal.SIGINT);signal.raise_signal(signal.SIGINT)")
        run = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=5)
        self.assertEqual(run.returncode, 130)
        self.assertIn("vynucené ukončení", run.stderr.decode())
        self.assertIn("Konfigurace /tmp/credentials.toml", run.stderr.decode())

    def test_page_rejects_foreign_next_url_and_retries_rate_limit(self):
        session = Mock()
        session.request.side_effect = [
            response({}, 429, **{"Retry-After": "9"}),
            response({"Response": {"Pages": {"NextPage": "https://other.invalid/api/v2/node/X!children"},
                                   "Node": [{}]}}),
        ]
        client = Api(session)
        with self.assertRaisesRegex(AppError, "mimo"):
            list(client.pages("/api/v2/node/X!children", "Node"))
        self.assertEqual(session.request.call_count, 2)
        delays = time.sleep.call_args_list
        self.assertGreaterEqual(delays[-1].args[0], 8)

    def test_oauth_verifier_and_private_config(self):
        session = Mock()
        session.fetch_access_token.return_value = {"oauth_token": "fixture-token", "oauth_token_secret": "fixture-secret"}
        values = {"api_key": "fixture-key", "api_secret": "fixture-key-secret"}
        with patch("smugmug_monthly.api.oauth_session", return_value=session) as factory, \
             patch("webbrowser.open", return_value=True), patch("getpass.getpass", return_value="123456"), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            result = authorize(values)
        factory.assert_called_once_with(values, callback_uri="oob")
        self.assertEqual(session.authorization_url.call_args.kwargs, {"Access": "Full", "Permissions": "Modify"})
        self.assertEqual(session.fetch_access_token.call_args.kwargs["verifier"], "123456")
        self.assertNotIn("fixture", output.getvalue())
        config = self.directory / "credentials" / "credentials.toml"
        save_credentials(config, result)
        self.assertEqual(config.stat().st_mode & 0o777, 0o600)
        self.assertEqual(config.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(read_credentials(config), result)
        with config.open("a", encoding="utf-8") as stream:
            stream.write('source = "Source"\ntarget = "Android"\nprogress_interval_seconds = 5\n'
                         'plan_path = "android-plan.json"\n')
        updated = {**result, "access_token": "new-fixture-token"}
        save_credentials(config, updated)
        self.assertEqual(read_credentials(config),
                         {**updated, "source": "Source", "target": "Android", "progress_interval_seconds": 5,
                          "plan_path": "android-plan.json"})
        config.chmod(0o644)
        with self.assertRaisesRegex(AppError, "0600"):
            read_credentials(config)


if __name__ == "__main__":
    unittest.main()
