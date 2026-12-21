import argparse
import logging
import sys
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfoNotFoundError

from .i18n import LANGUAGES, localized, tr
from .api import Api, authorize
from .apply import apply_plan
from .organizer import ZONE, account, display_path, make_plan, show_plan
from .output import emit, timestamped
from .storage import (BATCH_SIZE_FIELD, DEFAULT_BATCH_SIZE, DEFAULT_PROGRESS_INTERVAL, MAX_BATCH_SIZE,
                      PLAN_PATH_FIELD, PROGRESS_FIELD, TARGET_PRIVACY_FIELD, TARGET_PRIVACY_MODES, AppError,
                      PlanExists, config_path, credentials, read_credentials, save_credentials, write_json)


def batch_size(value):
    count = int(value)
    if not 1 <= count <= MAX_BATCH_SIZE:
        raise argparse.ArgumentTypeError(
            tr("velikost dávky musí být od 1 do {MAX_BATCH_SIZE}").format(MAX_BATCH_SIZE=MAX_BATCH_SIZE))
    return count


def global_options(command):
    command.add_argument("--config", type=Path, help=tr("cesta k místní konfiguraci"))
    command.add_argument("--language", choices=LANGUAGES, help=tr("jazyk výstupu (přepíše konfiguraci)"))


def parser():
    command = argparse.ArgumentParser(prog="smugmug-monthly", description=tr("Třídění fotek a videí podle měsíce pořízení"))
    global_options(command)
    subcommands = command.add_subparsers(dest="command", required=True)
    subcommands.add_parser("authorize", help=tr("místní autorizace SmugMug"))
    plan = subcommands.add_parser("plan", help=tr("čtecí plán přesunu"))
    plan.add_argument("--source", help=tr("URL nebo AlbumKey zdrojové galerie (přepíše konfiguraci)"))
    plan.add_argument("--target", help=tr("URL nebo NodeID cílové složky (přepíše konfiguraci)"))
    plan.add_argument("--target-privacy", choices=TARGET_PRIVACY_MODES,
                      help=tr("viditelnost cíle (přepíše target_privacy z konfigurace)"))
    plan.add_argument("--output", type=Path, help=tr("výstupní soubor (přepíše plan_path z konfigurace)"))
    apply = subcommands.add_parser("apply", help=tr("spuštění schváleného plánu"))
    apply.add_argument("--plan", type=Path, help=tr("vstupní plán (přepíše plan_path z konfigurace)"))
    apply.add_argument("--batch-size", type=batch_size,
                       help=tr("velikost dávky (přepíše batch_size z konfigurace, výchozí {DEFAULT_BATCH_SIZE})")
                       .format(DEFAULT_BATCH_SIZE=DEFAULT_BATCH_SIZE))
    return command


def confirm():
    if not sys.stdin.isatty():
        raise AppError(tr("Potvrzení přesunu vyžaduje interaktivní terminál."))
    keyword = tr("PRESUNOUT")
    prompt = tr("Pro spuštění přesunu napište {keyword}: ").format(keyword=keyword)
    return input(timestamped(prompt)).strip() == keyword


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


def run(options, config, settings):
    values = credentials(config, authorize=options.command == "authorize", settings=settings)
    if options.command == "authorize":
        values = authorize(values)
    if options.command == "plan":
        source = (options.source if options.source is not None else values.get("source", "")).strip()
        target = (options.target if options.target is not None else values.get("target", "")).strip()
        if not source or not target:
            raise AppError(tr("Zadejte source a target v konfiguraci nebo přes --source a --target."))
        emit(tr("Zdrojová galerie {source} · cílový kořen {target}").format(
            source=display_reference(source), target=display_reference(target)))
        output = plan_path(options.output, values, config)
        if output.exists() or output.is_symlink():
            raise PlanExists(output)
    api = Api.from_credentials(values)
    try:
        if options.command == "authorize":
            account(api)
            save_credentials(config, values)
            emit(tr("Autorizace účtu SmugMug byla ověřena a bezpečně uložena."))
        elif options.command == "plan":
            privacy = options.target_privacy or values.get(TARGET_PRIVACY_FIELD, "private")
            plan = make_plan(api, source, target, timezone_name=values.get("timezone", ZONE),
                             target_privacy=privacy, emit=emit)
            write_json(output, plan, replace=False)
            show_plan(plan, emit=emit)
            emit(tr("Plán uložen do {output}").format(output=output))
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
    with localized({}):
        preliminary = argparse.ArgumentParser(prog="smugmug-monthly", add_help=False, allow_abbrev=False)
        global_options(preliminary)
        defaults, args = preliminary.parse_known_args(args)
        config = (defaults.config or config_path()).expanduser().absolute()
        try:
            settings = read_credentials(config)
        except (AppError, OSError):
            # Help stays available. A command reports the configuration error in its selected language.
            settings = None
    with localized(settings or {}, language=defaults.language):
        if not args or args[0].split("=", 1)[0] in {"--source", "--target", "--target-privacy", "--output"}:
            args.insert(0, "plan")
        return run_command(parser().parse_args(args), config, settings)


def run_command(options, config, settings):
    emit(tr("Start {command} · konfigurace {config}").format(command=options.command, config=config))
    try:
        return run(options, config, settings)
    except (KeyboardInterrupt, EOFError):
        emit(tr("Příkaz přerušen."))
        return 130
    except AppError as error:
        emit(tr("Chyba: {error}").format(error=error), error=True)
    except ZoneInfoNotFoundError:
        emit(tr("Chyba: časová zóna nebyla nalezena. Zkontrolujte název IANA (např. Europe/Prague) a data tzdata."),
             error=True)
    except (KeyError, TypeError, ValueError, AttributeError):
        emit(tr("Chyba: neočekávaný formát plánu, konfigurace nebo odpovědi SmugMug."), error=True)
    except OSError:
        emit(tr("Chyba: nelze číst nebo uložit místní soubor. Zkontrolujte cestu a práva."), error=True)
    finally:
        emit(tr("Konec {command} · konfigurace {config}").format(command=options.command, config=config))
    return 1
