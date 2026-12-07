# Einträge in Deinem Tracker

🇬🇧 [English](../records.md) · 🇩🇪 Deutsch

Ab Phase 4 führt der Agent die Einträge eines Projekts: Risiken, Entscheidungen, Änderungsanträge, Planentwürfe und Meilensteine. Er führt sie **in Deinem Tracker**, als ganz normale Einträge, die Dein Team auch ohne den Agenten lesen und bearbeiten kann ([ADR-0003](../adr/0003-pm-records-without-a-database.de.md)). Eine Datenbank des Agenten gibt es nicht.

> **Stand:** Die Grundlage (Schritt 4.0) ist gebaut, auch Planentwürfe mit einem einzigen Freigabelink. Bei GitHub und Tabellen (`.xlsx` / `.csv`) kann er Einträge, Verknüpfungen und Meilensteine anlegen. Als Nächstes kommen die Funktionen, die darauf aufbauen: ein aus einem Ziel entworfener Plan, das RAID-Register und die Änderungssteuerung ([Plan für Phase 4](plan-phase-4.md)).

## Wie ein Eintrag aussieht

Ein Eintrag ist ein Ticket mit einem Typ. Tracker mit eigenen Eintragstypen (Jira, Azure DevOps, OpenProject) werden diese nutzen. Die anderen bekommen ein Label:

| Eintrag | Label |
|---------|-------|
| Risiko, Annahme, Problem, Abhängigkeit | `type:risk`, `type:assumption`, `type:issue`, `type:dependency` |
| Änderungsantrag | `type:change-request` |
| Entscheidung | `type:decision` |
| Planentwurf | `type:plan-draft` |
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
| Ein Risiko, eine Annahme, ein Problem, eine Abhängigkeit, eine Entscheidung oder einen Änderungsantrag vorschlagen | Niemand: geringes Risiko, protokolliert, und Du kannst den Eintrag schließen, wenn Du anderer Meinung bist |
| Eine Abhängigkeit zwischen zwei Einträgen | Niemand: geringes Risiko, protokolliert |
| Neue Arbeitspakete und Meilensteine | Immer eine Teamleitung. Sie kommen aus einem freigegebenen Planentwurf oder Änderungsantrag, nie einfach so |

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
