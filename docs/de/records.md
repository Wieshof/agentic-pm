# Einträge in Deinem Tracker

🇬🇧 [English](../records.md) · 🇩🇪 Deutsch

Ab Phase 4 führt der Agent die Einträge eines Projekts: Risiken, Entscheidungen, Änderungsanträge, Planentwürfe, Meilensteine und Erfahrungen. Er führt sie **in Deinem Tracker**, als ganz normale Einträge, die Dein Team auch ohne den Agenten lesen und bearbeiten kann ([ADR-0003](../adr/0003-pm-records-without-a-database.de.md)). Eine Datenbank des Agenten gibt es nicht.

> **Stand:** Die Grundlage (Schritt 4.0) ist gebaut, auch Planentwürfe mit einem einzigen Freigabelink, und ebenso die ersten Funktionen darauf: ein [Plan aus einem Ziel](#ein-plan-aus-einem-ziel) (4.1), das [RAID-Register](#das-raid-register) (4.2), [Änderungsanträge](#änderungsanträge) (4.3), [Basispläne](#basispläne) (4.4), der [monatliche Gesundheitscheck](#der-monatliche-gesundheitscheck) (4.5), [Entscheidungen und Besprechungen](#entscheidungen-und-besprechungen) (4.6) und [Qualität und Abschluss](#qualität) (4.7). Bei GitHub und Tabellen (`.xlsx` / `.csv`) kann er Einträge, Verknüpfungen und Meilensteine anlegen. Reihenfolge und Entscheidungen: [Plan für Phase 4](plan-phase-4.md).

## Wie ein Eintrag aussieht

Ein Eintrag ist ein Ticket mit einem Typ. Tracker mit eigenen Eintragstypen (Jira, Azure DevOps, OpenProject) werden diese nutzen. Die anderen bekommen ein Label:

| Eintrag | Label |
|---------|-------|
| Risiko, Annahme, Problem, Abhängigkeit | `type:risk`, `type:assumption`, `type:issue`, `type:dependency` |
| Änderungsantrag | `type:change-request` |
| Entscheidung | `type:decision` |
| Planentwurf | `type:plan-draft` |
| Erfahrungen | `type:lessons` |
| Meilenstein | der eigene Meilenstein des Trackers (GitHub), sonst `type:milestone` |

Angaben, für die der Tracker kein Feld hat, stehen in einem kleinen Block am Ende der Beschreibung. Den kannst Du auch selbst bearbeiten:

````markdown
```agent-pm
probability: 3
impact: 4
review: 2026-12-01
```
````

Der Agent ändert nur diesen Block und fasst den Text drumherum nie an.

### Dein Team nutzt schon andere Labels?

Sag es dem Agenten einmal in der `team.yaml`. Typen, die Du weglässt, behalten ihr Standard-Label:

```yaml
project:
  record_labels:
    risk: kind/risk
    decision: adr
```

`agent-pm validate` lehnt unbekannte Typen ab, und auch zwei Typen mit demselben Label.

## Was er anlegen darf

Für das Anlegen gelten dieselben Stufen wie für jede andere Änderung ([was er ändern darf](guardrails.md)):

| Was | Wer „ja“ sagt |
|-----|---------------|
| Ein Risiko, eine Annahme, ein Problem, eine Abhängigkeit, eine Entscheidung, einen Änderungsantrag oder einen Eintrag für Erfahrungen vorschlagen | Niemand: geringes Risiko, protokolliert, und Du kannst den Eintrag schließen, wenn Du anderer Meinung bist |
| Eine Abhängigkeit zwischen zwei Einträgen | Niemand: geringes Risiko, protokolliert |
| Eine Aufgabe aus Besprechungsnotizen | Die Person, die sie übernehmen soll. Es kann nur *ihre* Aufgabe werden |
| Andere neue Arbeitspakete und Meilensteine | Immer eine Teamleitung. Sie kommen aus einem freigegebenen Planentwurf oder Änderungsantrag, nie einfach so |

Jeder angelegte Eintrag trägt in der Beschreibung die signierte Protokollzeile: wer ihn ausgelöst hat, über welchen Kanal und warum. Den Webhook für einen Eintrag, den der Agent selbst angelegt hat, ignoriert er, damit er nie auf seine eigenen Änderungen reagiert.

Bei mehreren Trackern ([Quellen](sources.md)) entsteht ein Eintrag in genau einer Quelle. Titel und Text werden geprüft wie bei jeder anderen Änderung: Nichts über eine `strict`-Quelle landet anderswo, und Verbindungen zwischen Quellen bleiben Nahtstellen, nie Verknüpfungen im Tracker.

## Planentwürfe

Ein Plan kann Dutzende Einträge haben, zu viele für je einen Freigabelink. Deshalb schreibt der Agent den ganzen Plan als **einen** Eintrag `type:plan-draft`:

- Oben steht der Plan zum Lesen: Ziel, Meilensteine, Arbeitspakete mit Zuständigen, Schätzung und Termin, und offene Fragen.
- Darunter steht ein `agent-pm-plan`-Block mit demselben Plan als YAML. Angelegt wird, was in diesem Block steht.

Die Teamleitungen bekommen einen einzigen Link. Die Freigabeseite zeigt den Plan so, wie er gerade im YAML-Block steht, Du siehst also immer genau das, was angelegt würde. Das Ansehen der Seite ändert nie etwas.

| Was passiert | Ergebnis |
|--------------|----------|
| Eine Teamleitung gibt frei | Zuerst die Meilensteine, dann die Arbeitspakete in der Reihenfolge ihrer Abhängigkeiten, mit Zuständigen, Schätzungen, Terminen und Verknüpfungen. Der Entwurf bekommt eine Liste von allem, was angelegt wurde, und wird geschlossen. |
| Eine Teamleitung lehnt ab | Nichts wird angelegt, und der Link ist für alle verbraucht. |
| Jemand hat das YAML nach dem Versand des Links bearbeitet | Nichts wird angelegt. Die Teamleitungen bekommen einen neuen Link für die aktuelle Fassung. |
| Das YAML ist nicht mehr lesbar | Nichts wird angelegt. Ein Hinweis am Entwurf sagt, was nicht stimmt. |
| Der Tracker ist mittendrin ausgefallen | Gib einfach noch einmal frei: Was schon da ist, wird weiterverwendet, der Rest angelegt. Nichts entsteht doppelt. |
| Wer freigibt, ist keine Teamleitung mehr | Nichts wird angelegt. |

Der Link trägt nur den Entwurf und einen Hash seines Plans, deshalb bleibt er kurz, egal wie groß der Plan ist. Zuständige werden über ihr Kürzel aus der `team.yaml` zugeordnet; wer nicht zur Quelle gehört, bleibt ohne Zuständigkeit.

## Ein Plan aus einem Ziel

Beschreib ein Ziel, und der Agent entwirft den Plan dazu. Fragen kann jede und jeder im Team:

- **E-Mail oder Chat:** Beginn die Nachricht mit `/plan` (oder `plan:`), dann das Ziel. Per E-Mail geht auch ein Betreff wie `Plan: Flyer für den Tag der offenen Tür`, mit den Details im Text. In einer [Sprachnachricht](chat.md#sprachnachrichten) sagst Du „Mach einen Plan für …“.
- **Kommandozeile:** `agent-pm plan --from ziel.md` zeigt den Entwurf, ohne etwas zu schreiben. Mit `--propose --as <Kürzel>` wird er geschrieben, und die Teamleitungen werden gefragt.

So läuft es ab:

1. Das lokale Modell entwirft Meilensteine, Arbeitspakete mit Abnahmekriterien, grobe Schätzungen, Abhängigkeiten und die **offenen Fragen**, die es beantwortet haben möchte. Es schreibt in der Ticketsprache, auch wenn das Ziel in einer anderen Sprache kommt.
2. Bevor jemand den Entwurf sieht, wird er geprüft: Jedes Arbeitspaket gehört zu einem Meilenstein, Schätzungen liegen zwischen einer halben Stunde und vier Wochen, Zuständige sind echte Personen aus der `team.yaml`, keine Ticketnummer ist erfunden, es gibt keine Abhängigkeiten im Kreis, und der Text ist in der Ticketsprache. Liegt das Modell daneben, bekommt es mit der Liste der Probleme einen zweiten Versuch.
3. Die Termine ergeben sich aus Abhängigkeiten und Schätzungen, Montag bis Freitag, ab heute. Hätte jemand neben der bestehenden Arbeit mehr fällig, als hineinpasst, wird daraus eine offene Frage im Entwurf.
4. Der Entwurf wird als ein Eintrag `type:plan-draft` geschrieben (siehe [Planentwürfe](#planentwürfe)), und die Teamleitungen bekommen ihren Freigabelink. Du bekommst eine Antwort mit den offenen Fragen; beantworte sie oder bearbeite den Entwurf direkt.

Schafft das Modell keinen Plan, der die Prüfung besteht, oder gibt es kein Modell, bekommst Du stattdessen einen kleinen Startplan: einen Meilenstein, ein Arbeitspaket „Ziel klären“ und Fragen zu Umfang, Zieltermin und Erfolg. Ein schwacher Plan wird nie vorgeschlagen.

Bei mehreren Trackern landet der Plan in der Quelle der Nachricht, auf die Du geantwortet hast, oder in Deiner einzigen Quelle. Ist das unklar, fragt der Agent nach.

Um lokale Modelle dafür zu vergleichen: `agent-pm eval --suite wbs --model <Modell>`.

## Das RAID-Register

Risiken, Annahmen, Probleme und Abhängigkeiten sind ganz normale Einträge mit dem Label `type:risk`, `type:assumption`, `type:issue` oder `type:dependency`. Leg jederzeit selbst welche an. Die Details stehen im `agent-pm`-Block des Eintrags:

````markdown
```agent-pm
probability: 3        # 1 (unwahrscheinlich) bis 5 (fast sicher)
impact: 4             # 1 (gering) bis 5 (schwer)
mitigation: Zweites Angebot beim Lieferanten einholen
review: 2026-12-14    # wann jemand wieder draufschauen sollte
```
````

- **Zuständig:** wem der Eintrag zugewiesen ist.
- **Wert:** Wahrscheinlichkeit mal Auswirkung, also 1 bis 25. Ein Problem passiert schon, deshalb zählt seine Wahrscheinlichkeit als 5.

### Was der Agent selbst ergänzt

Der Agent schlägt Risiken aus dem vor, was er ohnehin im Tracker sieht:

- **Verzug:** eine Aufgabe, die ihren Termin verpasst, weil etwas, worauf sie wartet, nicht rechtzeitig fertig wird.
- **Termine auf der anderen Seite:** eine Aufgabe, die auf eine andere Quelle wartet (einen Lieferanten, ein anderes Team, siehe [Nahtstellen](sources.md)), deren Prognose nach dem eigenen Termin liegt.

Jeder Vorschlag ist ein Eintrag `type:risk` mit einer ersten Schätzung für Wahrscheinlichkeit und Auswirkung, einem Prüftermin in einer Woche und einer Frage, die die Gegenmaßnahme anstößt. Freigeben muss das niemand: Es ist risikoarm und protokolliert, und wenn Du anderer Meinung bist, schließ den Eintrag. Ein geschlossener Vorschlag kommt nie wieder. Höchstens fünf kommen an einem Tag.

Aus Widersprüchen zwischen einer Nachricht und dem Tracker schlägt er keine Risiken vor: Die klärt er schon, indem er [die Person fragt, die es weiß](guardrails.md).

### Wo Du es siehst

- **Notiz zum Tagesende (Teamleitungen):** was heute neu im Register ist, Risiken, deren Wert gestiegen ist, Einträge ohne Zuständige und Einträge, deren Prüfung überfällig ist.
- **Morgen-Brief (Zuständige):** Deine Einträge, die heute wieder angesehen werden sollten.
- **Wochen-Digest (Teamleitungen):** der Wert jedes offenen Eintrags über die letzten Wochen, etwa `4 → 8 → 12 ↑`.

Eine Datenbank des Agenten gibt es dafür nicht. „Neu“ und „gestiegen“ kommen aus zwei Zeilen, die der Agent im selben Block pflegt: `raised` (der Tag, an dem er den Eintrag zuerst gesehen hat) und `trend` (ein Wert pro Woche, geschrieben vom Wochen-Digest). Dafür braucht es einen Tracker, in dem der Agent den Text eines Eintrags ändern kann, heute also GitHub. In anderen Trackern siehst Du das Register, Einträge ohne Zuständige und Prüftermine trotzdem, nur ohne „neu“ und Verlauf.

Risiken, Planentwürfe und andere Einträge zählen nie als Arbeit: Sie tauchen weder als überfällige Aufgaben noch in der Auslastung von jemandem auf.

## Änderungsanträge

Bittet jemand in irgendeinem Kanal um mehr bei einer Aufgabe („Könntest Du auch noch einen CSV-Export einbauen?“), gibt der Agent das nicht nur weiter. Er schreibt einen Eintrag `type:change-request` mit:

- **der Bitte in den eigenen Worten der Person**, zitiert, dazu wer gefragt hat, wie und zu welcher Aufgabe
- **der Auswirkung auf den Zeitplan**: Die neue Arbeit wird wie ein [Plan aus einem Ziel](#ein-plan-aus-einem-ziel) entworfen und ab heute eingeplant, und die Aufgabe, um die es ging, wartet darauf. Der Antrag sagt, wie viel Aufwand das ist, wann die neue Arbeit fertig sein könnte, ob sich der Termin der Aufgabe verschiebt und um wie viele Arbeitstage, welche wartenden Aufgaben überholt würden und wer mehr fällig hätte, als hineinpasst.
- **den offenen Risiken** aus dem [RAID-Register](#das-raid-register) zu dieser Aufgabe und zu denen, die auf sie warten, das höchste zuerst. Ein Risiko zählt, wenn es die Aufgabe nennt (wie „#12“) oder mit ihr verknüpft ist.
- **den neuen Arbeitspaketen**, im selben `agent-pm-plan`-Block wie bei einem Planentwurf, damit Du sie vor der Entscheidung bearbeiten kannst

Die Teamleitungen bekommen einen Freigabelink, mit der Auswirkung in der Nachricht. **Vor der Freigabe gibt es kein einziges Arbeitspaket.** Dann:

| Was passiert | Ergebnis |
|--------------|----------|
| Eine Teamleitung gibt frei | Die Arbeitspakete werden wie bei einem Planentwurf angelegt. Die Aufgabe, um die es ging, wird so verknüpft, dass sie auf das letzte davon wartet. Der Antrag wird mit einer Liste des Angelegten geschlossen. |
| Eine Teamleitung lehnt ab | Nichts wird angelegt. |
| Jemand hat den Antrag nach dem Versand des Links bearbeitet | Nichts wird angelegt, und die Teamleitungen bekommen einen neuen Link. |

Wer gefragt hat, bekommt eine kurze Antwort mit der Nummer des Antrags und der Auswirkung in einer Zeile. Die Nachricht bleibt außerdem wie bisher als Notiz an der Aufgabe.

Dafür braucht es Freigaben (`AGENT_PM_SIGNING_KEY`) und einen Tracker, der anlegen kann. Ohne sie bekommen die Teamleitungen wie bisher nur Bescheid.

## Basispläne

Ein Basisplan ist das, was vereinbart wurde: jedes offene Arbeitspaket mit Termin und Meilenstein, und der Termin jedes Meilensteins (der späteste Termin seiner Arbeitspakete). Er ist eine JSON-Datei in Deinem Repository, `.agent-pm/baselines/JJJJ-MM-TT.json`.

Der Agent schreibt ihn nie direkt in Deinen Hauptzweig. Er öffnet einen **Pull Request**, und der Basisplan gilt, sobald eine Teamleitung ihn zusammenführt. Einen Basisplan zu verschieben braucht also immer eine Teamleitung, und die Geschichte der Basispläne ist einfach die Geschichte Deines Repositorys.

Der Agent schlägt einen neuen Basisplan vor:

- wenn eine Teamleitung einen [Planentwurf](#planentwürfe) oder einen [Änderungsantrag](#änderungsanträge) freigibt. Die Freigabenotiz am Entwurf verlinkt den Pull Request.
- wenn Du darum bittest: `agent-pm baseline --propose --reason "Neuer Starttermin vereinbart"`. Ohne `--propose` zeigt `agent-pm baseline` nur den Verzug und den kritischen Pfad.

Im **Wochen-Digest** sehen die Teamleitungen dann:

- **den Verzug pro Meilenstein:** den vereinbarten Termin neben der heutigen Prognose, etwa `Beta: geplant 2027-01-15, jetzt 2027-01-20 (5 Tage später)`, und wie viele Meilensteine im Plan sind
- **den kritischen Pfad:** die Kette von Aufgaben mit dem wenigsten Spielraum, und wie viel Puffer noch bleibt (oder wie spät es ist)

Der Puffer ergibt sich aus Abhängigkeiten und Schätzungen: wie viele Tage sich eine Aufgabe verschieben kann, bevor ihr eigener Termin oder der Termin von etwas, das auf sie wartet, verpasst wird.

Dafür braucht es einen Tracker mit Repository, in dem der Agent Pull Requests öffnen kann, heute also GitHub. In anderen Trackern bekommst Du den kritischen Pfad im Digest trotzdem.

## Der monatliche Gesundheitscheck

Einmal im Monat (`monthly_health_check` in [Deinem Takt](running.md), standardmäßig am letzten Freitag) bekommt jede Teamleitung einen kurzen Bericht über die letzten 30 Tage ihres Teils des Projekts. Er wird live aus Tracker und Repository berechnet, mit festen Regeln und ohne Raten durch ein Modell:

| Bereich | Was er zählt | 🟠 gelb, wenn | 🔴 rot, wenn |
|---|---|---|---|
| **Zeitplan** | Anteil der erledigten Arbeit, die bis zu ihrem Termin fertig war, und jeder Meilenstein gegen den neuesten [Basisplan](#basispläne) | ein Meilenstein im Verzug ist, oder unter 85 % pünktlich | ein Meilenstein mehr als 7 Tage im Verzug ist, oder unter 60 % pünktlich |
| **Umfang** | gestellte [Änderungsanträge](#änderungsanträge): freigegeben, abgelehnt, offen, und um wie viele Tage die freigegebenen Termine verschoben haben | überhaupt Termine verschoben wurden, oder 3 oder mehr Anträge | Termine um mehr als 10 Tage verschoben wurden, oder mehr als 5 Anträge |
| **Risiken** | offene [RAID-Einträge](#das-raid-register), die hohen (Wert 12 oder mehr), ihr Alter, überfällige Prüfungen, Einträge ohne Zuständige, und wie viele wie schnell erledigt wurden | ein hoher Eintrag, eine überfällige Prüfung oder ein Eintrag ohne Zuständige | ein Wert von 20 oder mehr, oder 3 oder mehr hohe Einträge |
| **Qualität** | [Abnahmekriterien, Tests und Abnahmetests](#qualität) je Meilenstein, und offene Fehler über vier Wochen | die Fehler mehr geworden sind, ein dringender offen ist, fertige Arbeit nicht abgehakte Kriterien hat, oder Tests für einen Meilenstein offen sind, der in höchstens 14 Tagen fällig ist | 5 oder mehr offene Fehler als vor vier Wochen, oder Tests für einen Meilenstein offen sind, dessen Termin vorbei ist |
| **Wissen** | wie viele erledigte Aufgaben ein How-to bekommen haben | unter 30 % | – |

Ein Bereich ohne Daten (keine Termine, kein Basisplan, nichts erledigt) ist ⚪ grau, nicht grün. Jeder Bereich zeigt seine Zahlen und die Gründe, warum er nicht grün ist. Am Ende stehen die **nötigen Entscheidungen**: Änderungsanträge und Planentwürfe, die auf Freigabe warten, verrutschte Meilensteine, hohe Risiken ohne Zuständige.

Wie alles andere geht es um die Arbeit, nie um Menschen: keine Namen, keine Zahlen pro Person ([ADR-0004](../adr/0004-people-data-boundaries.de.md)).

Jederzeit ansehen: `agent-pm health` (oder `agent-pm health --demo`).

## Entscheidungen und Besprechungen

„Warum haben wir das noch mal so gemacht?“ Der Agent hält Entscheidungen dort fest, wo gearbeitet wird, entwirft Deine nächste Agenda und macht aus Besprechungsnotizen Entscheidungen und Aufgaben. Schreib ihm per E-Mail oder Chat:

| Du schickst | Was passiert |
|-------------|--------------|
| `/entscheidung Wir liefern ohne Export aus, die Buchhaltung braucht ihn erst im März` | Wird ein `type:decision`-Eintrag mit Datum und Absender. Nennst Du eine Aufgabe („#12“), bekommt sie einen Verweis darauf |
| `/tagesordnung` | Ein Agenda-Entwurf: was auf eine Entscheidung wartet, welche Risiken einen Blick brauchen, was in den letzten zwei Wochen entschieden wurde |
| `/notizen` und Deine Besprechungsnotizen | Entscheidungen werden festgehalten, und alle mit einer Aufgabe werden um Bestätigung gebeten |
| `/warum haben wir den Export gestrichen` | Die festgehaltene Entscheidung im Originalwortlaut, mit Datum und Link. „Warum haben wir …?“ klappt auch |

Per E-Mail geht es auch über den Betreff: `Entscheidung: …` oder `Protokoll: …`. Die englischen Wörter (`/decision`, `/notes`, `/agenda`, `/why`) funktionieren in jedem Projekt.

**Entscheidungen im Gespräch.** Antwortet jemand bei einer Aufgabe „wir haben uns auf Anbieter B geeinigt“, erkennt das lokale Modell das. Die Antwort bleibt an der Aufgabe, und die Entscheidung wird zusätzlich festgehalten. Eine offene Entscheidung gilt; schließ sie, wenn sie nicht mehr gilt.

**Aufgaben brauchen ein Ja der zuständigen Person.** Sie bekommt einen Link mit Titel und Termin. Erst wenn sie bestätigt, gibt es die Aufgabe, und zwar für sie. Lehnt sie ab, erfährt es die Person, die die Notizen geschickt hat. Ist nicht klar, wer etwas macht, kommt der Punkt zurück, und niemand wird geraten.

**Nichts wird erfunden.** Zahlen, Ticketnummern und Personen, die nicht in den Notizen stehen, werden verworfen, und ein Termin zählt nur, wenn er wörtlich in den Notizen steht. Ohne Modell klappen Zeilen wie diese immer:

```text
Entscheidung: Wir liefern ohne Export aus.
Aufgabe: Sam: Angebot schicken bis Freitag
```

**Die Notizen selbst werden nicht aufbewahrt.** Nur Entscheidungen und Aufgaben bleiben, damit keine Nebenbemerkung im Tracker landet.

**Lieber Dateien?** Mit `decision_log: repo` unter `project:` werden Entscheidungen zu Markdown-Dateien in `.agent-pm/decisions/`, vorgeschlagen als Pull Request. Sie gelten, sobald er zusammengeführt ist.

Im Terminal: `agent-pm agenda` und `agent-pm why "Export gestrichen"`.

## Qualität

Der Agent liest die Qualität aus ganz normalen Einträgen, Du musst nichts zusätzlich ausfüllen:

| Was | Wie Dein Team es festhält |
|---|---|
| **Abnahmekriterien** | Kästchen zum Abhaken unter der Überschrift „Abnahmekriterien“ (oder „Akzeptanzkriterien“) in der Aufgabe. Abgehakt heißt erfüllt. Pläne, die der Agent entwirft, haben sie schon |
| **Tests** | Aufgaben mit dem Label `test` oder `qa`. Erledigt heißt bestanden |
| **Abnahmetests (UAT)** | Aufgaben mit dem Label `uat` oder `abnahmetest`. Erledigt heißt abgenommen |
| **Fehler** | Aufgaben mit dem Label `bug` oder `fehler` |

Im Wochenüberblick für die Teamleitung steht dazu ein kurzer Abschnitt, aber nur, solange noch etwas zu prüfen ist:

```text
🧪 Qualität
  • Beta: 5 von 8 Abnahmekriterien erfüllt · Tests 3 von 4 · Abnahmetests 0 von 2 · 1 offener Fehler
  • fertig, aber nicht jedes Kriterium ist abgehakt: #12
  • Fehler: 4 → 4 → 6 → 5 → 3 ↓ offen über vier Wochen (2 neu, 3 behoben)
```

Der monatliche Gesundheitscheck hat einen Bereich Qualität mit denselben Zahlen. Der Agent blockiert nichts und öffnet nichts wieder: Er zeigt, was nicht abgehakt ist, und Du entscheidest.

Für den Trend muss bekannt sein, wann ein Fehler gemeldet wurde. GitHub, Gitea und OpenProject wissen das, Tabellen nicht. Dort siehst Du nur, wie viele offen sind.

## Ein Projekt abschließen

Zwei Befehle für die Teamleitung, in jedem Chat oder per E-Mail:

**`/erfahrungen`** legt einen Eintrag `type:lessons` an und stellt allen im Projekt eine einzige Frage in ihrem eigenen Kanal: Was sollten wir nächstes Mal genauso machen, und was anders? Eine einfache Antwort genügt. Sie steht dann Wort für Wort als Kommentar an diesem Eintrag, wo das Team sie lesen kann, und das sagt die Frage auch. Niemand wird erinnert, und niemand wird aufgelistet, weil die Antwort fehlt. Kommentare direkt im Tracker werden nicht übernommen, nur Antworten an den Agenten.

**`/abschluss`** berechnet den Abschlussbericht:

- geliefert gegenüber geplant, ab dem ersten [Basisplan](#basispläne), mit geplantem, vereinbartem und tatsächlichem Termin je Meilenstein
- Änderungsanträge: freigegeben, abgelehnt, noch offen
- Abnahme, Tests und Fehler
- was übergeben wird: offene Arbeit, offene Risiken, nicht entschiedene Änderungsanträge, und für welche Arbeit noch niemand zuständig ist
- Entscheidungen, die weiter gelten, und die Erfahrungen, ohne Namen

Du bekommst eine kurze Zusammenfassung und einen Pull Request mit zwei Dateien zum Nachlesen für das nächste Projekt: `.agent-pm/closure/<Datum>.md` und `.agent-pm/lessons/<Datum>.md`. Gültig ist der Bericht, sobald eine Teamleitung ihn zusammenführt. Bei Trackern ohne Repository bekommst Du stattdessen den ganzen Bericht als Nachricht.

Ohne Basisplan funktioniert der Bericht auch, er kann dann aber nur sagen, was geliefert wurde, nicht, wie das zum Plan passt.

Erst einmal ansehen: `agent-pm closure` gibt den Bericht aus und ändert nichts (`--propose --as <Teamleitung>` öffnet den Pull Request). Bei mehreren Trackern wird jede Quelle für sich abgeschlossen (`--source`).

## Welche Tracker anlegen können

Die Spalte **PM-Einträge** unter [unterstützte Tracker](trackers.md) zeigt, wie jeder Tracker Einträge führt, und ✍️ markiert die Tracker, in denen agent-pm schon anlegen kann. Heute sind das GitHub und lokale Tabellen. Jeder andere Adapter sagt klar „noch nicht“, statt auf halbem Weg abzubrechen.

Bei GitHub:
- Ein Issue bekommt Labels, Zuständige, Meilenstein und die Zeilen `Due:` / `Estimate:` in einer einzigen Anfrage.
- Abhängigkeiten nutzen die Blocked-by-Verknüpfungen von GitHub. Wo es die nicht gibt (ältere GitHub-Enterprise-Versionen), schreibt der Agent eine Zeile `Blocked by #N` in die Beschreibung und liest sie genauso.
- Ein übergeordneter Eintrag wird zum Sub-Issue.
- Ein Meilenstein wird nur einmal angelegt. Gibt es schon einen mit demselben Namen, nutzt er diesen.

Bei Tabellen (`.xlsx` / `.csv`, mit `allow_writes: true`):
- Einträge liegen in eigenen Blättern des Agenten (`Plan draft`, `RAID`, `Changes`, `Decisions`, `Milestones`, `Notes`, `Dependencies`) oder in CSV-Dateien daneben (`plan-draft.csv`, `raid.csv`, …).
- Vor dem ersten Schreiben legt der Agent eine `.backup`-Sicherung an. Arbeitsmappen mit Diagrammen, Pivot-Tabellen, Bildern, Makros oder Formeln bleiben unangetastet; stattdessen schreibt er in `<Name>.agent-pm.xlsx`.
- Freigegebene Arbeitspakete werden höchstens als neue Zeilen an das Aufgabenblatt angehängt; bestehende Zeilen bleiben schreibgeschützt.
