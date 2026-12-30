# Herohero pro Kodi

Neoficiální doplněk pro [Kodi](https://kodi.tv), který zpřístupňuje obsah z [herohero.co](https://herohero.co): váš feed, sledované tvůrce, předplatné, objevování nových tvůrců a přehrávání jejich videí a podcastů.

> Doplněk není nijak spojený se společností Herohero ani jí schválený.

## Funkce

- **Přihlášení e-mailem a heslem**, včetně dvoufázového ověření přes ověřovací aplikaci
- **Hlavní nabídka podle webu:** Domů (feed), Pokračovat ve sledování, Sledované, Předplatné, Uložené příspěvky, Historie sledování, Objevovat, Hledat
- **Objevovat:** Nejnavštěvovanější, Nové a rostoucí, Oblíbené u fanoušků, Vyzkoušet zdarma, Doporučené příspěvky a kategorie (Zábava, Sport, …)
- **Stránka tvůrce:** nejnovější, nejoblíbenější a nejstarší příspěvky, s postupným načítáním dalších stránek
- **Přehrávání:** videa (HLS, volitelně přes InputStream Adaptive), audio/podcasty, příspěvky s více videi a vložená YouTube videa (přes doplněk YouTube)
- **Synchronizace průběhu sledování s webem v obou směrech:** pokračování tam, kde jste skončili, ukazatel průběhu a značka „zhlédnuto“
- **Kontextové menu:** Sledovat / Přestat sledovat, Uložit / Odebrat z uložených, Přejít na tvůrce, Obnovit
- **Mezipaměť na disku** pro rychlejší procházení, s nastavitelnou dobou platnosti
- Zamčené příspěvky (bez předplatného) se dají zobrazit se značkou [zamčeno], nebo úplně skrýt
- Lokalizace: čeština a angličtina

## Požadavky

- Kodi 19 (Matrix) nebo novější
- `script.module.requests` (nainstaluje se automaticky)
- volitelně `inputstream.adaptive` (doporučeno pro přehrávání videí) a `plugin.video.youtube`

## Instalace

1. Stáhněte `plugin.video.herohero.co-<verze>.zip` z [Releases](../../releases).
2. V Kodi povolte **Nastavení → Systém → Doplňky → Neznámé zdroje**.
3. **Doplňky → Instalovat ze ZIP souboru** a vyberte stažený soubor.
4. Otevřete doplněk a zvolte **Přihlásit se (otevřít nastavení)**. Zadejte e-mail a heslo, případně i kód z ověřovací aplikace.

Bez přihlášení funguje sekce Objevovat a hledání tvůrců. Obsah pro předplatitele vyžaduje přihlášení.

## Nastavení

| Sekce | Volby |
|---|---|
| Účet | e-mail, heslo, Přihlásit se, Odhlásit se, stav přihlášení |
| Obsah | jazyk sekce Objevovat, počet položek na stránku, zamčené příspěvky, InputStream Adaptive, synchronizace průběhu, automatické přehrání dalšího videa, šířka náhledů |
| Mezipaměť | zapnutí, doba platnosti pro feedy a pro Objevovat, vymazání |

Zobrazení seznamů (např. Široký seznam) zvolte v Kodi v bočním menu (šipka doleva). Kodi si ho zapamatuje pro všechny seznamy doplňku.

Volba **Po skončení videa přehrát další** je ve výchozím stavu vypnutá: po skončení videa se nic dalšího nespustí, ať by ho spouštělo cokoli (volba Kodi *Automaticky přehrát další video* nebo *Automaticky přehrát další skladbu*, fronta přehrávání…). Po zapnutí se doplněk řídí chováním Kodi.

## Jak to funguje

Web herohero.co je jednostránková aplikace. Obsah si načítá z vlastního GraphQL API a HTML stránky jsou jen prázdné kostry. Doplněk proto nečte HTML, ale volá stejná API jako web:

- přihlášení: Firebase (`signInWithPassword`, u dvoufázového ověření `mfaSignIn:finalize`), pak `POST /auth/v1/firebase/verify`. Relace je v cookies a obnovuje se přes `/auth/v1/oauth/refresh`.
- obsah: `POST https://svc-prod.herohero.co/graphql/`
- průběh sledování: mutace `assetTimestampUpdate`, kterou posílá služba na pozadí během přehrávání

Heslo je uložené v nastavení Kodi (`userdata/addon_data/plugin.video.herohero.co/settings.xml`) a relace v `session.json` a `cookies.lwp` ve stejné složce.

## Struktura projektu

```
addon.xml                 metadata doplňku, verze, changelog
default.py                vstupní bod doplňku (menu, výpisy, přehrávání)
service.py                vstupní bod služby na pozadí (synchronizace průběhu)
resources/lib/api.py      klient Herohero API (přihlášení, GraphQL), nezávislý na Kodi
resources/lib/plugin.py   menu, výpisy, kontextové menu, přehrávání
resources/lib/service.py  sledování přehrávání a odesílání průběhu
resources/lib/cache.py    souborová mezipaměť s expirací
resources/settings.xml    nastavení
resources/language/       překlady (en_gb, cs_cz)
build.py                  sestavení instalačního ZIPu
```

## Sestavení

```sh
python build.py
```

Vytvoří `dist/plugin.video.herohero.co-<verze>.zip` s verzí podle `addon.xml`. Do ZIPu jdou jen soubory doplňku.

Nová verze: zvyšte `version` a doplňte `<news>` v `addon.xml`, pushněte a vydejte GitHub release s tagem `v<verze>`. ZIP se sestaví a přiloží sám a aktualizuje se i [Kodi repozitář](https://github.com/mikromcz/repository.mikrom).

## Licence

[MIT](LICENSE)
