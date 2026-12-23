# SmugMug Monthly

[Česká verze](README_cz.md)

This Python CLI organizes photos and videos from one SmugMug gallery into a folder, with a subfolder for each year and galleries named `YYYY-MM`. The default command, `plan`, reads the current state of the account and saves a plan to disk. The `apply` command moves the original files on the server after you confirm the move in the terminal.

## Installation

On Linux with Python 3.11 or later, run the following from the project directory.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

## API credentials and authorization

Get an API key and secret from SmugMug, then create a local credentials file with owner-only permissions. [Get an API key](https://api.smugmug.com/api/v2/doc/tutorial/api-key.html)

```bash
config_dir="${XDG_CONFIG_HOME:-$HOME/.config}/smugmug-monthly"
install -d -m 700 "$config_dir"
(umask 077; touch "$config_dir/credentials.toml")
chmod 600 "$config_dir/credentials.toml"
```

### Example `credentials.toml`

Save this example to `~/.config/smugmug-monthly/credentials.toml` or to `$XDG_CONFIG_HOME/smugmug-monthly/credentials.toml` if you have set `XDG_CONFIG_HOME`. Replace the API key, secret, and SmugMug URLs with your own.

```toml
# Credentials from your SmugMug API settings
api_key = "YOUR_API_KEY"
api_secret = "YOUR_API_SECRET"

# The smugmug-monthly authorize command adds these credentials to the file.
# access_token = "YOUR_ACCESS_TOKEN"
# access_token_secret = "YOUR_ACCESS_TOKEN_SECRET"

# Source gallery and existing target folder
source = "https://www.smugmug.com/app/organize/Android-Auto-Upload"
target = "https://your-account.smugmug.com/Android-Ales"
target_privacy = "private"

# Relative plan paths are resolved from the configuration directory.
plan_path = "android-plan.json"
timezone = "Europe/Prague"

# Progress reporting interval in seconds and maximum number of items per batch
progress_interval_seconds = 30
batch_size = 100

# Optional overrides for the terminal language and formats
# language = "cs"
# lc_date = "cs_CZ.UTF-8"
# lc_time = "en_GB.UTF-8"
# lc_numeric = "cs_CZ.UTF-8"
```

Run `smugmug-monthly authorize` to open a browser. Sign in to SmugMug if prompted, using your password and Google Authenticator code as required, then grant **Full / Modify** access. SmugMug displays a separate six-digit OAuth code. Enter it at the terminal prompt, which hides your input. The CLI verifies the account and saves the access token and its secret. SmugMug states that the token remains valid until revoked. [Local OAuth 1.0a](https://api.smugmug.com/api/v2/doc/tutorial/authorization.html) · [SmugMug multi-factor authentication](https://www.smugmughelp.com/hc/en-us/articles/19399691642132-Use-multi-factor-authentication-for-my-account)

To use a different file, pass the global `--config` option before the command. The directory must have permissions `0700` and the file must have permissions `0600`. You can also set `SMUGMUG_API_KEY`, `SMUGMUG_API_SECRET`, `SMUGMUG_ACCESS_TOKEN`, and `SMUGMUG_ACCESS_TOKEN_SECRET` in the environment. Environment values take precedence. The repository's `.gitignore` covers files named `credentials.toml`.

## Language and locale formats

The CLI provides Czech (`cs`) and English (`en`) output, including help, errors, and the move confirmation prompt. Set `--language` for one run or `language` in the configuration. By default, the CLI selects the language using `LC_ALL`, `LC_MESSAGES`, and `LANG`. The `LANGUAGE` list takes precedence when the selected locale is neither `C` nor `POSIX`. English is the fallback for other languages.

The terminal uses `LC_TIME` for time formatting and `LC_NUMERIC` for the decimal separator. The application-specific `LC_DATE` variable lets you set the date format separately. `LC_ALL` overrides individual locale variables, and `LANG` serves as the default. The configuration keys `lc_date`, `lc_time`, and `lc_numeric` can override each category. Basic Czech formatting works even without a Czech locale installed. These settings apply to terminal output. The plan's machine-readable format and the time zone used to organize media are configured independently.

```bash
smugmug-monthly --language en apply --help
```

Translations use Python's `gettext`. Source strings are in Czech, and English translations are in `smugmug_monthly/locale/en/LC_MESSAGES/smugmug_monthly.po`. The Czech catalog provides plural forms and translations for built-in `argparse` messages. When source strings change, update the English catalog. After editing translations, rebuild both `.mo` files. The package includes them, so a regular installation only requires Python.

```bash
catalog_dir=smugmug_monthly/locale
template=$(mktemp)
xgettext --language=Python --from-code=UTF-8 --keyword=tr --keyword=N_ \
  --keyword=ngettext:1,2 -o "$template" smugmug_monthly/*.py
msgmerge --update --backup=none "$catalog_dir/en/LC_MESSAGES/smugmug_monthly.po" "$template"
rm "$template"
for lang in cs en; do
  catalog="$catalog_dir/$lang/LC_MESSAGES/smugmug_monthly"
  msgfmt --check-format -o "$catalog.mo" "$catalog.po"
done
```

## Planning and moving media

```bash
smugmug-monthly plan
```

Use `--source` and `--target` to override either configuration value for one run.

```bash
smugmug-monthly plan \
  --source 'https://www.smugmug.com/app/organize/Android-Auto-Upload' \
  --target 'https://your-account.smugmug.com/Android-Ales' \
  --output android-plan.json
```

You can also specify the source as an `AlbumKey` and the target folder as a `NodeID`. If the Organizer URL does not uniquely identify the source, use the `AlbumKey` from the Live API Browser. The authenticated account must own both the source gallery and the existing target folder. The source gallery can have any visibility setting.

`target_privacy` controls the visibility of target year folders and monthly galleries. It defaults to `private` and also accepts `unlisted`, `public`, and `inherit`. Use `plan --target-privacy inherit`, for example, to override the setting for one plan. The plan stores both the selected mode and the resolved visibility, and `apply` uses those saved values. Older plans use `private`.

New folders and galleries receive the requested visibility. For existing destinations, the CLI checks their visibility and stops the move if it differs from the plan. With `inherit`, a new year folder takes the effective visibility of the target root, and a new gallery takes the effective visibility of its year folder. If a parent node's visibility changes between planning and applying, create a new plan. The SmugMug API accepts three explicit visibility values when creating a node. Passwords and private sharing are managed in SmugMug. [SmugMug Node API](https://api.smugmug.com/api/v2/doc/reference/node.html)

`plan_path` sets the default plan file for both commands. Relative values are resolved from the configuration directory. If the setting is absent, the CLI uses `smugmug-plan.json` in the current directory. Use `plan --output` or `apply --plan` to override the path for one run. Relative paths passed with these options are resolved from the current directory. The `plan` command protects existing files from being overwritten.

The JSON field `created_at` records when the plan was completed as an ISO 8601 timestamp in UTC. The `apply` command also accepts older plans without this field.

Review the plan, then run the following if you saved it to the default path.

```bash
smugmug-monthly apply
```

For a plan saved with `--output android-plan.json`, run `smugmug-monthly apply --plan android-plan.json`.

`apply` uses the source, destinations, and time zone from the saved plan. To confirm the move in the terminal, type `MOVE` in English or `PRESUNOUT` in Czech. The CLI reports how many items are in the plan, how many are complete and remaining, which folders and galleries it has created, the current destination path, and the verified counts. By default, each batch contains up to 100 items for a single gallery. The `batch_size` setting accepts integers from 1 to 100, and `--batch-size` overrides it for one run. The CLI exits with an error if the API disallows batch moves or the result cannot be verified.

The output shows the local date and time with the UTC offset. Each command prints the absolute path to the selected configuration file at the start and end. The `plan` and `apply` commands also print the source gallery and target root at startup.

`plan` reports which page of the source gallery it is loading and how many items it has loaded so far. For each skipped item, the first line shows its `ImageKey`, the reason it was skipped, and the filename when available. An indented line shows available timestamps, the title, and a link that opens the item after you sign in to SmugMug. For both planned and skipped items, the JSON also includes API URIs, media type, format, and processing state when available. Missing fields are set to `null`.

Search the Organizer by title or keyword. For an `ImageKey`, open the link from the plan output. The filename can help you sort items or locate the original file. [SmugMug Organizer](https://www.smugmughelp.com/hc/en-us/articles/18212517822484-Organize-my-content)

`apply` loads the full list of source gallery items at startup. Just before moving a batch, it fetches fresh details for those items from the API. After the move, it verifies that they are present in the destination as originals. If SmugMug returns an incomplete batch result, the CLI checks the items against the destination gallery listing. If the item count or last-modified timestamp differs during a listing read, the CLI reports the discrepancy and retries the read once. [SmugMug Multi-get](https://api.smugmug.com/api/v2/doc/advanced/multi-get.html)

From batch submission through verification, the CLI reports the number and percentage of verified moves every 30 seconds for the entire plan, the current year, and the current month. Set `progress_interval_seconds` to any positive integer to change the interval. The counts include moves confirmed when resuming a run. Elapsed time is measured from the move confirmation. After the first verified batch, the estimated time remaining covers all remaining galleries and uses the current run's average pace, including preparation and verification.

Press **Ctrl+C** once to stop after the current batch or newly created node is verified. Press **Ctrl+C** again to exit immediately with status 130. The server may still complete a submitted request. To check the outcome, rerun `apply` with the same plan and keep its companion `.state.json` file. The CLI skips items that have already moved. If SmugMug accepted the batch asynchronously and the outcome is still pending, run `apply` again later. The plan and state files contain identifiers for private galleries and images.

## Capture dates and API limitations

- The CLI determines the capture month for photos and videos from `AlbumImage.DateTimeOriginal`, using the IANA time zone set in `timezone`. The default is `Europe/Prague`. The CLI converts timestamps with an explicit offset, including `Z` and `+00:00`, to the configured zone. It treats timestamps without an offset as local time in that zone. Each item's `date_assignment` records the method (`api_offset` or `assumed_configured_timezone`), time zone, and local timestamp. Items without a valid capture timestamp remain in the source gallery. [AlbumImage field example](https://api.smugmug.com/api/v2/album/SJT3DX/image/jPPKD2c-1)
- If `DateTimeOriginal` is missing and the filename matches `IMG_YYYYMMDD_HHMMSS[mmm]` or `VID_YYYYMMDD_HHMMSS[mmm]`, the CLI reads `DateTimeModified` from the file metadata. It schedules a move only if the two timestamps agree to the second. The plan stores the `modified` value and the filename timestamp under the method `modified_and_filename`. The `apply` command checks the match again before moving the item. [API metadata](https://api.smugmug.com/api/v2/album/SJT3DX/image/jPPKD2c) · [DateTimeModified field](https://pkg.go.dev/github.com/bzimmer/smugmug#ImageMetadata)
- Upload timestamps help locate and review media. A shared upload time can group files captured on different days or in different time zones, for example after an initial import or a connection outage.
- Batch moves use `POST /api/v2/album/{AlbumKey}!moveimages` with the `MoveUris` form field set to a comma-separated list of source image URIs. A community client documents this format. Before sending the write request, `apply` requires SmugMug to confirm the operation and parameter through a read-only `OPTIONS` request. Behavior on a private account is still unverified. [Community batch client](https://www.rubydoc.info/gems/photo-helper/0.5.2/SmugmugAPI#move_images-instance_method) · [SmugMug OPTIONS](https://api.smugmug.com/api/v2/doc/advanced/options.html)
- SmugMug documents Android Auto Upload. Whether it uploads the same file again after a move or deletion remains an open question. To check after approving the plan, try moving one photo that remains on the phone with Auto Upload enabled. [SmugMug for Android](https://www.smugmughelp.com/hc/en-us/articles/18212153648404-SmugMug-s-Android-app)

## Tests without a SmugMug account

```bash
python -m unittest discover -s tests -v
```

To print actual `plan` output for a simulated gallery, run the following.

```bash
SMUGMUG_SHOW_FIXTURE_PLAN=1 python -m unittest discover -s tests -k plan_command
```
