# Google Sheets als Tracker

🇬🇧 [English](../google-sheets.md) · 🇩🇪 Deutsch

Eine geteilte Google-Tabelle ist die einfachste offene Aufgabenliste überhaupt: Alle sehen sie, jede:r kann eine Zeile korrigieren, und niemand braucht ein Tracker-Konto. agentic-pm liest sie live und **schreibt Antworten zurück**, wenn Du es erlaubst:

- „Freitag“, dann „ja“ in Signal → die **Fällig**-Zelle dieser Zeile ändert sich.
- „#T-12 ist erledigt“, dann „ja“ → in der **Status**-Zelle steht erledigt.
- Eine Anleitung, eine Statusnotiz oder „Ich habe Sam nach dem fehlenden Termin gefragt“ → eine neue Zeile in einem Blatt, das dem Agenten gehört: **`agent-pm notes`**.

Gelesen wird die Tabelle genauso wie eine [Excel- oder CSV-Datei](spreadsheets.md): dieselben Spalten, dieselben Status-Wörter, dieselbe Meldung jeder Zeile, die er nicht verwenden kann.

> **Stand:** gebaut und gegen eine nachgebildete Sheets-API getestet, aber noch nicht live mit Google ausprobiert. Wenn Du es einsetzt, erzähl uns bitte, wie es lief ([Issue öffnen](https://github.com/Wieshof/agentic-pm/issues)).

## Was wohin geschrieben wird

| Was | Wohin | Wann |
|-----|-------|------|
| Status, Fälligkeit, Zuständige, Schätzung | In die Zeile der Aufgabe, nur in die zugeordnete Spalte | Nach dem „ja“ der zuständigen Person oder dem OK einer Leitung ([Leitplanken](guardrails.md)) |
| Notizen, Anleitungen, „Ich habe … gefragt“ | Eine neue Zeile im Blatt `agent-pm notes`: Task · When (UTC) · Who · Note · Audit | Automatisch (geringes Risiko) |
| Alles andere | Nirgends | Nie. Andere Spalten, Formatierung und andere Blätter bleiben unberührt |

- **Sortieren ist kein Problem.** Der Agent sucht die Zeile direkt vor dem Schreiben anhand der ID neu. Du kannst also jederzeit sortieren, filtern oder Zeilen einfügen.
- **Deine Wörter bleiben Deine.** Für einen neuen Status nimmt er die Schreibweise, die Deine Tabelle schon verwendet („erledigt“, „Done ✅“). So funktionieren Auswahllisten weiter.
- **Keine Formeln aus dem Chat.** Notizen werden als reiner Text gespeichert. Etwas wie `=IMPORTXML(…)` aus einem Chat wird nie zur Formel.
- **Das Notizblatt ist der Verlauf.** Du kannst dort auch eigene Zeilen eintragen (Task, When, Who, Note). Der Agent liest sie mit. Vertrauen schenkt er nur seinen eigenen Zeilen, erkennbar am signierten Text in der Spalte Audit.
- Labels gibt es in einer Tabelle nicht, Label-Änderungen werden daher übersprungen.

## Einrichten (einmalig, etwa 15 Minuten)

Du brauchst ein Google-Konto, mit dem Du ein Google-Cloud-Projekt anlegen kannst. Für diesen Zweck ist das kostenlos.

1. **Projekt anlegen.** Öffne [console.cloud.google.com](https://console.cloud.google.com) und lege ein Projekt an, z. B. „agent-pm“.
2. **Sheets-API einschalten.** *APIs & Dienste → Bibliothek → Google Sheets API → Aktivieren.*
3. **Dienstkonto anlegen.** *IAM & Verwaltung → Dienstkonten → Erstellen.* Rollen braucht es keine. Merk Dir seine Mailadresse, z. B. `agent-pm@dein-projekt.iam.gserviceaccount.com`.
4. **Schlüssel erstellen.** Dienstkonto öffnen → *Schlüssel → Schlüssel hinzufügen → JSON.* Eine Datei wird heruntergeladen. Leg sie auf den Rechner des Agenten, nur für den Agenten lesbar (`chmod 600`), und **nie** ins Repository.
5. **Tabelle teilen** mit der Mailadresse des Dienstkontos, wie mit einer Kollegin: **Bearbeiter**, wenn der Agent schreiben soll, **Betrachter**, wenn er nur lesen soll. Sonst sieht er nichts in Deinem Drive.

Dann zeigst Du dem Agenten den Schlüssel:

```bash
export AGENT_PM_GOOGLE_SERVICE_ACCOUNT=/etc/agent-pm/google-key.json
# oder das JSON selbst, z. B. aus einem Secret-Manager:
# export AGENT_PM_GOOGLE_SERVICE_ACCOUNT='{"type": "service_account", ...}'
```

Bei [mehreren Quellen](sources.md) kann jede ihren eigenen Schlüssel haben: `AGENT_PM_<QUELLE>_GOOGLE_SERVICE_ACCOUNT`, z. B. `AGENT_PM_CLIENT_GOOGLE_SERVICE_ACCOUNT`.

## team.yaml

```yaml
project:
  tracker: google-sheets
  repo: team                         # ein kurzer Name für diese Tabelle
  leads: [alex]
  allow_writes: true                 # ohne das liest der Agent nur
  ticket_language: de                # Sprache der Notizen, die er schreibt
  tracker_options:
    spreadsheet_id: https://docs.google.com/spreadsheets/d/1AbC…/edit   # die URL oder nur die ID
    sheet: Aufgaben                  # das Blatt mit den Aufgaben (Standard: das erste)
    columns:                         # Deine Spaltennamen, wie im Tabellen-Modus
      id: ID
      title: Aufgabe
      status: Status
      due: Fällig
      owner: Wer
      depends_on: Hängt ab von
      estimate: Schätzung
    status_map:
      blocked: ["wartet auf Kunde"]
    notes_sheet: agent-pm notes      # Standard; wird bei der ersten Notiz angelegt
    cache_seconds: 30                # so lange wird ein Lesevorgang wiederverwendet (Google erlaubt ~60 pro Minute)

people:
  alex:
    tracker_login: Alex              # was in der Spalte „Wer“ steht
    channels: {signal: "+43 660 1234567"}
    brief: {when: "08:00", format: chat}
```

Alle Spalten-Optionen (`header_row`, `estimate_unit`, Zuständige wie „Sam, Kim“, Abhängigkeiten wie „T-12, T-15“) funktionieren genau wie im [Tabellen-Modus](spreadsheets.md). Datumszellen und getippte Daten (`2026-11-20`, `20.11.2026`) werden beide verstanden.

Prüfen:

```bash
uv run agent-pm validate
uv run agent-pm deps                 # liest die Tabelle, zeigt Risiken und unlesbare Zeilen
uv run agent-pm brief --person alex
```

## Wenn etwas nicht passt

Probleme stehen im Briefing und in `agent-pm deps`, nie stillschweigend:

| Du siehst | Das hilft |
|-----------|-----------|
| „kein Zugriff auf die Tabelle; teile sie mit agent-pm@…“ | Tabelle mit dieser Adresse teilen (Bearbeiter zum Schreiben) |
| „die Datei wurde nicht gefunden (1AbC…)“ | `spreadsheet_id` prüfen; am besten die URL aus dem Browser kopieren |
| „Blatt 'Aufgaben' nicht gefunden (vorhanden: …)“ | `sheet:` auf einen der genannten Blattnamen setzen |
| „Google sign-in … was refused“ | Der Schlüssel wurde gelöscht oder die Sheets-API ist im Projekt nicht aktiv |
| Im Log des Agenten: „can't write due: the sheet has no 'Due' column“ | Die Spalte unter `columns:` zuordnen; geändert wurde nichts |

## Datenschutz

Die Tabelle liegt bei Google, ihr Inhalt ist also so privat wie Deine Freigaben. Das Sprachmodell läuft weiterhin auf Deinem eigenen Rechner: Was Leute dem Agenten im Chat schreiben, landet nur in Form der oben genannten Notizen und Feldänderungen in der Tabelle. Teile die Tabelle mit den Personen, die sie sehen sollen, nicht mit „jeder Person mit dem Link“.

## Grenzen

- **Keine Sofort-Updates.** Google Sheets hat dafür keine Webhooks. Die Tabelle wird gelesen, wenn der Agent sie braucht (Briefings, Chat-Antworten), höchstens einmal pro `cache_seconds`.
- **Ein winziges Schreib-Rennen.** Zwischen dem Lesen der Zeile und dem Schreiben der Zelle liegen Millisekunden. Verschiebt genau in diesem Moment jemand genau diese Zeile, kann die Änderung in der falschen Zeile landen; die Notiz in `agent-pm notes` zeigt trotzdem, was gemeint war.
- **Ein Aufgabenblatt pro Quelle.** Für mehrere Tabellen nimm [mehrere Quellen](sources.md).
