# FEsocials

Eén database voor wat er speelt rond onderwerpen waar je LinkedIn-posts over wilt maken. De eerste watch is netcongestie: nieuws, Reddit en openbare LinkedIn-verwijzingen komen in `data/signals.db`. `data/brief.md` zet daar haakjes, een vraag en de bronnen onder.

Reddit blokkeert verzoeken die niet uit een browser komen. Subreddits worden als groep gelezen via Arctic Shift, een openbare index van dezelfde posts. Een bredere trefwoordzoektocht gaat via PullPush als die index niet te veel verzoeken afwijst. Scrapling doet die verzoeken. De links in de brief wijzen terug naar de thread op reddit.com. De index loopt soms weken of maanden achter. De brief laat die threads dan toch zien, met de datum erbij.

`linkedin_scraper` komt er alleen bij als je zelf bent ingelogd en berichten van bedrijfspagina's of gevolgde profielen wilt meenemen. Van profielen worden alleen de openbare posts en reposts gelezen (zie 'Profielen volgen'), geen profielgegevens of berichten. Er wordt geen wachtwoord opgeslagen.

## Installeren

Scrapling ondersteunt nog geen Python 3.14. Op deze machine is 3.13 de versie die je nodig hebt.

```bash
python3.13 -m venv .venv
source .venv/bin/activate
pip install -e .
```

## Draaien

```bash
python -m fesocials run
python -m fesocials brief
python -m fesocials slack
python -m fesocials signals
```

`run` schrijft nieuwe signalen weg en ververst de brief. `brief` print hem. Een tweede run werkt bestaande links bij en telt ze niet nog een keer als nieuw.

Elke dag om 07:15 draait dezelfde run vanzelf via een macOS-agendataak. Installeren (eenmalig):

```bash
cp schedule/nl.fesocials.daily.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/nl.fesocials.daily.plist
```

De paden in de plist wijzen naar deze map. Staat het project elders, pas ze dan aan. De Mac moet aan staan of wakker worden; een gemiste run draait bij het ontwaken. De uitvoer komt in `data/daily.log`. Daarvoor moet de LinkedIn-sessie nog geldig zijn. Is die verlopen, dan staat de fout in dat log en haalt de run de rest (nieuws en Reddit) wel op.

Alleen één bron of één onderwerp:

```bash
python -m fesocials run --only news,reddit
python -m fesocials run --topic netcongestie
python -m fesocials brief --days 7
```

## Posts naar Slack

`fesocials slack` maakt van elke haak één post en stuurt die naar een Slack-kanaal. `run` doet dat ook, zodra de webhook er is. Zonder webhook schrijft het commando de posts naar `data/posts.md` en stopt daar.

Met `slack.legacy_posts: false` in `config.yaml` (nu zo ingesteld) stuurt `run` deze sjabloonposts niet meer naar Slack. Het losse commando `fesocials slack` werkt nog wel. De postconcepten van `fesocials content` zijn hier los van.

De webhook is een adres dat Slack je geeft. Plak die URL op één regel in `data/slack_webhook.txt`. Die file blijft lokaal.

1. Ga naar https://api.slack.com/apps en kies Create New App, From scratch. Geef de app een naam en kies je workspace.
2. Open Incoming Webhooks en zet die aan.
3. Kies Add New Webhook to Workspace en daarna het kanaal.
4. Kopieer de URL die begint met `https://hooks.slack.com/services/`.
5. Plak die in `data/slack_webhook.txt`.
6. Draai `python -m fesocials slack`.

In het kanaal komt eerst een kop met het aantal posts. Daarna één bericht per post: de tekst in een blok dat je kunt kopiëren, en daaronder de bron.

## Postconcepten voor Friday Energy (Discover, Trust, Buy)

Uit de verzamelde input maakt `fesocials content` drie LinkedIn-concepten per week: dinsdag Discover, donderdag Trust, vrijdag Buy (of Discover in cyclusweek 3). Ze komen via Slack bij je binnen. Er wordt nooit gepost, ook niet als concept via de LinkedIn-API.

Instellingen, allemaal in `config/`:

- `friday_facts.yaml`: het feitenblad. Alleen hieruit (en uit cases en productnieuws) mogen feiten in een post. `public_numbers` en `public_algorithm_notes` zijn leeg: zolang ze leeg zijn komt er geen rendementscijfer en geen uitleg over de sturing in een post. Vul de beschrijving van `partner` aan. Zet alleen aanbod in `offers` dat Friday echt heeft: een post die naar iets anders verwijst (zoals een scan) wordt afgekeurd.
- `friday_cases.yaml`: alle cases. Vul `sector`, `situation`, `results`, `quote` en `learnings` aan. Wat ontbreekt wordt een `[INVULLEN: ...]`-placeholder in het concept en nooit een verzonnen detail.
- `content_plan.yaml`: ritme (2 of 3 per week), cyclus (`cycle_start_date`, een dinsdag), rotatie, afzenders, lengte en UTM.
- `prompts/`: `classify.md`, `cluster.md`, `draft_discover.md`, `draft_trust.md`, `draft_buy.md` en `review.md`. Stuur ze bij zonder code te wijzigen.

Het model is Anthropic (Messages API). Geef de sleutel via `ANTHROPIC_API_KEY` of op één regel in `data/anthropic_key.txt`, en het model via `LLM_MODEL` of `llm.model` in `content_plan.yaml`. Launchd-taken lezen je shell niet, dus daar werkt het bestand of `llm.model`. Sleutels staan niet in de repo.

```bash
fesocials content add "tekst uit een salesgesprek" --source salesgesprek   # eigen input, zonder namen
fesocials content news add --what "..." --sector landbouw --outcome "..." --action "gesprek aanvragen"
fesocials content refresh              # classificeren en clusteren
fesocials content clusters --top 5     # beste clusters per fase
fesocials content plan --dry-run       # een week, zonder opslaan en zonder Slack
fesocials content plan --week-of 2026-12-15 --dry-run
fesocials content deliver --kind week --channel test
fesocials content deliver --kind day  --channel test
```

Hoe het werkt:

1. Elk item wordt eerst ontdaan van mailadressen, links, telefoonnummers en gebruikersnamen. Daarna anonimiseert en classificeert het model het (segment, rol, fase, thema, emotie, pijn 1 tot 3, bewijs ja of nee, `prospect_phrases`). Alleen de geanonimiseerde tekst wordt gebruikt om te schrijven.
2. Vergelijkbare items vormen een cluster. `priority` is frequentie maal pijn (gemiddelde pijn van het cluster). Een gebruikt cluster rust zes weken, tenzij de frequentie sterk is gestegen. Een Trust-cluster zonder bewijs wordt een poll.
3. Per slot kiest de planner het hoogste vrije cluster in de fase, met spreiding van thema en sector. Een Buy-slot put uit productnieuws, daarna cases en aanbod (dezelfde case niet binnen acht weken in Buy). Is de pool leeg, dan volgt de fase die het verst onder zijn target zit en staat in Slack dat het een fallback is.
4. Het concept gaat door deterministische validators (getallen, links, markdown, emoji, hashtags, cases en namen, citaten uit de input, actie bij de fase) en een tweede LLM-review. Faalt het, dan volgt één keer opnieuw met de problemen als instructie. Faalt het weer, dan staat het concept met `review.passed = false` en de problemen zichtbaar in Slack.

Slack: maandag 09:00 het weekoverzicht, op postdagen 08:00 het concept (de tekst in een eigen bericht zonder opmaak), en daaronder slides of poll, het voorstel voor de eerste reactie en voorbereide antwoorden. `--channel test` (standaard) gebruikt `data/slack_webhook_test.txt` of `SLACK_WEBHOOK_URL_TEST` en valt nooit terug op het echte kanaal. Voor het echte kanaal gebruik je `--channel live` en de bestaande webhook.

De taken staan in `schedule/nl.fesocials.content-week.plist` en `schedule/nl.fesocials.content-day.plist`, op het testkanaal. Installeren zoals de dagelijkse taak hierboven, na het zetten van sleutel, model en testwebhook. Zet `--channel` op `live` als je tevreden bent.

## Onderwerp toevoegen

Kopieer een blok onder `topics` in `config.yaml`. `queries` zijn de zoekopdrachten. `watchwords` zijn de woorden die de brief telt. Een `frame` wordt alleen een haak als minstens één woord uit `match` echt in de teksten staat.

## Websites als bron

Onder `sites.feeds` in `config.yaml` staan vakmedia met een RSS- of Atom-feed (Energeia, Solar Magazine, Energy Storage NL, Installatie.nl en andere). Elke run leest ze, en alleen artikelen van de laatste twee weken die een zoekterm of watchword van een onderwerp noemen, komen in de database. Een site toevoegen: een regel met `name` en `url` van de feed. Alleen `fesocials run --only sites` draait alleen deze bron.

Onder `sites.listings` staan nieuwsoverzichten waarvan **elk** artikel meegaat, zonder zoekwoordfilter (nu: Solar Magazine, rubriek opslag). Het overzicht wordt pagina voor pagina gelezen (`?page=2`, `?page=3`, ...) tot een pagina alleen artikelen ouder dan `sites.max_age_days` heeft, of tot `max_pages`. Van elk artikel worden kop, datum (`datePublished`) en tekst opgehaald. Elk artikel krijgt de `topics` van het overzicht plus de onderwerpen die het noemt. Een overzicht toevoegen: `name`, `url`, `article_pattern` (regex voor de artikellinks) en eventueel `topics`, `page_param` en `max_pages`. Alleen deze bron: `fesocials run --only listings`. De eerste run haalt zo'n 85 artikelen op (ongeveer een minuut); daarna worden bekende artikelen bijgewerkt, niet dubbel opgeslagen.

De onderwerpen zijn netcongestie, batterijopslag en laadpleinen. Bij het kiezen van een post krijgt een onderwerp met een item van de laatste tien dagen voorrang (`rotation.fresh_days` en `fresh_factor` in `config/content_plan.yaml`), zodat de posts aansluiten bij wat nu speelt.

## Profielen volgen

Zet in `data/linkedin_profiles.txt` één LinkedIn-profiel-URL per regel (`#` is commentaar). Het bestand staat in `data/` en dus niet in git: het zijn persoonsgegevens. Elke run opent per profiel de recente activiteit (`/recent-activity/all/`, eigen posts en reposts) en bewaart tot `linkedin.posts_per_profile` posts, met reacties, als bron (kanaal `profiel`). De links in die posts (ook `lnkd.in` en LinkedIn-artikelen onder `/pulse/`) worden geopend, tot `linkedin.profile_articles` per run, en het artikel komt als nieuws in de database (kanaal `profiel-artikel`). In het log staat "profiel 3", niet de naam. Net als de rest van de input worden namen bij het indelen weggelaten en nooit in een post genoemd. Werkt alleen met een geldige LinkedIn-sessie.

## LinkedIn-sessie

Nieuws, Reddit en de openbare index (zoekmachines die naar linkedin.com wijzen) werken zonder account.

Bedrijfspagina's, een trefwoordzoektocht en je eigen startfeed zitten achter een login. LinkedIn staat automatisering niet toe in de voorwaarden. De run leest ongeveer veertig posts van je feed, daarna posts van de bedrijven en een zoekresultaat, en opent daarna een beperkt aantal posts om de reacties te lezen. Geen berichten, geen profielen. Je account kan alsnog beperkt worden. Tussen de pagina's wacht de run een paar seconden.

```bash
pip install -e '.[linkedin]'
playwright install chromium
python -m fesocials login
python -m fesocials run
```

`login` opent een browservenster. Je logt daar zelf in, inclusief een eventuele controle. De sessie komt in `data/linkedin_session.json`. Die file bevat cookies. Hij staat in `.gitignore`.

`login` en `run` starten Chromium op dezelfde manier. Dat is nodig: LinkedIn trekt de sessie in als de cookies uit een andere browser komen dan waarmee je inlogde, en Cloudflare blokkeert de gewone headless-modus op bedrijfspagina's. Is de sessie toch verlopen, dan draai je `login` opnieuw. Als het ophalen meteen om een login vraagt, zet `linkedin.headless` op `false`. Zonder die sessie blijft de feed leeg; de openbare index loopt wel mee.

De subreddits onder `reddit.subreddits` worden als groep uitgelezen. Posts die over je onderwerp gaan, komen ook bij dat onderwerp. De rest staat in de brief onder Subreddits, zodat je ziet waar de groep het over heeft. Een extra groep voeg je toe in die lijst.

De bedrijven in de config (Liander, Enexis, Stedin, TenneT, Netbeheer Nederland, MKB-Nederland, VNO-NCW) zijn het startpunt voor netcongestie. Posts van die pagina's komen alleen in de database als ze een zoekterm uit het onderwerp bevatten. Je LinkedIn-feed en een subreddit-groep worden wel helemaal bewaard; wat over het onderwerp gaat, krijgt dat onderwerp erbij. Een URL die 404't, levert een waarschuwing op en stopt de rest niet.

## Wat lokaal blijft

`data/` staat niet in git: de database, de brief en de LinkedIn-sessie. Reddit-gebruikersnamen worden bewaard als herkomst van een publieke post. De brief toont het subreddit en de link, niet een lijst mensen.
