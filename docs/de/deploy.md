# agent-pm auf einem Server betreiben

🇬🇧 [English](../deploy.md) · 🇩🇪 Deutsch

Ein Server macht alles: den Agenten, ein lokales Sprachmodell, Signal und HTTPS für die Freigabe-Links. Die Leute erreichen den Agenten per **Mail** und **Signal**. Die Dateien liegen in [`deploy/`](../../deploy/):

| Datei | Was es ist |
|-------|------------|
| `compose.yaml` | Die vier Container: `agent`, `ollama` (das Modell), `signal` (signal-cli) und `caddy` (HTTPS) |
| `compose.no-model.yaml` | Optional: derselbe Stack ohne `ollama`, für einen [kleinen Server](#kleiner-server-ohne-modell) |
| `Dockerfile` | Das Image des Agenten |
| `Caddyfile` | HTTPS; leitet nur Freigabe-Seiten, Webhooks und den Health-Check weiter |
| `.env.example` | Vorlage für die Geheimnisse: Mail, Signal-Nummer, Signier-Schlüssel, Tracker-Token |
| `team.example.yaml` | Vorlage für `team.yaml`, zeigt schon auf den Modell-Container |

> **Stand:** Die Testsuite prüft diese Dateien (gültige team.yaml, nur Caddy von außen erreichbar), aber der ganze Stack lief noch nicht auf einem echten Server. Wenn Du die erste Person bist, erzähl uns bitte, wie es lief ([Issue öffnen](https://github.com/Wieshof/agentic-pm/issues)).

## 1. Der Server

Ein gemieteter VPS oder ein eigener Rechner mit Linux (z. B. Ubuntu 24.04). Eine GPU braucht es nicht: Das Modell schreibt nur ein paar Mal am Tag kurze Texte, und 15–60 Sekunden pro Aufruf sind in Ordnung.

| | Minimum | Komfortabel |
|---|---|---|
| CPU | 4 vCPU, **dediziert**, wenn Dein Anbieter das hat | 8 vCPU dediziert |
| Arbeitsspeicher | 16 GB | 32 GB |
| Platte | 80 GB SSD | 160 GB SSD |
| Modell | ~8B Parameter, 4-Bit | ~12–14B |

Wofür der Speicher draufgeht: etwa 6 GB für ein 8B-Modell, 0,5 GB für Signal, 0,3 GB für den Agenten, etwa 1 GB fürs System. Mit 8 GB bleibt nichts übrig. Geteilte vCPUs funktionieren, aber die Last anderer Kund:innen macht das Modell zu unvorhersehbaren Zeiten langsamer.

Bietet Dein Anbieter einen „KI-verwalteten Server“ oder einen ähnlichen Fern-Assistenten an, schalte ihn ab: Auf diesem Rechner liegen die Nachrichten Deines Teams und die Schlüssel des Signal-Kontos.

### Kleiner Server ohne Modell

Das Modell braucht den meisten Arbeitsspeicher und bestimmt damit auch den Preis. Ohne Modell reicht ein Server mit **2 vCPU, 4 GB Arbeitsspeicher und 40 GB Platte**, und Du kannst das Modell später ergänzen. Abschalten geht mit einer Zeile in `deploy/.env`:

```bash
COMPOSE_FILE=compose.yaml:compose.no-model.yaml
```

Docker Compose lässt `ollama` dann weg und startet den Agenten mit `--no-llm`. Der Teil `llm:` in `team.yaml` wird ignoriert und kann so bleiben.

| | Ohne Modell |
|---|---|
| Briefings, Risiko-Warnungen, Fragen nach fehlenden Angaben, „Freitag“ → „ja“ → geändert, Freigaben, Wochenüberblick | Funktionieren genauso |
| Zusammenfassung am Anfang eines Mail-Briefings | Entfällt |
| „So habe ich es gelöst“ | Wird wörtlich als Notiz gespeichert, nicht als gegliederte Anleitung |
| „Könntest Du auch noch …“ | Wird als Notiz gespeichert. Es wird nicht als Zusatzarbeit erkannt, die Leitungen erfahren also nichts davon, und es entsteht kein Änderungsantrag |
| „Danke!“ per Mail oder Chat | Wird auch als Notiz gespeichert |
| `/plan <Ziel>` | Liefert ein Gerüst zum Ausfüllen, keinen ausgearbeiteten Plan |
| „Wir haben uns auf Anbieter B geeinigt“ in einer Antwort | Wird als Notiz gespeichert, nicht als Entscheidung festgehalten. Mit `/entscheidung …` klappt es weiterhin |
| Besprechungsnotizen (`/notizen`) | Nur Zeilen wie `Entscheidung: …` oder `Aufgabe: Sam: … bis Freitag` werden erkannt, kein Fließtext ([Format](records.md#entscheidungen-und-besprechungen)) |

**Das Modell später ergänzen:** Vergrößere den Server auf mindestens 16 GB, setz ein `#` vor die Zeile `COMPOSE_FILE` und dann:

```bash
docker compose up -d
docker compose exec ollama ollama pull gemma4
```

**Das Modell auf einem laufenden Server abschalten:** Führ `docker compose down` aus, *bevor* Du die Zeile änderst, danach `docker compose up -d`. Sonst läuft der alte `ollama`-Container weiter. Deine Daten bleiben erhalten; sie liegen in Volumes.

## 2. Was Du außer dem Server brauchst

- **Einen Domainnamen** für den Server, z. B. `pm.example.org`, mit einem DNS-`A`-Eintrag auf seine IP-Adresse. Dort öffnen Leitungen die Freigabe-Links.
- **Ein Postfach für den Agenten**, z. B. `pm@example.org`, mit IMAP- und SMTP-Zugang. Es muss **Plus-Adressen** können (`pm+142@example.org`), denn so finden Antworten ihre Aufgabe. Die meisten Anbieter können das (Fastmail, mailbox.org, Google Workspace, …). Einen Mailserver betreibst Du nicht: Der Agent meldet sich an wie ein Mailprogramm. Gesendet wird mit STARTTLS über Port 587.
- **Eine Telefonnummer für das Signal-Konto des Agenten**, die für die Registrierung eine SMS oder einen Anruf empfangen kann. Nimm eine eigene Nummer, nicht die private Nummer einer Person.
- **Die Zugangsdaten Deines Trackers**, z. B. ein GitHub-Token ([Tracker](trackers.md)).

## 3. Installieren

Auf dem Server:

```bash
# Docker mit dem Compose-Plugin: https://docs.docker.com/engine/install/
sudo ufw allow OpenSSH && sudo ufw allow 80,443/tcp && sudo ufw allow 443/udp && sudo ufw enable

git clone https://github.com/Wieshof/agentic-pm && cd agentic-pm/deploy
cp .env.example .env && chmod 600 .env
cp team.example.yaml team.yaml
mkdir -p secrets
```

Trag in `.env` ein: die Domain, einen Signier-Schlüssel (`openssl rand -hex 32`), das Postfach, die Signal-Nummer und Dein Tracker-Token. Dann beschreib Dein Team in `team.yaml` ([Erste Schritte](getting-started.md), [Chat](chat.md)). Lass `llm.base_url: http://ollama:11434/v1` stehen; innerhalb des Stacks heißt der Modell-Server `ollama`. Setz `control_plane_url` auf `https://` plus Deine Domain.

Braucht Dein Tracker eine Schlüsseldatei, leg sie nach `deploy/secrets/` und mach sie nur für den Benutzer des Agenten im Container lesbar (uid 10001):

```bash
sudo chown 10001 secrets/* && sudo chmod 400 secrets/*
```

Alles starten:

```bash
docker compose up -d --build
docker compose exec ollama ollama pull gemma4     # ohne Modell weglassen
```

Caddy holt sich das HTTPS-Zertifikat innerhalb einer Minute selbst. `curl https://pm.example.org/healthz` sollte mit `{"ok":true}` antworten.

## 4. Die Signal-Nummer des Agenten registrieren

Die Signal-API hört nur auf dem Server selbst (`127.0.0.1:8080`). Führ diese Befehle also per SSH auf dem Server aus. Signal will zuerst ein Captcha: Öffne [signalcaptchas.org/registration/generate.html](https://signalcaptchas.org/registration/generate.html) im Browser, lös es und kopier den Link `signalcaptcha://…`, den Du bekommst.

```bash
NUMBER=+430000000000          # die Nummer des Agenten, wie in .env
curl -X POST "http://127.0.0.1:8080/v1/register/$NUMBER" \
  -H 'Content-Type: application/json' -d '{"captcha": "signalcaptcha://…"}'
# Der Code kommt per SMS. Für eine Festnetznummer "use_voice": true ergänzen, dann kommt ein Anruf.
curl -X POST "http://127.0.0.1:8080/v1/register/$NUMBER/verify/123456"
curl -X PUT "http://127.0.0.1:8080/v1/profiles/$NUMBER" \
  -H 'Content-Type: application/json' -d '{"name": "agent-pm"}'
```

Falls sich diese Endpunkte geändert haben, steht in der [Doku von signal-cli-rest-api](https://github.com/bbernhard/signal-cli-rest-api), wie es aktuell geht. Danach schreiben alle der Nummer des Agenten in einem **Einzelchat**. Gruppenchats werden ignoriert, und jede Person muss ihre Telefonnummer für Kontakte sichtbar machen ([Chat](chat.md)).

## 5. Prüfen, bevor das Team loslegt

```bash
docker compose exec agent agent-pm validate
docker compose exec agent agent-pm brief --person alex --llm      # ein Briefing, ausgegeben
docker compose exec agent agent-pm run --once briefs --dry-run   # alle Briefings, ausgegeben, nichts gesendet
docker compose exec agent agent-pm eval --model gemma4 --base-url http://ollama:11434/v1
docker compose exec agent agent-pm eval --suite knowledge --model gemma4 --base-url http://ollama:11434/v1
```

Ohne Modell lass die beiden Evals und `--llm` weg und häng an die `run`-Zeile `--no-llm` an.

Die beiden Evals zeigen, ob das Modell die Prüfungen besteht und wie lange es auf dieser CPU braucht. Ist es zu langsam, lad ein kleineres Modell und änder `llm.model`.

Passt alles, erklär dem Team in seiner eigenen Sprache, was der Agent mit seinen Daten macht ([Daten über Personen](people-data.md)):

```bash
docker compose exec agent agent-pm onboarding --all --send
```

## 6. Im Alltag

| Aufgabe | Befehl |
|---------|--------|
| Zusehen, was der Agent macht | `docker compose logs -f agent` |
| `team.yaml` ändern | bearbeiten, dann `docker compose restart agent` |
| agent-pm aktualisieren | `git pull && docker compose up -d --build` |
| Die anderen Container aktualisieren | `docker compose pull && docker compose up -d` |
| Das Modell wechseln | `docker compose exec ollama ollama pull <modell>`, `llm.model` setzen, Agent neu starten |

**Sichere** `deploy/.env`, `deploy/team.yaml`, `deploy/secrets/` und das Volume `signal`:

```bash
docker run --rm -v agent-pm_signal:/data -v "$PWD":/backup alpine tar czf /backup/signal-backup.tgz -C /data .
```

Im Volume `signal` liegen die Schlüssel des Signal-Kontos. Ohne sie musst Du die Nummer neu registrieren, und alle sehen den Hinweis „Sicherheitsnummer hat sich geändert“. Behandle die Sicherung so vertraulich wie `.env`. Das Modell (Volume `ollama`) lässt sich jederzeit neu laden.

## Was von wo erreichbar ist

| Teil | Aus dem Internet | Hinweise |
|------|------------------|----------|
| Caddy | Ports 80 und 443 | Leitet nur `/approve`, `/webhooks/…` und `/healthz` an den Agenten weiter; alles andere bekommt 404 |
| agent | nein | Verbindet sich selbst mit Deinem Postfach, Deinem Tracker und den anderen Containern |
| ollama | nein | Das Modell verlässt den Server nie; nur der Agent spricht mit ihm |
| signal | nein | Nur `127.0.0.1:8080` auf dem Server, weil die API keine Anmeldung hat |

Freigabe-Links sind signiert, laufen nach 72 Stunden ab und gehören zu genau einer Person ([Betrieb](running.md)). Caddy sendet `Referrer-Policy: no-referrer`, damit sie nicht an andere Seiten weitergereicht werden.
