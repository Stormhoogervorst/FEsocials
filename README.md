# FEsocials

Eén database voor wat er speelt rond onderwerpen waar je LinkedIn-posts over wilt maken. De eerste watch is netcongestie: nieuws, Reddit en openbare LinkedIn-verwijzingen komen in `data/signals.db`. `data/brief.md` zet daar haakjes, een vraag en de bronnen onder.

Reddit blokkeert verzoeken die niet uit een browser komen. Subreddits worden als groep gelezen via Arctic Shift, een openbare index van dezelfde posts. Een bredere trefwoordzoektocht gaat via PullPush als die index niet te veel verzoeken afwijst. Scrapling doet die verzoeken. De links in de brief wijzen terug naar de thread op reddit.com. De index loopt soms weken of maanden achter. De brief laat die threads dan toch zien, met de datum erbij.

`linkedin_scraper` komt er alleen bij als je zelf bent ingelogd en berichten van bedrijfspagina's wilt meenemen. Profielen worden niet opgehaald. Er wordt geen wachtwoord opgeslagen.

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

De webhook is een adres dat Slack je geeft. Plak die URL op één regel in `data/slack_webhook.txt`. Die file blijft lokaal.

1. Ga naar https://api.slack.com/apps en kies Create New App, From scratch. Geef de app een naam en kies je workspace.
2. Open Incoming Webhooks en zet die aan.
3. Kies Add New Webhook to Workspace en daarna het kanaal.
4. Kopieer de URL die begint met `https://hooks.slack.com/services/`.
5. Plak die in `data/slack_webhook.txt`.
6. Draai `python -m fesocials slack`.

In het kanaal komt eerst een kop met het aantal posts. Daarna één bericht per post: de tekst in een blok dat je kunt kopiëren, en daaronder de bron.

## Onderwerp toevoegen

Kopieer een blok onder `topics` in `config.yaml`. `queries` zijn de zoekopdrachten. `watchwords` zijn de woorden die de brief telt. Een `frame` wordt alleen een haak als minstens één woord uit `match` echt in de teksten staat.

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
