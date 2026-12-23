# SmugMug Monthly

Python CLI třídí fotky a videa z jedné galerie SmugMug do struktury složka / rok / galerie YYYY-MM. Výchozí příkaz `plan` čte stav účtu a ukládá plán na disk. `apply` přesouvá originální soubory na serveru po potvrzení v terminálu.

## Instalace

Na Linuxu s Pythonem 3.11 nebo novějším spusťte v adresáři projektu:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

## Klíč a přihlášení

Klíč a secret získáte na webu SmugMug. Pokud je už máte, založte místní soubor s právy pouze pro vlastníka. [Získání API klíče](https://api.smugmug.com/api/v2/doc/tutorial/api-key.html)

```bash
config_dir="${XDG_CONFIG_HOME:-$HOME/.config}/smugmug-monthly"
install -d -m 700 "$config_dir"
(umask 077; touch "$config_dir/credentials.toml")
chmod 600 "$config_dir/credentials.toml"
```

### Ukázka souboru `credentials.toml`

Uložte ukázku do `~/.config/smugmug-monthly/credentials.toml` nebo pod `$XDG_CONFIG_HOME`, pokud ho máte nastavený. Nahraďte hodnoty vlastním API klíčem, secretem a odkazy na galerie.

```toml
# Údaje z nastavení API ve SmugMugu
api_key = "VAS_API_KLIC"
api_secret = "VAS_API_SECRET"

# Přístupové údaje do souboru doplní příkaz smugmug-monthly authorize.
# access_token = "VAS_ACCESS_TOKEN"
# access_token_secret = "VAS_ACCESS_TOKEN_SECRET"

# Zdrojová galerie a existující cílová složka
source = "https://www.smugmug.com/app/organize/Android-Auto-Upload"
target = "https://vas-ucet.smugmug.com/Android-Ales"
target_privacy = "private"

# Relativní cesta k plánu se vyhodnocuje vůči adresáři konfigurace.
plan_path = "android-plan.json"
timezone = "Europe/Prague"

# Interval výpisu průběhu v sekundách a maximální počet položek jedné dávky
progress_interval_seconds = 30
batch_size = 100

# Volitelná přepsání jazyka a formátů terminálu
# language = "cs"
# lc_date = "cs_CZ.UTF-8"
# lc_time = "en_GB.UTF-8"
# lc_numeric = "cs_CZ.UTF-8"
```

Spusťte `smugmug-monthly authorize`. CLI otevře prohlížeč. Na stránce SmugMugu se případně přihlaste heslem a kódem z Google Authenticatoru a schvalte přístup **Full / Modify**. SmugMug pak zobrazí samostatný šestimístný kód OAuth. Ten zadejte do terminálu se skrytým vstupem. CLI ověří účet a uloží přístupový token a jeho secret. SmugMug uvádí, že token je platný až do odvolání. [Lokální OAuth 1.0a](https://api.smugmug.com/api/v2/doc/tutorial/authorization.html) · [MFA se SmugMugem](https://www.smugmughelp.com/hc/en-us/articles/19399691642132-Use-multi-factor-authentication-for-my-account)

Cestu k souboru lze změnit globálním přepínačem `--config` před příkazem. Adresář musí mít práva `0700` a soubor `0600`. Alternativně lze předat hodnoty z prostředí jako `SMUGMUG_API_KEY`, `SMUGMUG_API_SECRET`, `SMUGMUG_ACCESS_TOKEN` a `SMUGMUG_ACCESS_TOKEN_SECRET`. Hodnoty z prostředí mají přednost. Soubor s názvem `credentials.toml` pokrývá pravidlo v `.gitignore`.

## Jazyk a místní formáty

CLI má český (`cs`) a anglický (`en`) výstup včetně nápovědy, chyb a potvrzení přesunu. Jazyk lze zvolit pro jeden běh volbou `--language` nebo trvale nastavením `language` v konfiguraci. Jinak se jazyk vybírá podle `LC_ALL`, `LC_MESSAGES` a `LANG`. Seznam `LANGUAGE` má přednost, pokud je vybrané locale jiné než `C` nebo `POSIX`. Pro ostatní jazyky se použije angličtina.

Čas v terminálu se formátuje podle `LC_TIME` a desetinný oddělovač podle `LC_NUMERIC`. Vlastní proměnná aplikace `LC_DATE` umožňuje nastavit datum zvlášť. `LC_ALL` přepisuje jednotlivé proměnné a `LANG` slouží jako výchozí. V konfiguraci lze jednotlivé kategorie přepsat přes `lc_date`, `lc_time` a `lc_numeric`. Pro český formát funguje základní zobrazení i bez nainstalovaného českého locale. Tyto volby platí pro terminál. Strojově čitelný formát plánu a časová zóna pro třídění médií se nemění.

```bash
smugmug-monthly --language en apply --help
```

Překlady používají Python `gettext`. Zdrojové texty jsou česky a anglické překlady jsou v `smugmug_monthly/locale/en/LC_MESSAGES/smugmug_monthly.po`. Český katalog doplňuje skloňování počtů a vestavěné hlášky `argparse`. Po změně zdrojových textů aktualizujte anglický katalog a po úpravě překladů znovu sestavte oba soubory `.mo`. Balíček je obsahuje, takže při běžné instalaci stačí Python.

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

## Plán a přesun

```bash
smugmug-monthly plan
```

`--source` a `--target` mohou jednotlivě přepsat výchozí hodnoty z konfigurace pro jeden běh:

```bash
smugmug-monthly plan \
  --source 'https://www.smugmug.com/app/organize/Android-Auto-Upload' \
  --target 'https://aleszeleny.smugmug.com/Android-Ales' \
  --output android-plan.json
```

Zdroj lze zadat také jako `AlbumKey` a cílovou složku jako `NodeID`. Pokud URL Organizéru nejde jednoznačně dohledat, použijte `AlbumKey` z Live API Browseru. Zdrojová galerie i existující cílová složka musí patřit přihlášenému účtu. Viditelnost zdrojové galerie třídění neomezuje.

`target_privacy` určuje viditelnost cílových ročních složek a měsíčních galerií. Výchozí hodnota je `private`. Další volby jsou `unlisted`, `public` a `inherit`. Pro jeden plán nastavení přepíše například `plan --target-privacy inherit`. Plán uloží zvolený režim i výslednou viditelnost a `apply` použije uložené hodnoty. Starší plány používají `private`.

Nové složky a galerie dostanou požadovanou viditelnost. U existujících cílů ji CLI ověří a při nesouladu zastaví přesun. V režimu `inherit` nová složka převezme účinnou viditelnost cílového kořene a nová galerie převezme účinnou viditelnost roční složky. Změna viditelnosti rodiče mezi plánem a přesunem vyžaduje nový plán. SmugMug API nabízí pro vytvoření uzlu tři explicitní hodnoty viditelnosti. Nastavení hesla a soukromého sdílení CLI neupravuje. [SmugMug Node API](https://api.smugmug.com/api/v2/doc/reference/node.html)

`plan_path` slouží jako výchozí soubor pro oba příkazy. Relativní hodnota se vyhodnotí vůči adresáři konfigurace. Bez nastavení použije CLI `smugmug-plan.json` v aktuálním adresáři. Volby `plan --output` a `apply --plan` přepíší nastavení pro jeden běh a jejich relativní cesty se vyhodnotí vůči aktuálnímu adresáři. Pokud soubor už existuje, `plan` ho chrání před přepsáním.

Pole `created_at` v JSONu obsahuje čas dokončení plánu ve formátu ISO 8601 v UTC. `apply` přijímá i dříve uložené plány bez tohoto pole.

Po kontrole plánu vytvořeného ve výchozí cestě spusťte:

```bash
smugmug-monthly apply
```

U plánu uloženého přes `--output android-plan.json` použijte `smugmug-monthly apply --plan android-plan.json`.

`apply` používá zdroj, cíle a časovou zónu z uloženého plánu. Přesun vyžaduje potvrzení v terminálu slovem `PRESUNOUT` v češtině nebo `MOVE` v angličtině. Vypíše počet položek v plánu, hotové a zbývající položky, právě vytvořené složky a galerie, aktuální cílovou cestu i potvrzené počty. Výchozí dávka má nejvýše 100 položek jedné galerie. Nastavení `batch_size` přijímá celá čísla od 1 do 100. Volba `--batch-size` hodnotu z konfigurace přepíše. Pokud API nepovolí dávkový přesun nebo nelze ověřit výsledek, CLI skončí s chybou.

Výstup uvádí místní datum a čas s posunem vůči UTC. Na začátku a na konci příkazu se vypisuje absolutní cesta ke zvolenému konfiguračnímu souboru. Při startu `plan` a `apply` se zobrazí také zdrojová galerie a cílový kořen.

`plan` vypisuje načítanou stránku zdrojové galerie a počet už načtených položek. U přeskočených médií zobrazí `ImageKey`, důvod a dostupný název souboru na prvním řádku. Na odsazeném řádku vypíše dostupné časy, titulek a odkaz pro otevření položky po přihlášení do SmugMugu. V JSONu jsou u plánovaných i přeskočených položek také URI z API, typ média, formát a stav zpracování, pokud je API poskytne. Chybějící údaje mají hodnotu `null`.

V Organizéru vyhledávejte podle titulku nebo klíčových slov. Dokumentace neuvádí vyhledávání podle `ImageKey`, proto je nejsnazší otevřít odkaz ze seznamu. Název souboru pomůže při řazení nebo při dohledávání originálu. [SmugMug Organizer](https://www.smugmughelp.com/hc/en-us/articles/18212517822484-Organize-my-content)

`apply` načte celý seznam položek zdrojové galerie při spuštění. Těsně před přesunem načte z API čerstvé údaje konkrétních položek dávky. Po přesunu ověří jejich přítomnost v cíli jako originály. Pokud SmugMug vrátí neúplný výsledek dávky, CLI ověří položky podle seznamu cílové galerie. Při nesouladu počtů nebo času poslední změny při čtení seznamu vypíše zjištěný rozdíl a čtení jednou zopakuje. [SmugMug Multi-get](https://api.smugmug.com/api/v2/doc/advanced/multi-get.html)

Od odesílání dávky do ověření výsledku se každých 30 sekund vypisuje počet a procento ověřených přesunů za celý plán, aktuální rok a aktuální měsíc. Nastavení `progress_interval_seconds` přijímá kladný celý počet sekund. Počty zahrnují také přesuny potvrzené při opakovaném spuštění. Uplynulý čas se měří od potvrzení přesunu. Odhad do konce plánu zahrnuje všechny zbývající galerie a vychází od první ověřené dávky z průměrného tempa aktuálního běhu včetně přípravy a ověřování.

První **Ctrl+C** zastaví práci po ověření aktuální dávky nebo právě založeného uzlu. Druhý **Ctrl+C** ukončí program okamžitě s kódem 130. Server přitom může ještě dokončit odeslaný požadavek. Ke zjištění skutečného výsledku spusťte stejný `apply` se stejným plánem a ponechte u něj soubor `.state.json`. CLI přesunuté snímky přeskočí. Pokud SmugMug přijal dávku asynchronně a její výsledek ještě není potvrzen, spusťte `apply` později. Stavové soubory a plán obsahují identifikátory soukromých galerií a snímků.

## Datum pořízení a omezení API

- Měsíc pořízení fotek i videí se určuje z `AlbumImage.DateTimeOriginal` v časové zóně podle nastavení `timezone`. Použijte název z databáze IANA, výchozí je `Europe/Prague`. Čas s uvedeným posunem, včetně `Z` a `+00:00`, CLI převede do zvolené zóny. Pokud posun chybí, CLI použije datum a čas jako místní údaj v této zóně. Rozhodnutí uloží k položce v `date_assignment` s hodnotou `api_offset` nebo `assumed_configured_timezone`, použitou zónou a místním časem. Položka bez platného data a času pořízení zůstane ve zdroji. [Ukázka polí AlbumImage](https://api.smugmug.com/api/v2/album/SJT3DX/image/jPPKD2c-1)
- Když `DateTimeOriginal` chybí a název odpovídá formátu `IMG_YYYYMMDD_HHMMSS[mmm]` nebo `VID_YYYYMMDD_HHMMSS[mmm]`, CLI načte `DateTimeModified` z metadat souboru. Zařadí položku jen při shodě času v obou údajích na sekundu. Hodnotu `modified` a čas z názvu uloží do plánu s označením `modified_and_filename`. `apply` shodu znovu ověří před přesunem. [Metadata v API](https://api.smugmug.com/api/v2/album/SJT3DX/image/jPPKD2c) · [Pole DateTimeModified](https://pkg.go.dev/github.com/bzimmer/smugmug#ImageMetadata)
- Čas nahrání slouží k dohledání a kontrole médií. Společný čas nahrání může spojovat soubory pořízené v různých dnech nebo časových pásmech, například při prvním importu nebo po výpadku připojení.
- Dávkový přesun používá `POST /api/v2/album/{AlbumKey}!moveimages` s formulářovým polem `MoveUris` obsahujícím seznam URI zdrojových snímků oddělených čárkou. Tento formát dokládá komunitní klient. `apply` před zápisem vyžaduje, aby SmugMug potvrzoval operaci a parametr přes čtecí `OPTIONS`. Chování na soukromém účtu zatím nebylo ověřeno. [Dávkový klient](https://www.rubydoc.info/gems/photo-helper/0.5.2/SmugmugAPI#move_images-instance_method) · [SmugMug OPTIONS](https://api.smugmug.com/api/v2/doc/advanced/options.html)
- SmugMug popisuje automatické nahrávání Androidu, ale neuvádí, zda se stejný soubor po přesunu nebo smazání znovu nahraje. Po schválení plánu lze přesun ověřit na jedné fotce, která zůstane v telefonu, při zapnutém Auto Upload. [SmugMug pro Android](https://www.smugmughelp.com/hc/en-us/articles/18212153648404-SmugMug-s-Android-app)

## Testy bez účtu

```bash
python -m unittest discover -s tests -v
```

Ukázku skutečného výstupu příkazu `plan` nad simulovanou galerií vypíše:

```bash
SMUGMUG_SHOW_FIXTURE_PLAN=1 python -m unittest discover -s tests -k plan_command
```
