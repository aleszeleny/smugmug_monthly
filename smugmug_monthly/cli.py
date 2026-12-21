import argparse
import logging
import sys
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfoNotFoundError

from .api import Api, authorize
from .apply import apply_plan
from .organizer import ZONE, account, display_path, make_plan, show_plan
from .output import emit, timestamped
from .storage import (BATCH_SIZE_FIELD, DEFAULT_BATCH_SIZE, DEFAULT_PROGRESS_INTERVAL, MAX_BATCH_SIZE,
                      PLAN_PATH_FIELD, PROGRESS_FIELD, AppError, PlanExists, config_path, credentials,
                      save_credentials, write_json)


def batch_size(value):
    count = int(value)
    if not 1 <= count <= MAX_BATCH_SIZE:
        raise argparse.ArgumentTypeError(f"velikost dávky musí být od 1 do {MAX_BATCH_SIZE}")
    return count


def parser():
    command = argparse.ArgumentParser(prog="smugmug-monthly", description="Třídění fotek a videí podle měsíce pořízení")
    command.add_argument("--config", type=Path, help="cesta k místní konfiguraci")
    subcommands = command.add_subparsers(dest="command", required=True)
    subcommands.add_parser("authorize", help="místní autorizace SmugMug")
    plan = subcommands.add_parser("plan", help="čtecí plán přesunu")
    plan.add_argument("--source", help="URL nebo AlbumKey zdrojové galerie (přepíše konfiguraci)")
    plan.add_argument("--target", help="URL nebo NodeID soukromé cílové složky (přepíše konfiguraci)")
    plan.add_argument("--output", type=Path, help="výstupní soubor (přepíše plan_path z konfigurace)")
    apply = subcommands.add_parser("apply", help="spuštění schváleného plánu")
    apply.add_argument("--plan", type=Path, help="vstupní plán (přepíše plan_path z konfigurace)")
    apply.add_argument("--batch-size", type=batch_size,
                       help=f"velikost dávky (přepíše batch_size z konfigurace, výchozí {DEFAULT_BATCH_SIZE})")
    return command


def confirm():
    if not sys.stdin.isatty():
        raise AppError("Potvrzení přesunu vyžaduje interaktivní terminál.")
    return input(timestamped("Pro spuštění přesunu napište PRESUNOUT: ")).strip() == "PRESUNOUT"


def display_reference(value):
    uri = urlsplit(value)
    if uri.scheme and uri.hostname:
        return display_path(f"{uri.scheme}://{uri.hostname}{uri.path}")
    return display_path(uri.path)


def plan_path(override, values, config):
    if override is not None:
        return override.expanduser().absolute()
    if PLAN_PATH_FIELD in values:
        return config.parent / Path(values[PLAN_PATH_FIELD]).expanduser()
    return Path.cwd() / "smugmug-plan.json"


def run(options, config):
    values = credentials(config, authorize=options.command == "authorize")
    if options.command == "authorize":
        values = authorize(values)
    if options.command == "plan":
        source = (options.source if options.source is not None else values.get("source", "")).strip()
        target = (options.target if options.target is not None else values.get("target", "")).strip()
        if not source or not target:
            raise AppError("Zadejte source a target v konfiguraci nebo přes --source a --target.")
        emit(f"Zdrojová galerie {display_reference(source)} · cílový kořen {display_reference(target)}")
        output = plan_path(options.output, values, config)
        if output.exists() or output.is_symlink():
            raise PlanExists(output)
    api = Api.from_credentials(values)
    try:
        if options.command == "authorize":
            account(api)
            save_credentials(config, values)
            emit("Autorizace účtu SmugMug byla ověřena a bezpečně uložena.")
        elif options.command == "plan":
            plan = make_plan(api, source, target, timezone_name=values.get("timezone", ZONE), emit=emit)
            write_json(output, plan, replace=False)
            show_plan(plan, emit=emit)
            emit(f"Plán uložen do {output}")
        else:
            path = plan_path(options.plan, values, config)
            api.report_wait = emit
            size = options.batch_size if options.batch_size is not None else values.get(BATCH_SIZE_FIELD, DEFAULT_BATCH_SIZE)
            return apply_plan(api, path.resolve(), size, confirm, emit, config=config,
                              progress_interval=values.get(PROGRESS_FIELD, DEFAULT_PROGRESS_INTERVAL))
    finally:
        api.session.close()
    return 0


def main(args=None):
    logging.getLogger("requests_oauthlib").disabled = True
    # In particular, OAuth1Session's debug logging can include the token response.
    for name in ("requests_oauthlib.oauth1_session", "requests_oauthlib.oauth1_auth", "oauthlib", "urllib3"):
        logging.getLogger(name).setLevel(logging.WARNING)
    args = list(sys.argv[1:] if args is None else args)
    start = 2 if args[:1] == ["--config"] else 1 if args and args[0].startswith("--config=") else 0
    if len(args) == start or (len(args) > start and args[start].split("=", 1)[0] in {"--source", "--target", "--output"}):
        args.insert(start, "plan")
    options = parser().parse_args(args)
    config = (options.config or config_path()).expanduser().absolute()
    emit(f"Start {options.command} · konfigurace {config}")
    try:
        return run(options, config)
    except (KeyboardInterrupt, EOFError):
        emit("Příkaz přerušen.")
        return 130
    except AppError as error:
        emit(f"Chyba: {error}", error=True)
    except ZoneInfoNotFoundError:
        emit("Chyba: časová zóna nebyla nalezena. Zkontrolujte název IANA (např. Europe/Prague) a data tzdata.",
             error=True)
    except (KeyError, TypeError, ValueError, AttributeError):
        emit("Chyba: neočekávaný formát plánu, konfigurace nebo odpovědi SmugMug.", error=True)
    except OSError:
        emit("Chyba: nelze číst nebo uložit místní soubor. Zkontrolujte cestu a práva.", error=True)
    finally:
        emit(f"Konec {options.command} · konfigurace {config}")
    return 1
