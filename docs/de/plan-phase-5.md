# Plan für Phase 5: Scrum-Artefakte & gesprochene Briefings

🇬🇧 [English](../plan-phase-5.md) · 🇩🇪 Deutsch

- **Status:** geplant (nach Phase 4 und Phase 3 #13)
- **Datum:** 07.12.2026
- **Issues:** #17 (Scrum-Artefakte & Methodenunterstützung), #56 (selbstlernender Takt), #13 (Sprachagent, gemeinsam mit Phase 3)

Mit den Phasen 1–4 kann der Agent lesen, über E-Mail und Chat nachfassen und Projektunterlagen führen. Phase 5 ergänzt **Scrum-Abläufe, interaktive gesprochene Briefings und einen Arbeitstakt, der sich selbst verbessert** — ohne Datenbank ([ADR-0003](../adr/0003-pm-records-without-a-database.de.md)), ohne Bewertung von Personen ([ADR-0004](../adr/0004-people-data-boundaries.de.md)) und ohne ein separates Dashboard.

## Entscheidungen

| Frage | Entscheidung |
|-------|--------------|
| Artefakte umgestalten oder nur darüber berichten? | **Fest berechnet berichten; Umgestaltungen nur als Entwurf vorschlagen.** Der Agent teilt keine Stories, ändert keine Schätzungen und verschiebt keinen Sprint-Umfang eigenmächtig. Jeder Aufteilungs- oder Überhang-Vorschlag wird ein `type:plan-draft`-Entwurf mit einem Freigabelink für die Leitung (Mechanik aus Phase 4.0/4.1). |
| Wo liegen Sprint-Grenzen und -Ziele? | **Im Tracker**, nie in einer Datenbank des Agenten. Eigene Sprints/Iterationen, wo der Adapter sie kennt; bei GitHub und Tabellen ein Meilenstein (oder Label `sprint:<Name>`) plus ein `agent-pm`-Block am Sprint-Eintrag (`start`, `end`, `goal`). |
| Wo liegt die Definition of Done (DoD)? | **`project.dod` in `.agent-pm/team.yaml`**, versioniert im Repository. Wird fest berechnet aus Live-Daten zu Tracker, PRs, CI und How-tos geprüft. Fehlende Punkte werden gemeldet oder erfragt — nie als harte Merge-Blockade durchgesetzt. |
| Wie funktionieren gesprochene Briefings, bevor Telefonie (#13) fertig ist? | **Zwei Stufen hinter einem gemeinsamen `BriefingSession`-Kern.** Stufe 1 liefert lokale TTS-Audio-Briefings als Sprachnachricht über Matrix/Signal (`BriefFormat.VOICE`) mit Rückfragen per Sprachnachricht. Stufe 2 hängt dieselbe Frage-Antwort-Schleife an echte Telefonate, sobald #13 steht. |
| Wo läuft Text-to-Speech (TTS)? | **Lokal und nur im Arbeitsspeicher** hinter einem Protokoll `agentic_pm.tts.Synthesizer` (Piper / Kokoro im Prozess oder ein selbst betriebener OpenAI-kompatibler Audio-Endpunkt), analog zu `agentic_pm.speech.Transcriber` ([ADR-0001](../adr/0001-tech-stack-and-llm.de.md)). |
| Wie verbessert der Agent seinen Takt (#56), ohne Personen zu überwachen? | **Nur Aggregate auf Projekt- und Kanalebene** ([ADR-0004](../adr/0004-people-data-boundaries.de.md)). Die monatliche Prüfung schlägt Änderungen an `cadence:` in `.agent-pm/team.yaml` als Pull Request vor. Keine Antwortzeiten-Scores oder Einzelrankings. |

## Voraussetzungen aus Phase 3 und Phase 4

Phase 5 nutzt Bausteine weiter, die bereits gebaut oder geplant sind:

- **Repo-Schreiber aus Phase 4.0** (Branch + Commit + Pull Request über die GitHub-/Gitea-API): nötig für Review-/Retro-Dateien im Repository und `#56`-Pull-Requests an `.agent-pm/team.yaml`.
- **Eintrags- und Planentwurf-Mechanik aus Phase 4.0/4.1** (`agentic_pm.records`, `agentic_pm.plans`, `Guard`): nötig für Sprint-Einträge, Retro-Aufgaben und Story-Aufteilungsvorschläge.
- **Speech-to-Text aus Phase 3** (`agentic_pm.speech`, bereits gebaut): wird für Sprachnachricht-Rückfragen wiederverwendet; Phase 3 `#13` (ein- und ausgehende Anrufe) wird erst für Live-Telefonate (Schritt 5.4b) gebraucht, nicht für Sprachnachricht-Briefings (Schritt 5.4a).

## Schritte

### 5.0 Grundlage für Sprints & DoD (`#17`)

Adapter- und Konfigurationsschicht erhalten eine schlanke, trackerneutrale Sicht auf Sprints und Definition of Done, ohne bestehende Kanban- oder klassische Projekte zu verändern.

- **Adapter-Modell (`adapters/base.py`):** optionales Sprint-Feld an `Task` (`sprint: str | None`) sowie ein schlankes `Sprint`-Modell (`name`, `start`, `end`, `goal`, `state`), befüllt aus Meilensteinen oder Sprint-Labels/-Feldern. Tracker ohne Sprints lassen `sprint=None`.
- **`team.yaml` (`config/team.py`):**
  - `project.methodology`: `kanban` (Standard) | `scrum` | `hybrid`, damit Scrum-Rituale nur nach Opt-in laufen.
  - `project.dod`: Liste fest berechneter Prüfungen (z. B. `acceptance_checked`, `linked_pr_merged`, `ci_green`, `howto_attached`, `estimate_set`), geprüft durch `agent-pm validate`.
  - `cadence.daily_scrum`, `cadence.sprint_review`, `cadence.cadence_review` (optionale `CadenceSpec`-Felder).
- **Fertig, wenn:** `agent-pm validate` Scrum- und DoD-Einstellungen prüft und bestehende Nicht-Scrum-Konfigurationen unverändert laufen.

### 5.1 Scrum-Kennzahlen, DoD-Prüfungen & Backlog-Pflege (`#17`)

Fest berechnete Sprint-Gesundheit bei jedem Lauf (`agentic_pm.engine.scrum`), ohne geratene Zahlen vom LLM.

- **Product-Backlog-Pflege:** markiert veraltete Einträge (seit `N` Tagen unverändert), fehlende Abnahmekriterien oder fehlende Schätzungen und speist gezielte Klärungsfragen in die bestehenden `completeness`- und `followup`-Abläufe ein.
- **Sprint-Backlog & Burndown:** berechnet zugesagten gegen erledigten Umfang (Anzahl und `estimate_hours`), nachträglich hinzugekommenen Umfang, Überhang-Risiko und eine kompakte Text-/Markdown-Burndown-Zusammenfassung für Briefings und Digests (kein separates Dashboard).
- **Definition-of-Done-Prüfungen:** wechselt eine Aufgabe auf `in_review` oder `done`, prüft der Agent `project.dod` gegen Abnahme-Häkchen, verknüpften PR-/CI-Status und angehängte How-tos. Fehlt etwas, folgt ein auditierter Hinweis am Ticket oder eine Nachfrage an die zuständige Person im Chat.
- **Fertig, wenn:** Unit- und Vertragstests Burndown-Rechnung, Erkennung veralteter Einträge und DoD-Prüfungen auf GitHub und dem In-Memory-Adapter ohne Fehlalarme bestätigen.

### 5.2 Asynchrones Daily Scrum (`#17`)

Ersetzt synchrone Statusrunden für verteilte Teams oder Personen ohne Tracker-Konto und bleibt strikt aufgabenbezogen.

- **Geplanter Auslöser (`cadence.daily_scrum`):** sendet aktiven Sprint-Mitwirkenden eine kurze Frage über ihren gewählten Kanal (Chat, E-Mail oder Sprachnachricht; unter Beachtung von `quiet_hours` und `interruptions`).
- **Gezielte Fragen:** höchstens 1–2 Fragen aus offenen Lücken ihrer laufenden Sprint-Aufgaben (was sich seit gestern bewegt hat, ob etwas blockiert), versehen mit `agentic_pm.chat.tags` für direkte Zuordnung per Antwort.
- **Aufgabenbezogene Team-Zusammenfassung:** Antworten aktualisieren Tickets über `Guard` (mittleres Risiko bei Eigenbestätigung von Status/Termin; geringes Risiko für Blocker-Notizen) und ergeben eine kurze **Team-Zusammenfassung nach Aufgaben** („Erledigt / In Arbeit / Blockiert“), nie nach Personen-Scorecards.
- **Invarianten nach ADR-0004:** keine Anwesenheitslisten, kein Anprangern („wer hat nicht geantwortet“) und keine personenbezogenen Velocity- oder Stimmungswerte.
- **Fertig, wenn:** ein simulierter 3-Personen-Sprint ein komplettes asynchrones Daily Scrum über Matrix/Signal/E-Mail durchläuft, Blockaden auf Antwort aktualisiert und eine aufgabenbezogene Zusammenfassung ohne jede Personenhistorie erzeugt.

### 5.3 Sprint-Review-, Retro-Entwürfe & Umgestaltungsvorschläge (`#17`)

Macht aus Live-Sprintdaten prüfbare Unterlagen und sichere Vorschläge zum Neuzuschnitt.

- **Sprint-Review-Entwurf:** wird am Sprint-Ende fest berechnet erstellt (geliefert vs. zugesagt, DoD-Quote, Überhang-Liste, verknüpfte PRs/How-tos, wesentliche Änderungen und Entscheidungen) und als `.agent-pm/reviews/<sprint>.md` per Pull Request geöffnet (oder am Sprint-Eintrag vermerkt).
- **Sprint-Retro-Impulse:** aus objektiven Sprint-Ereignissen abgeleitet (Umfangsänderungen mitten im Sprint, am längsten blockierte Aufgaben, wiederholte DoD-Lücken, Überhang-Gründe) — mit neutralen Prozessfragen („3 Einträge warteten > 2 Tage auf externes Review — was würde Reviews früher freimachen?“). Maßnahmen werden erst nach Bestätigung zu Aufgaben.
- **Vorschläge zur Artefakt-Umgestaltung:** überschreitet ein Eintrag eine Schätzgrenze (`max_item_hours`), rutscht wiederholt in den nächsten Sprint oder verlangt ein Thread nach Aufteilung, entwirft der Agent einen `type:plan-draft`-Vorschlag über das `Plan`-Modell und den signierten Freigabelink der Leitung aus Phase 4. Ablehnen lässt das Backlog unverändert.
- **Eval-Suite (`agent-pm eval --suite scrum`):** englische und deutsche Testfälle bewerten Review-Entwürfe, neutrale Retro-Fragen (ohne personenbezogene Wertungen) und gültige Aufteilungspläne auf lokalen Modellen.
- **Fertig, wenn:** am Sprint-Ende ein belegter Review-PR, neutrale Retro-Impulse und optional eine freigegebene Aufteilung entstehen, ohne dass IDs, Kennzahlen oder Personen erfunden werden.

### 5.4 Gesprochene Statusbriefings mit interaktiven Fragen & Antworten (`#13`, `BriefFormat.VOICE`)

Setzt den Archetyp **Listener** ([Architektur](architecture.md)) um: ein knappes Statusbriefing anhören und Rückfragen per Sprache stellen, lokal und im Arbeitsspeicher.

- **TTS-Abstraktion (`agentic_pm.tts`):** Protokoll `Synthesizer` (`synthesize(text, language) -> bytes`) mit lokalem Standard-Backend (Piper / Kokoro oder lokaler OpenAI-kompatibler TTS-Server), ohne Audiodateien auf Platte zu schreiben.
- **Skript-Compiler & Prüfung:** übersetzt `BriefData` + Sprint-Zusammenfassung in ein 60–90-Sekunden-Hörskript (kurze Sätze, keine rohen URLs, keine Markdown-Tabellen, klar gesprochene Ticketnummern), abgesichert durch eine feste Prüfung gegen erfundene Nummern, Termine oder Blocker.
- **Schritt 5.4a — Sprachnachricht-Briefings & Q&A (Matrix/Signal):** sendet das erzeugte Audio-Briefing an Personen mit `BriefFormat.VOICE` auf Matrix/Signal; gesprochene Rückfragen per Sprachnachricht werden im Arbeitsspeicher transkribiert (`agentic_pm.speech`), über `chat.tags` dem Briefing zugeordnet und aus Live-Trackerdaten mit einer gesprochenen plus kurzen Textantwort beantwortet.
- **Schritt 5.4b — Live-Telefon-Q&A (baut auf Phase 3 #13 auf):** bindet dieselbe `BriefingSession`-Schleife (Zustand nur für die Dauer des Anrufs im Arbeitsspeicher, automatischer Transkriptionshinweis gemäß [Leitplanken](guardrails.md)) an ein- und ausgehende Anrufe an.
- **Eval-Suite (`agent-pm eval --suite briefing_qa`):** bewertet Kürze und Vorlesbarkeit der Skripte sowie strenge Faktentreue bei Rückfragen auf Englisch und Deutsch.
- **Fertig, wenn:** eine Person mit `BriefFormat.VOICE` ein belegtes Audio-Briefing über Matrix/Signal erhält, per Sprachnachricht fragt „was blockiert #14?“ und eine korrekte gesprochene Antwort bekommt, ohne dass Audio- oder Transkriptdateien auf Platte bleiben.

### 5.5 Selbstlernender Takt (`#56`)

Macht den Arbeitstakt in `.agent-pm/team.yaml` zu einem lebenden Dokument, das monatlich gemeinsam geprüft wird.

- **Fest berechnete Takt-Diagnose:** wertet aggregierte, zustandslose Signale aus dem aktuellen Tracker-Stand und begrenzten Laufzählern aus (Anteil ruhiger Tage je Takt-Job, Anteil dringender Fragen bis `escalate_after_ignored`, alternde Backlog-Einträge, Zeitpunkt der DoD-Prüfungen).
- **Änderungsvorschlag + Pull Request:** schlägt eine behutsame Anpassung an `cadence:` vor (z. B. ein meist ruhiges `end_of_day` seltener auslösen, `weekly_digest` vor das Sprint Planning legen oder `daily_scrum` verschieben) — mit den exakten Zahlen in der PR-Beschreibung.
- **Menschliches Merge erforderlich:** nutzt den Repo-Schreiber aus Phase 4 für einen Pull Request an `.agent-pm/team.yaml`; der Agent ändert den Takt nie direkt auf dem Hauptbranch.
- **Prüfung nach ADR-0004:** stellt sicher, dass weder Begründung noch Diff die Reaktionszeit einzelner Personen bewerten oder personenbezogene Kennzahlen erzeugen.
- **Fertig, wenn:** ein monatlicher `cadence_review`-Lauf einen gültigen, von `agent-pm validate` akzeptierten PR an `team.yaml` mit nachprüfbaren Zahlen und ohne Personendaten öffnet.

## Risiken

- **Abhängigkeiten von Phase 3 (#13) und Phase 4 (Repo-Schreiber, 4.1-Pläne):** abgefedert, indem Sprachnachricht-Briefings auf Matrix/Signal (5.4a) unabhängig von Telefonaten (5.4b) ausgeliefert werden und der 4.0-Repo-Schreiber vor 5.3 und 5.5 steht.
- **Stand-up-Müdigkeit oder Eindruck von Überwachung:** abgefedert durch strikte Umsetzung von [ADR-0004](../adr/0004-people-data-boundaries.de.md) in Code und Tests — aufgabenbezogene Zusammenfassungen, keine Fehlzeiten-Listen und Taktvorschläge nur auf Projektebene.
- **Lokale TTS-Qualität und Ressourcenbedarf:** abgefedert über ein optionales Extra (wie `faster-whisper`), kurze Skripte unter 90 Sekunden und jederzeit verfügbaren Text-Fallback.
- **Halluzinationen bei gesprochenen Rückfragen auf kleinen lokalen Modellen:** abgefedert durch ausschließliche Übergabe von Live-Fakten aus `BriefData` / `DependencyGraph` und Wiederverwendung der strengen ID-/Datumsprüfung aus `briefs/summary.py`.

## Abschluss

Ein Team führt einen vollständigen Sprint Ende-zu-Ende durch — Backlog-Pflege, asynchrones Daily Scrum, DoD-Prüfungen, gesprochenes Briefing mit Sprach-Q&A, Entwürfe für Review/Retro und monatlicher Takt-PR — ohne separates Reporting-Dashboard.
