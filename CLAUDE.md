# FEsocials – overdracht

Python-pakket `fesocials` (src-layout) voor Friday Energy: scrapet signalen (LinkedIn, Reddit, nieuws) en maakt daar LinkedIn-postconcepten van volgens een Discover/Trust/Buy-funnel. Er wordt nooit automatisch gepost; concepten gaan naar Slack.

## Opzetten op een nieuwe machine

```
python3 -m venv .venv && .venv/bin/pip install -e .
.venv/bin/playwright install chromium
```

Niet in git (map `data/`, staat in `.gitignore`), dus zelf aanmaken:

- `data/anthropic_key.txt`: Anthropic API-sleutel (of env `ANTHROPIC_API_KEY`). Modellen staan in `config/content_plan.yaml`: `model` (`claude-haiku-5-5`) deelt signalen in en clustert, `writer_model` (`claude-sonnet-5-5`, min. 16000 max_tokens, timeout 300 s) schrijft, controleert en maakt lessen. Geen `temperature` meegeven: wordt geweigerd.
- `data/slack_webhook_test.txt` (en later de live-webhook): Slack incoming webhook.
- LinkedIn-sessie: `fesocials` login-commando (zie README); de database `data/signals.db` wordt opnieuw opgebouwd door de scrapers.

Tests: `.venv/bin/python -m unittest discover -s tests` (123 tests, LLM en Slack zijn gemockt).

## Onderdelen

- Scrapers: `src/fesocials/sources/` (LinkedIn via Playwright met opgeslagen sessie: feed, bedrijfspagina's, zoeken en gevolgde profielen uit `data/linkedin_profiles.txt` (niet in git), met de artikelen die zij delen; Reddit via Arctic Shift, vaste websites via RSS in `sites.py`, lijst onder `sites.feeds` in `config.yaml`; vaste pagina's zonder feed in `pages.py`, lijst onder `sites.pages`; nieuwsoverzichten waarvan elk artikel meegaat, zonder zoekwoordfilter, in `listings.py`, lijst onder `sites.listings`, nu Solar Magazine opslag). Onderwerpen: netcongestie, batterijopslag, laadinfra, zero_emissie. Planner geeft clusters met een item van ≤10 dagen oud 1,5× voorrang. Een gebruikt cluster komt pas na 6 weken terug, of na minstens 3 weken (`min_return_weeks`) als het sterk groeide. Dagelijkse job: `schedule/nl.fesocials.daily.plist` (launchd, macOS).
- Contentsysteem: `src/fesocials/content/` (classify → cluster → planner → generate → validators + LLM-review → deliver). CLI: `fesocials content add | news add/list | refresh | clusters | plan [--dry-run] | deliver`.
- Kennisbundel: `data/kennisbundel.md` (intern, niet in git; op de server neerzetten). `knowledge.sections` in `content_plan.yaml` kiest de secties; `content/knowledge.py` laadt ze en ze gaan als gecachte context (`cache_control`) mee bij schrijven en review. Prompts volgen de werkwijze LinkedIn: bedrijfspagina, wij-vorm, derde persoon, slotregel "Volle stroom vooruit." (automatisch, `with_signature`), geen gedachtestreepjes (hard), Discover/Trust zonder actie.
- Configuratie: `config/friday_facts.yaml`, `config/friday_cases.yaml`, `config/content_plan.yaml`. Prompts (Nederlands): `prompts/*.md`.
- `slack.legacy_posts: false` in `config.yaml` zet de oude sjabloonposts uit.

## Bekend en openstaand

- Haiku 5.5 gebruikt tokens voor interne redenering: houd `max_tokens` ruim (classify 3000, cluster 4000, concept 6000), anders breekt de JSON af.
- Input: losse berichten in het Slack-kanaal (geen threadantwoord, ≥20 tekens) worden bij `content feedback` input (`sync_inputs`, bron `handmatig`, kanaal `slack`, zonder afzender); `Nieuws:` aan het begin wordt productnieuws. Tabel `slack_inputs` voorkomt dubbel; de bot bevestigt in de thread. Op de server kan ook `fesocials content add`.
- `config/friday_cases.yaml` heeft alleen naam + systeem; zonder situatie/resultaat blijven Buy-concepten vol `[INVULLEN]`.
- Een `content refresh` van 100 items duurt 5–7 minuten; draai in de voorgrond. Op de server deelt `fesocials-refresh` elke dag om 08:00 tot 300 nieuwe items in (na scrape en Slack-input), zodat maandag alles van de week klaarstaat; `content deliver` deelt daarna alleen nog de rest in (max. 100, nieuwste eerst).
- Content-launchd-jobs (`schedule/nl.fesocials.content-*.plist`) zijn niet geïnstalleerd en staan op `--channel test`.
- Stap 6 (feedback en leren): `content feedback` leest emoji (✅/✏️/❌) en thread-antwoorden (definitieve tekst, reden, cijfers) onder de concepten via een Slack-bottoken (`SLACK_BOT_TOKEN`, `SLACK_CHANNEL_ID`); koppeling via de regel `Concept-ID:` in de kopregel. Met bottoken en kanaal-ID post de bot ook zelf (`chat.postMessage`, scope `chat:write`), zodat posten en lezen hetzelfde kanaal zijn; anders de webhook. `content learn` maakt daar wekelijks lessen van (`prompts/learn.md`, minstens 3 concepten met feedback). Lessen en de laatste 30 posts gaan mee in elke conceptprompt; validator `repeat` keurt een te gelijkende hook of letterlijk hergebruikte passage af. LinkedIn-statistieken worden niet gescrapet: cijfers komen handmatig in de Slack-thread.
- Levering: `content deliver --kind week` stuurt op maandag 09:00 de 3 posts van de week naar Slack (`posts_messages`: per post een kopregel met `Concept-ID` en de tekst als eigen bericht). Alleen tekstposts (`formats` in `content_plan.yaml`), geen link, eerste reactie of voorbereide antwoorden. Alleen goedgekeurde posts worden geleverd: per concept tot 3 pogingen, daarna de volgende bron en zo nodig een andere fase (`_approved_draft`, max. 6 bronnen per slot); een post met `[INVULLEN]` telt als afgekeurd. Alleen harde regels keuren af (`HARD_CODES` en review-punten 5, 7, 9, 10, 12, 13 in `validators.py`: feiten, privacy, zakelijk, bron, bestaand aanbod, herhaling; punt 13 = inhoudelijk hetzelfde als een van de laatste 15 posts, die de review volledig te zien krijgt); toon, opbouw, actie, lengte en opmaak zijn zacht. Lukt het niet, dan meldt Slack welke post ontbreekt. De dagelevering (`content-day`) staat uit. Een week die al geleverd is (`delivered_week_at`), wordt niet opnieuw verstuurd; `--resend` stuurt toch, `--force` schrijft nieuwe posts.
- SocialAPI: met `SOCIAL_API_KEY` zet `content deliver --kind week` de posts ook als concept door naar `POST https://api.social-api.ai/v1/posts` (`content/socialapi.py`): alleen `text` en, met `SOCIAL_API_ACCOUNT_ID`, `targets` met dat account; nooit `publish_now` of `scheduled_at` (een ingeplande post gaat vanzelf live, een concept niet). Plaatsingsdagen in Slack: `publish_days` (ma, wo, vr) in `content_plan.yaml`. Tabel `socialapi` voorkomt dubbel doorzetten.
- Focus (`focus` in `content_plan.yaml`): tot `until` één post per week voor een doelgroep, op de dag per cyclusweek (`weekdays_by_cycle_week`); bron bij voorkeur uit de focus-`topics`, Buy met het focus-`offer`; de interne briefing (`data/focus/<id>.md`, niet in git) gaat mee als context. Nu: logistiek makelaars (adviseurs zero-emissie stadslogistiek, geen vastgoedmakelaars) tot 2027-03-31.
- Draait op een DigitalOcean-server (ams3) via `deploy/` (systemd-timers, zie `deploy/README.md`).
- Regels uit de spec: geen sleutels of persoonsgegevens in repo of logs, geen automatisch posten.
