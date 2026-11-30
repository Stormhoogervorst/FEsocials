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

## 5. Proefrun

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
| `fesocials-content-day` | di, do, vr 08:00 | concept van de dag naar Slack |
| `fesocials-content-week` | ma 09:00 | weekoverzicht naar Slack |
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
