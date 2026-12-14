# FEsocials op een server

Alles draait op één Linux-server: de dagelijkse scrape (nieuws, Reddit, LinkedIn), de postconcepten naar Slack, en een back-up van de database. Gaat er iets mis, dan komt er een melding in Slack.

## 1. Server

- Ubuntu 24.04, minimaal 2 GB RAM (Chromium voor LinkedIn), 1 vCPU is genoeg. Een server in de EU.
- Je logt in met een SSH-sleutel, niet met een wachtwoord.

## 2. Installeren

Als root op de server:

```bash
git clone https://github.com/Stormhoogervorst/FEsocials.git /tmp/fesocials
```

```bash
sudo bash /tmp/fesocials/deploy/install.sh
```

Dit zet de tijdzone op Amsterdam, maakt swap, installeert Python 3.13, Chromium en de afhankelijkheden onder de gebruiker `fesocials`, en zet de geplande taken aan. Opnieuw draaien kan altijd.

## 3. Geheimen

```bash
sudo -u fesocials nano /home/fesocials/fesocials.env
```

Vul in: `ANTHROPIC_API_KEY`, `SLACK_WEBHOOK_URL_TEST`, en later `SLACK_WEBHOOK_URL`. `FESOCIALS_CHANNEL=test` stuurt de concepten naar het testkanaal; zet het op `live` als het goed gaat. Dit bestand staat nooit in git.

## 4. LinkedIn-login

LinkedIn accepteert de sessie alleen in de browser waarin je inlogde, dus je logt in op de server zelf. Je ziet dat browservenster via een tunnel op je eigen computer.

Op de server:

```bash
sudo -u fesocials bash /home/fesocials/fesocials/deploy/login.sh
```

Op je eigen computer, in een tweede terminal (vervang gebruiker en adres):

```bash
ssh -L 6080:localhost:6080 gebruiker@server-adres
```

Open http://localhost:6080/vnc.html, klik Connect en log in, inclusief een eventuele controle. Daarna staat de sessie in `data/linkedin_session.json` en sluit het script af. Het venster is alleen via de tunnel bereikbaar.

Verloopt de sessie, dan komt er een melding in Slack en doe je deze stap opnieuw. Nieuws en Reddit lopen intussen gewoon door.

## 5. Feedback en leren

Elke maandag om 09:00 komen 3 posts in Slack, alleen tekst, elk als eigen bericht met erboven een korte regel. Op die regel (of op de tekst) geef je feedback:

- ✅ geplaatst zoals het was
- ✏️ aangepast geplaatst: zet de definitieve tekst als antwoord in de thread
- ❌ niet gebruikt: zet de reden in de thread
- Na een week: de cijfers in de thread, bijvoorbeeld `1200 vertoningen, 34 likes, 5 reacties`

Met bot-token en kanaal-ID post de bot de concepten (en storingsmeldingen) zelf in dat kanaal, zodat posten en lezen altijd hetzelfde kanaal zijn; de webhook is dan niet nodig. Elke ochtend leest de server de feedback uit, en elke maandag maakt hij er lessen van die meegaan in de volgende concepten. Eerdere posts gaan ook mee, en een concept dat te veel op een eerdere post lijkt, wordt opnieuw geschreven. De lessen bekijk je met:

```bash
sudo -u fesocials /home/fesocials/fesocials/.venv/bin/python -m fesocials content lessons
```

Eenmalig instellen in je Slack-app (api.slack.com/apps, je app):

1. **OAuth & Permissions**, onder Bot Token Scopes: voeg `chat:write` en `channels:history` toe (en `groups:history` als het kanaal privé is). Klik daarna bovenaan op **Reinstall to Workspace**.
2. Kopieer daar de **Bot User OAuth Token** (begint met `xoxb-`) naar `SLACK_BOT_TOKEN` in `fesocials.env`.
3. In Slack: open het kanaal, typ `/invite @` en de naam van je app.
4. Klik in Slack op de kanaalnaam; onderaan staat de kanaal-ID (begint met `C`). Zet die in `SLACK_CHANNEL_ID`.

## Input via Slack

Zet een los bericht in het kanaal (geen antwoord in een thread) en het wordt input voor de posts: een uitspraak uit een salesgesprek, een vraag van een klant, een observatie. Begint het bericht met `Nieuws:`, dan wordt het productnieuws voor de Buy-posts. Elke ochtend om 07:45 leest de server het kanaal; de bot bevestigt in de thread. Namen van afzenders worden niet opgeslagen. Antwoorden in een thread onder een post blijven feedback.

## Focus: logistiek makelaars

Tot 31 maart 2027 is er elke week één post voor logistiek makelaars (zie `focus` in `config/content_plan.yaml`). De interne contentbriefing gaat dan mee als context. Die staat niet in git; zet hem op de server:

```bash
mkdir -p /home/fesocials/fesocials/data/focus
```

Kopieer het bestand vanaf je Mac naar `/home/fesocials/fesocials/data/focus/logistiek_makelaars.md` en geef het aan de gebruiker fesocials (`chown -R fesocials: /home/fesocials/fesocials/data/focus`).

## SocialAPI (optioneel)

Zet `SOCIAL_API_KEY` in `fesocials.env`. Elke maandag gaan de 3 posts dan ook als **concept** naar SocialAPI (social-api.ai): niet gepubliceerd en niet ingepland. Plannen of publiceren doe je daar zelf, op de dag die in Slack staat (maandag, woensdag, vrijdag; `publish_days` in `config/content_plan.yaml`). Zet ook `SOCIAL_API_ACCOUNT_ID` (opzoeken met `fesocials content socialapi-accounts`), dan staat elk concept al klaar voor de LinkedIn-bedrijfspagina. Elk concept wordt één keer doorgezet; een nieuw geschreven tekst gaat er opnieuw heen. Mislukt het, dan komt er een storingsmelding in Slack.

## 6. Proefrun

```bash
sudo systemctl start fesocials-daily
```

```bash
sudo tail -f /home/fesocials/fesocials/data/logs/daily.log
```

## Wat er wanneer draait

| Taak | Wanneer | Wat |
| --- | --- | --- |
| `fesocials-daily` | elke dag 07:15 | `fesocials run`: signalen ophalen |
| `fesocials-feedback` | elke dag 07:45 | emoji en antwoorden onder de concepten uit Slack lezen |
| `fesocials-refresh` | elke dag 08:00 | de nieuwe input van de dag indelen en clusteren (Haiku, max. 300 items) |
| `fesocials-learn` | ma 08:30 | lessen maken uit de feedback (vanaf 3 concepten met feedback) |
| `fesocials-content-week` | ma 09:00 | de 3 kant-en-klare posts van de week naar Slack |
| `fesocials-backup` | elke dag 03:30 | kopie van `signals.db`, laatste 30 bewaard |

Lag de server uit, dan draait een gemiste taak bij het opstarten alsnog. Overzicht: `systemctl list-timers 'fesocials-*'`.

## Bewaken

- Een taak die faalt, of een bron die mislukt (zoals een verlopen LinkedIn-sessie), geeft een melding in Slack. Zet `SLACK_WEBHOOK_URL_ALERT` voor een apart kanaal; anders gaat het naar het testkanaal.
- Ligt de hele server plat, dan kan hij zelf niets melden. Maak daarvoor een gratis check aan bij een dienst als healthchecks.io (dagelijks, 2 uur speling) en zet de ping-URL in `HEALTHCHECK_URL`. Die mailt je als de dagelijkse run uitblijft.
- Maak na de installatie en de login een snapshot bij je provider.

## Bijwerken

```bash
sudo bash /home/fesocials/fesocials/deploy/update.sh
```
