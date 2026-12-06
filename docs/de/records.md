# Einträge in Deinem Tracker

🇬🇧 [English](../records.md) · 🇩🇪 Deutsch

Ab Phase 4 führt der Agent die Einträge eines Projekts: Risiken, Entscheidungen, Änderungsanträge, Planentwürfe und Meilensteine. Er führt sie **in Deinem Tracker**, als ganz normale Einträge, die Dein Team auch ohne den Agenten lesen und bearbeiten kann ([ADR-0003](../adr/0003-pm-records-without-a-database.de.md)). Eine Datenbank des Agenten gibt es nicht.

> **Stand:** Die Grundlage (Schritt 4.0) ist gebaut. Bei GitHub kann er Einträge, Verknüpfungen und Meilensteine anlegen. Als Nächstes kommen die Funktionen, die darauf aufbauen: Planentwürfe aus einem Ziel, das RAID-Register und die Änderungssteuerung ([Plan für Phase 4](plan-phase-4.md)).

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

## Welche Tracker anlegen können

Die Spalte **PM-Einträge** unter [unterstützte Tracker](trackers.md) zeigt, wie jeder Tracker Einträge führt, und ✍️ markiert die Tracker, in denen agent-pm schon anlegen kann. Heute ist das GitHub. Jeder andere Adapter sagt klar „noch nicht“, statt auf halbem Weg abzubrechen.

Bei GitHub:
- Ein Issue bekommt Labels, Zuständige, Meilenstein und die Zeilen `Due:` / `Estimate:` in einer einzigen Anfrage.
- Abhängigkeiten nutzen die Blocked-by-Verknüpfungen von GitHub. Wo es die nicht gibt (ältere GitHub-Enterprise-Versionen), schreibt der Agent eine Zeile `Blocked by #N` in die Beschreibung und liest sie genauso.
- Ein übergeordneter Eintrag wird zum Sub-Issue.
- Ein Meilenstein wird nur einmal angelegt. Gibt es schon einen mit demselben Namen, nutzt er diesen.
