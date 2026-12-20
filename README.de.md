<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.svg">
    <img src="docs/assets/logo-light.svg" alt="Software Factory" width="420">
  </picture>
</h1>

<p align="center">
  <a href="https://github.com/HanSur94/software-factory/actions/workflows/selftest.yml"><img src="https://github.com/HanSur94/software-factory/actions/workflows/selftest.yml/badge.svg" alt="selftest"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-blue.svg" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/python-3.12-blue.svg" alt="Python 3.12">
</p>

Ein GitHub-Issue mit dem Label `factory:go` wird hier zu einem geprüften Pull Request: Agents planen, schreiben und prüfen den Code, ein getrennter Richter prüft das Ergebnis gegen Szenarien, die der Implementierer nie gesehen hat. Im Dark-Modus wird der Pull Request danach ohne Menschen gemergt; sonst mergst du von Hand.

<p align="center">
  <a href="https://hansur94.github.io/software-factory/"><img src="docs/assets/belt-de.svg" alt="Das Fließband: Ein Ticket fällt ein, Roboterarme stempeln, planen, schweißen und siegeln es, und es verlässt das Band als Pull Request" width="100%"></a>
</p>

<p align="center"><b><a href="https://hansur94.github.io/software-factory/">Projektseite</a></b> · <a href="#schnellstart">Schnellstart</a> · <a href="#board">Board</a> · <a href="CONTRIBUTING.de.md">Mitmachen</a></p>

> 🇬🇧 **English:** [README.md](README.md)

## Ein echtes Ticket

Kein nachgestelltes Beispiel: Das ist ein Lauf der Factory in einem Testprojekt, einer kleinen To-do-Liste für die Kommandozeile. Das Issue verlangte ein Kommando `todo remove N`. Zeiten und Kosten stammen aus den Dateien dieses Laufs.

| Station | Modell | Dauer | Kosten | Ergebnis |
|---|---|--:|--:|---|
| Eingang | Haiku 5.5 | 15 s | 0,004 $ | fester Auftrag, Größe S, 5 Abnahmekriterien |
| Planer | Fable 5.2 | 63 s | 0,175 $ | 1 Task, 9 Abnahmekriterien, 5 benannte Risiken |
| Plan-Prüfung | Opus 5.5 | 19 s | 0,165 $ | bestanden, 0 blockierende Punkte |
| Implementierer | Sonnet 5.5 | 27 s | 0,105 $ | `todo/cli.py` und `tests/test_cli.py` |
| Checks | – | < 1 s | – | Tests des Projekts grün |
| Reviewer | Opus 5.5 | 39 s | 0,232 $ | freigegeben, 0 blockierend, 5 Hinweise |
| Richter | Opus 5.5 | 53 s | 0,294 $ | 6 von 6 verborgenen Szenarien bestanden |
| **Summe** | | **3 min 37 s** | **0,98 $** | vom Label bis zum Urteil |

Dieses Ticket ist klein. In acht Tagen Betrieb in zwei privaten Projekten (16. bis 23. November 2026), gezählt aus den Zustandsdateien:

- **196** Tickets, 53 davon in Teil-Tickets aufgeteilt; **93** wurden zu einem Pull Request, 22 davon sind gemergt
- **76 %** der Pull Requests brauchten mindestens eine Nacharbeitsrunde (71 von 93)
- **37 min** Arbeitszeit der Agents je Ticket (Median); ein Viertel brauchte über 81 min
- **4,9 Mio.** Tokens je Ticket (Median, Cache-Lesezugriffe mitgezählt)
- **62 von 92** Tickets bestanden zuletzt alle Szenarien des Richters

Was noch nicht geht, steht unter [Stand](#stand).

## Schnellstart

Du brauchst:

- Python 3.12 und `pip install -r requirements.txt`
- die [GitHub CLI](https://cli.github.com/) `gh`, angemeldet mit `gh auth login`
- [Claude Code](https://claude.com/claude-code) und einem Claude-Abo; auf GitHub als Secret `CLAUDE_CODE_OAUTH_TOKEN` aus `claude setup-token`

```bash
git clone https://github.com/HanSur94/software-factory.git
cd software-factory
pip install -r requirements.txt
python3 -m factory board          # Board und Einstellungen unter http://127.0.0.1:8787
```

Im Board „+ Projekt verbinden“ wählen (siehe [Ein Projekt anbinden](#ein-projekt-anbinden)), dann an einem Issue das Label `factory:go` setzen. Ohne GitHub geht es auch: [Lokal laufen lassen](#lokal-laufen-lassen).

## Ablauf eines Tickets

| Station | Wer | Liest | Schreibt |
|---|---|---|---|
| Eingang | Haiku 5.5 | Issue | `ticket.json` mit festem Auftrag, oder eine Rückfrage im Issue |
| Planer | Fable 5.2 | Ticket, Repo | `plan.md`: Tasks mit Abnahmekriterien |
| Plan-Prüfung | Opus 5.5 | Ticket, Plan | `plan-review.json` |
| Designer (wahlweise) | Opus 5.5 | Ticket, Plan, Repo, Pencil | `tickets/<Ticket>/design/` auf dem Zustands-Branch: Beschreibung, Bilder, `.pen`-Datei; wartet in `gate` auf `/approve` |
| Implementierer | Sonnet 5.5 | einen Task | Code und Tests; unabhängige Tasks gleichzeitig, jeder im eigenen Ordner |
| Checks | Kommandos des Projekts | den Branch | Ergebnis; bei Fehlern fasst Haiku 5.5 die Logs zusammen |
| Design-Abgleich (wahlweise) | Sonnet 5.5 | Bilder von Entwurf und Bau | `design-check.json` |
| Reviewer | Opus 5.5 | Diff, Ticket, Plan | `review.md` |
| Tester (wahlweise) | Sonnet 5.5 | die laufende App in einem Chromium ohne Fenster | `test-report.json`: jedes Kriterium im Browser ausprobiert, mit Bildern |
| Richter | Opus 5.5 | gebauten Stand, Szenarien-Repo | `verdict.json`: Wert und Fehlerbild, nie der Szenario-Text |
| Auslieferung | Skript | Verdict | Pull Request und im Dark-Modus der Merge, oder die nächste Runde |

Jede Station startet mit frischem Kontext und sieht nur die Dateien ihrer Vorgänger. Gesteuert wird von einem normalen Skript (`factory/pipeline.py`), nicht von einem Agent: Es führt die Stationen in fester Reihenfolge aus, zählt Runden und Budget und hält an einem Limit an.

### Parallele Arbeiter

Tasks eines Plans, die nicht voneinander abhängen und verschiedene Dateien anfassen, laufen gleichzeitig. Jeder Arbeiter bekommt dafür einen eigenen Ordner: einen Git-Worktree `wt-<ticket>-<task>` auf einem eigenen Branch, der vom Stand des Ticket-Branches startet. Die Arbeiter sehen einander nicht.

Was zusammen laufen darf, entscheidet das Steuerskript und kein Agent. Es liest dazu `depends_on` und `files` der Tasks im Plan:

- Ein Task startet erst, wenn alles fertig ist, wovon er abhängt.
- Zwei Tasks, die dieselbe Datei oder denselben Ordner nennen, laufen nicht in derselben Welle.
- Ein Task ohne `files` läuft allein.
- Mehr als `pipeline.parallel_tasks` Arbeiter (Standard 3) laufen nie gleichzeitig; mit 1 läuft alles nacheinander.

Sind die Arbeiter einer Welle fertig, setzt das Skript ihre Commits nacheinander auf den Ticket-Branch und löscht die Ordner. Passt ein Commit nicht auf die anderen, wird er verworfen und sein Task läuft noch einmal im Ordner des Tickets, wo er sieht, was die anderen gebaut haben. Checks, Review und Richter prüfen wie bisher den zusammengeführten Stand. Das Restbudget des Tickets wird unter den Arbeitern einer Welle aufgeteilt. Fällt ein Arbeiter aus, hält das Ticket an; was die anderen fertig haben, bleibt erhalten.

Parallele Arbeiter verkürzen den Durchlauf. Kosten sparen sie nicht, und das Abo-Kontingent verbrauchen sie schneller.

**Auf mehreren Runnern.** Alle Arbeiter einer Welle laufen in einem Job auf einem Rechner; dessen Kerne, Arbeitsspeicher oder eine Unity-Lizenz begrenzen, wie breit eine Welle sein kann. Mit `pipeline.distributed_workers: true` gibt der Arbeits-Job die Welle stattdessen ab: Der Workflow startet einen Job je Task, jeden auf einem eigenen Runner. Ein Arbeiter-Job checkt den Ticket-Branch aus, wie er steht, arbeitet seinen Task ab und pusht seinen Commit auf einen eigenen Branch (`<Ticket-Branch>--<Task>`). Ein letzter Job setzt die Commits in der Reihenfolge des Plans auf den Ticket-Branch, wie eine lokale Welle es tut, und startet den Lauf, der mit dem Ticket weitermacht. Ein Commit, der nicht passt, oder ein Task, dessen Job sich nie gemeldet hat, läuft in diesem nächsten Lauf noch einmal, im Ordner des Tickets. Fällt ein Arbeiter aus, hält das Ticket an und behält, was die anderen fertig haben. Das Board zeigt zu jedem Lauf, auf welchem Runner er war.

Eine Welle wird nur abgegeben, wenn mindestens zwei Runner die Jobs nehmen können. Bei GitHubs Runnern ist das immer so. Bei eigenen Runnern liest die Factory die Liste der Runner; das Token eines Jobs darf sie nicht lesen, dann sagt `pipeline.worker_runners`, wie viele es sind (0, die Vorgabe, heißt unbekannt: Die Welle läuft wie bisher im Arbeits-Job). Jede abgegebene Welle kostet einen weiteren Lauf des Workflows, und ihre Jobs warten auf freie Runner wie jeder andere Job.

Solange eine Welle draußen ist, liest das Board, was jeder Arbeiter-Job bisher geschrieben hat: Unter „Technik“ steht jeder Arbeiter mit Stand und Runner („Arbeiter T2: läuft, Runner mac-2“), und die Live-Ansicht zeigt die Werkzeug-Aufrufe der Arbeiter nebeneinander. Ist die Welle eingesammelt, steht im Verlauf des Tickets, welcher Runner welchen Task gebaut hat.

**Ohne Modell ausprobieren.** Ein Trockenlauf, dessen Issue-Titel „wave of 3“ (2 bis 6) enthält, plant so viele unabhängige Tasks. Mit `pipeline.distributed_workers: true` in den Overrides des Projekts startet das die Arbeiter-Jobs und den Job `combine` auf echten Runnern und kostet keine Tokens: Actions → factory → Run workflow, Haken bei „Trockenlauf“, für ein Issue mit dem Titel zum Beispiel „Dry run: wave of 3“.

Auf GitHub sind das vier Jobs mit unterschiedlichen Rechten (`.github/workflows/run-ticket.yml`), und zwei weitere, wenn eine Welle abgegeben wird:

- `route` liest das Projektprofil und wählt die Runner
- `work` läuft von Eingang bis Review und pusht den Ticket-Branch
- `workers` arbeitet je Job einen Task einer Welle ab, `combine` führt ihre Commits zusammen (nur mit `pipeline.distributed_workers`)
- `judge` ist der einzige Job, der das Szenarien-Repo sieht; nur `verdict.json` verlässt ihn
- `deliver` öffnet den Pull Request oder startet die nächste Runde

## Aufbau

```
factory.yaml          alles Wählbare: Modelle, Reihenfolge, Schwellen, Limits, Runner
contracts/            Schemas der Vertragsdateien, je mit Versionsnummer
stations/             ein Prompt je Station
factory/              das Steuerskript
  pipeline.py           Reihenfolge, Schleifen, Budget, Parken
  stations.py           Station ausführen, Vertragsdatei prüfen
  agent.py              der ausführende Agent: Umgebung, Zeitlimit, Mitschnitt, Ergebnis
  harness/              je Agent-CLI ein Adapter (heute claude.py für Claude Code)
  hosts.py              Ticketsystem und Code-Host: GitHub oder lokale Dateien
  state.py              Zustand: Branch im Produkt-Repo oder lokaler Ordner
  judge.py, deliver.py  Richter und Auslieferung
  report.py             Kennzahlen aus dem Ereignisprotokoll
  board.py, board.html  Kanban-Board im Browser
  theme.css, theme.js   gemeinsames Aussehen von Board und Einstellungsseite, hell/dunkel/auto
action.yml            bringt den Code dieses Repos in die Jobs der Produkt-Repos
templates/product/    was ein Produkt-Repo braucht: Workflow, Profil, Issue-Vorlage
plugin/               interaktive Station: Skill factory-handoff
tests/                Vertragstests und der ganze Ablauf als Trockenlauf
```

Teilsysteme sprechen nur über Vertragsdateien miteinander. Ein Teil wird ausgetauscht, indem man seine Datei ersetzt und die Tests laufen lässt.

## Konfiguration

Drei Schichten bestimmen, wie die Factory arbeitet; jede überschreibt die davor:

1. `factory.yaml`: die dokumentierten Standardwerte
2. `settings.yaml`: was du für alle Projekte geändert hast, geschrieben von der Einstellungsseite
3. Abschnitt `overrides` im Profil eines Projekts: was nur dort anders ist

Das Ergebnis wird vor jedem Lauf gegen `contracts/config.schema.json` geprüft. Ein falscher Wert hält den Lauf mit einer Meldung an, die den Schlüssel nennt.

### Einstellungsseite

```bash
python3 -m factory board
```

Danach `http://127.0.0.1:8787/settings` öffnen (oder im Board oben rechts auf „Einstellungen“ klicken). Oben wählst du, wofür die Werte gelten:

- **Alle Projekte:** Speichern schreibt `settings.yaml`, und zwar nur, was von `factory.yaml` abweicht. Lokale Läufe nutzen die Werte sofort. Die Läufe auf GitHub lesen die Factory von `main`, deshalb committet und pusht „Speichern und veröffentlichen“ die Datei gleich mit. Was nur deinen Rechner betrifft, also die Projekte des Boards (`board.repos`, `board.local`) und die Maschinenüberwachung (`machine`), landet in `settings.local.yaml`. Git ignoriert diese Datei, damit deine Projektliste nicht mit der Factory veröffentlicht wird.
- **Ein Projekt:** Speichern schreibt den Abschnitt `overrides` in `.factory/profile.yaml` als Commit auf den Standard-Branch des Projekts. Leere Felder übernehmen den Wert für alle Projekte. Die Seite zeigt dort auch die Checks des Projekts und ob die beiden Zugänge (Secrets) gesetzt sind; eintragen musst du sie selbst.

Einstellbar sind der Ablauf (beratend, blockierend oder aus je Station, Zahl der Runden), die Auslieferung samt Regeln für das automatische Mergen, Schwellen und Budgets, je Station Modell, Effort, Budget, Zeitlimit, Ersatzmodell und Skills, die Runner, die Skill-Packs und das Board. Der Schalter **Dark-Modus** setzt alle Werte des Dark-Modus auf einmal (siehe „Dark-Modus“). Für alles ohne eigenes Feld gibt es unter „Erweitert“ `settings.yaml` als Text.

Die Seite ist die einzige Stelle des Boards, die schreibt. Sie nimmt nur Anfragen an, die von ihr selbst auf diesem Rechner kommen.

### Von Hand

Dieselben Werte lassen sich in den Dateien ändern. Die häufigsten Handgriffe:

- **Modell einer Rolle ändern:** die Zeile `model` unter `roles.<rolle>`.
- **Modell des Reviewers nach Größe der Änderung:** `roles.reviewer.by_size: [{ max_lines: 300, model: claude-sonnet-5-5 }]`. Der erste Eintrag, in den die geänderten Zeilen passen, gilt (ein Eintrag kann auch `effort` setzen); eine größere Änderung behält das `model` der Rolle, und ihr `fallback` gilt weiter. Standardmäßig aus. Das Ereignis des Reviewers nennt das Modell, mit dem er lief, das Ereignis seines Urteils die geänderten Zeilen: so lässt sich der Anteil der `changes`-Urteile vergleichen, bevor es Standard wird.
- **Station scharf schalten:** `pipeline.modes`. `advisory` berichtet nur, `gate` blockiert und schickt zurück, `off` überspringt. Am Anfang sind Plan-Prüfung, Review und Richter beratend; `python3 -m factory report` zeigt, ab wann eine Station oft genug mit deinem Urteil übereinstimmt.
- **Richter-Runden:** Ein Richter als Tor schickt den Stand bis zu `pipeline.max_judge_rounds` Mal zurück, dann wartet das Ticket auf dich. Es hält auch an, sobald zwei Urteile nacheinander dieselbe Punktzahl und dieselben durchgefallenen Szenarien haben (`stop_repeating_judge`). Schreib einen Kommentar für den Implementierer, bevor du es wieder startest: Ein Neustart ohne hält sofort wieder an (`judge_restart_needs_comment`).
- **Runner tauschen:** `runtime.capabilities` sagt, wo eine Fähigkeit läuft. Ein Projekt nennt in seinem Profil nur die Fähigkeit (`runtime: { work: unity }`).
- **Für ein Projekt abweichen:** Abschnitt `overrides` im Profil des Projekts.
- **Agent-CLI wählen:** `agent.harness` für alle Stationen, `roles.<rolle>.harness` für eine einzelne (auch auf der Einstellungsseite, je Station). Es gibt `claude` (Claude Code) und `codex` (Codex CLI).

Budget, Satisfaction-Schwelle und die Regel für das Scharfschalten sind Beispielwerte.

### MCP-Server für einzelne Rollen

Agents laufen ohne MCP-Server (`agent.strict_mcp`). Manche Werkzeuge gibt es nur als solchen, etwa Design-Dateien, die sich nur über ihre App lesen lassen. So ein Server lässt sich einzelnen Rollen geben. Alles daran ist freiwillig, und kein Ticket braucht es, um fertig zu werden.

```yaml
mcp:
  pencil:
    enabled: false                 # ein Projekt schaltet ihn ein: Einstellungsseite oder overrides im Profil
    command: /Applications/Pen.app/Contents/Resources/app.asar.unpacked/out/mcp-server-darwin-arm64
    args: ["--app", "desktop", "--agent", "claudeCodeCLI"]
    tools: write                   # read: nur Werkzeuge, die nichts ändern; write: alle, für Rollen, die schreiben dürfen
    open: ["open", "-g", "-a", "Pen"]   # öffnet das Dokument des Tickets vor dem Lauf in der App
roles:
  designer:
    mcp: [pencil]
  implementer:
    mcp: [open_design]
```

- **Nur die Server der Rolle:** Ein Lauf bekommt eine Konfigurationsdatei mit den Servern, die seine Rolle nennt und die eingeschaltet sind. Andere Rollen sehen sie nicht, und Server, die auf dem Rechner eingerichtet sind, bleiben draußen.
- **Nur die Werkzeuge, die die Rolle aufrufen darf:** Eine Rolle, die nur liest (Review), bekommt die Werkzeuge, die nichts ändern, egal was der Server erlaubt. Welche das sind, sagt der Server selbst (`readOnlyHint`); bei einem Server, der das nicht tut, nennst du sie unter `read_tools`.
- **Ein Server, der ausfällt, bleibt weg:** Vor einem Lauf wird der Server kurz gestartet und nach seinen Werkzeugen gefragt. Fehlt das Programm auf dem Runner, startet es nicht oder antwortet es nicht, läuft der Lauf ohne ihn. Agent-Ereignis und Board sagen, welche Server ein Lauf hatte, welche wegblieben und warum, und welche Werkzeuge er aufgerufen hat.
- **Wofür der Server da ist,** steht im Prompt der Rollen, die ihn haben (`note`).

Zwei Server sind vorbereitet und ausgeschaltet: Pencil (`.pen`-Design-Dateien) und Open Design. Der Server von Pencil gehört zur Desktop-App: Er läuft auf einem Runner, auf dem die App installiert und angemeldet ist (dein eigener Mac), nicht auf einem GitHub-Runner. Nur der Designer hat ihn: Den Inhalt eines Entwurfs liest man mit dem Werkzeug `execute` von Pencil, das auch schreibt; Implementierer und Review bekommen deshalb die exportierten Dateien des Designers. Der Server von Open Design (`od mcp`) braucht dessen laufenden Daemon; auf macOS ist `od` oft `/usr/bin/od`, trag dann den vollen Pfad ein, den die App zeigt. Design-Dateien, die der Runner lesen soll, gehören ins Repository des Projekts (zum Beispiel `design/*.pen`), und das Ticket nennt die Datei.

### Harnesses

Eine Station braucht vom Agent nur: Prompt in einem Ordner ausführen, Ergebnis und Kosten melden. Was ein CLI dafür aufruft und ausgibt, steht in einem Adapter unter `factory/harness/`. Ein Adapter baut den Aufruf (`argv`), liest die Ausgabe Zeile für Zeile in neutrale Ereignisse (`text`, `tool`, `result`) und sagt in `capabilities`, was das CLI selbst kann: Budget-Grenze, Ersatzmodell, Effort, Befehls-Freigaben, Plugins, Skill-Tool, Kostenangabe. Zeitlimit, bereinigte Umgebung, Sitzungsprotokoll und Verträge bleiben in `agent.py` und gelten für jeden Adapter gleich.

Auf GitHub installiert jeder Job die CLIs der Harnesses, in denen seine Stationen laufen; der Richter-Job nur das des Richters. Die Version setzt `agent.versions.<harness>`, für den Standard-Harness auch `agent.version`, sonst `latest`.

Ein Harness, das weder Befehls-Freigaben noch eine eigene Sandbox hat, läuft nur auf einem Sandbox-Runner (`FACTORY_SANDBOXED=1`); sonst hält die Station mit einer Meldung an. Welche Secrets ein Projekt braucht, ergibt sich aus den Harnesses, in denen seine Stationen laufen.

**Codex CLI** (`codex exec --json`) ist das zweite Harness. Eine Station läuft mit zwei Zeilen darin:

```yaml
overrides:
  roles:
    reviewer: { harness: codex, model: gpt-6.2-sol, fallback: null }
```

- **Zugang:** das Secret `CODEX_API_KEY` (ein API-Schlüssel von OpenAI). Der Workflow des Produkts reicht es weiter wie die Claude-Secrets; eine ältere `factory.yml` braucht die Zeile `CODEX_API_KEY: ${{ secrets.CODEX_API_KEY }}` in ihren drei `secrets:`-Blöcken. Lokal geht auch ein Login der CLI (`codex login`).
- **Grenzen:** Codex lässt sich nicht auf benannte Befehle beschränken. Stattdessen läuft jeder Lauf in Codex' eigener Sandbox: Er schreibt nur in seinem Worktree und im Ordner des Tickets, und seine Befehle erreichen kein Netz, außer mit `agent.codex.network: true`. Auf GitHubs Wegwerf-Runnern ist der Runner die Sandbox.
- **Kosten:** Codex meldet Tokens, kein Geld. Die Factory rechnet sie mit der Tabelle `agent.prices` um (USD je Million Tokens je Modell). Eine Rolle in Codex, deren Modell keinen Preis hat, wird beim Lesen der Konfiguration abgelehnt, weil das Budget des Tickets sonst nicht zu halten wäre. Codex hat keine eigene Budgetgrenze: Ein einzelner Lauf endet am Zeitlimit der Station, das Ticket an seinem Budget.
- **Skills:** Codex hat kein Skill-Werkzeug. Der Prompt sagt, wo die Skill-Dateien liegen, und ein Lauf, der die Datei eines Skills liest, gilt als Lauf, der ihn benutzt hat.
- Das Modell einer Rolle muss zu ihrem Harness gehören: `roles.reviewer.model: claude-opus-5-5` mit `harness: codex` wird abgelehnt.

**Zwei Harnesse an einem Ticket vergleichen.** Ein lokaler Lauf kann dasselbe Ticket ein zweites Mal bauen, jede Station in einer anderen CLI:

```bash
python3 -m factory local --repo . --issue 7 --issue-file issue.md                   # der normale Lauf
python3 -m factory local --repo . --issue 7 --issue-file issue.md --harness codex   # dasselbe Ticket, jede Station in Codex
python3 -m factory board --local ~/.cache/software-factory/<repo>/state ~/.cache/software-factory/<repo>/compare/codex/state
```

- Der Vergleichslauf bleibt getrennt: eigener Stand, eigener Worktree und eigener Plugin-Cache unter `compare/<harness>/` im Arbeitsordner des Projekts, und ein eigener Branch (`factory/codex/7-...`). Beide Ergebnisse bleiben stehen.
- `agent.compare.<harness>` sagt, welches Modell jede Rolle dort bekommt; `default` gilt für eine Rolle ohne eigene Zeile. Eine Rolle, deren Modell schon zu dem Harness gehört, behält es.
- Die Übersicht des Boards zeigt eine Karte „Vergleich“ für jedes Ticket, das sie in mehr als einem dieser Ordner findet: Kosten, Zeit, Tokens, Werkzeug-Aufrufe, Nacharbeits-Runden und die Urteile von Review und Richter je Lauf, dazu Kosten und Zeit je Station.

Ein neuer Harness ist ein Modul neben `claude.py` und eine Zeile in `factory/harness/__init__.py`.

### Skill-Pakete und Arbeit an Oberflächen

Ein Skill-Paket ist ein Git-Repository, festgelegt auf einen Commit (`plugins.<name>.repo`, `ref`). Eine Station lädt nur die Pakete, deren Skills sie nennt (`roles.<rolle>.skills`, als `paket:skill`), und `roles.<rolle>.skill_when` sagt, wann der Agent einen Skill liest, denn jeder gelesene Skill kostet Kontext.

- **Ein Paket in einem Ordner eines größeren Repositorys:** `path: plugins/frontend-design`. Nur dieser Ordner wird ausgecheckt und geladen.
- **Ein Paket mit eigenen Skripten:** `commands`, mit `{dir}` für den Ordner des Pakets. Ein Lauf, der das Paket lädt und schreiben darf, darf sie starten; eine Rolle, die nur liest, arbeitet mit den Texten des Skills.
- **Ein Paket, das ausgeschaltet ist oder sich nicht holen ließ,** fällt weg: Seine Skills werden nicht angeboten, das Ticket läuft ohne sie. `skills_offered` und `skills_used` im Agent-Ereignis und auf dem Board zeigen, was ein Lauf hatte.

Zwei Pakete sind für Tickets, die eine Oberfläche ändern: `ui-ux-pro-max` (Stile, Paletten, Schriftpaare, Regeln für UX und Barrierefreiheit, mit lokalem Suchskript) und `frontend-design` (Gestaltung neuer Ansichten). Der Implementierer liest sie nur, wenn eine Aufgabe ändert, was ein Nutzer sieht, und hält sich zuerst an das Aussehen des Projekts. Das Review liest die Regeln von `ui-ux-pro-max` nur, wenn der Diff die Oberfläche ändert: Ein verletztes Akzeptanzkriterium oder grundlegende Barrierefreiheit (Kontrast, Tastatur, Fokus, reduzierte Bewegung) blockiert, Geschmack ist ein kleiner Befund. Beide Pakete lassen sich auf der Einstellungsseite je Projekt ausschalten.

Eine Änderung an der Oberfläche braucht Bilder. Der Implementierer bekommt einen Screenshot-Helfer (`factory/shot.py`, braucht Playwright oder ein Chrome auf dem Runner). Ändert eine Runde Dateien der Oberfläche und kam kein Bild, startet die Station Fotograf einmal je Ticket die App und macht welche (`evidence.ask_when_missing`). Kommt auch dann keins, sagen es Board und Pull Request. Ein Projekt hilft mit zwei Zeilen im Profil: `evidence.ui_paths` (Globs der Dateien, die Nutzer sehen; ohne sie entscheiden Dateiart und Ordner wie `web/` oder `components/`) und `evidence.view` (der Befehl, der die App startet, und die Adresse zum Öffnen). Fehlen `evidence.view` und `evidence.capture`, nennt der Hinweis auf fehlende Bilder im Pull Request beide. Der Helfer kann vor dem Bild klicken (`--click`), in ein Feld tippen (`--fill`) und Tasten drücken (`--press`). Ein späterer Job desselben Tickets (ein gelöster Konflikt, eine rote CI, ein Neustart) beginnt mit einem leeren Bilder-Ordner; macht er keine eigenen Bilder, bleiben die der früheren Runde, als solche markiert, statt zu einer Warnung „keine Bilder“ zu werden. Diese Warnung ist ein Ereignis je Ticket und Satz von Dateien, nicht je Runde.

### Tester: die App in einem echten Browser

Nach dem Review kann eine Änderung an Dateien der Oberfläche zum Tester gehen (`pipeline.modes.tester`, standardmäßig aus). Die Factory startet die App nach dem Profil des Projekts, auf einem eigenen freien Port, damit Tickets nebeneinander nie dieselbe teilen, und wartet, bis sie antwortet:

```yaml
tester:
  start: "npm --prefix web run build && cd web && python3 e2e/serve.py {port}"
  url: "http://localhost:{port}"
  notes: "Das Beispielprojekt öffnet sich von selbst."   # wahlweise: Hinweise für den Tester
```

Der Tester (Sonnet 5.5) bedient sie dann über den Playwright-MCP-Server (`mcp.playwright`, mit dem Modus eingeschaltet): ein Chromium ohne Fenster mit einem Profil im Speicher, das nur die Adresse der App öffnen darf. Er liest den Barrierefreiheits-Baum der Seite, klickt und tippt, macht Bilder, liest die Konsole und prüft jedes Abnahmekriterium einzeln. Sein Bericht sagt je Kriterium, was er getan hat und was die Seite getan hat; die Bilder, die er nennt, kommen in den Ordner des Tickets auf dem State-Branch (`tester/`), und der Pull Request zeigt das Ergebnis mit ihnen. `advisory` berichtet nur; `gate` schickt nicht erfüllte Kriterien (und die Konsolenfehler dabei) innerhalb der Grenze der Nacharbeit zurück an den Implementierer. Den Browser installiert die Factory einmal je Runner (`tester.install`, nach `tester.browsers`); der Server braucht Node 20+. Werkzeuge, die Code außerhalb der Sandbox ausführen oder lokale Dateien lesen (`mcp.<name>.deny_tools`), bekommt keine Rolle. Startet die App nicht, fehlt der Browser oder scheitert der Lauf, steht das mit dem Grund als ausgelassen da; der Tester hält nie ein Ticket an.

### Designer und Design-Abgleich

Ein Ticket, dessen Plan eine Task hat, die Nutzer sehen, kann vor dem Bau einen Entwurf bekommen (`pipeline.modes.design`, ab Werk aus; Issues #81 bis #83). Der Planer markiert solche Tasks mit `ui: true`; ein Plan ohne das Feld wird an den Dateien der Tasks gelesen.

- **Designer** (Opus 5.5): zwischen Plan-Prüfung und Umsetzung. Er arbeitet in Pencil (pen.dev) und schreibt die Dateien seines Tickets nach `tickets/<Ticket>/design/` auf dem Zustands-Branch der Factory, neben `plan.md`, nie ins Produkt-Repository: `spec.md` (Bildschirme, Zustände, Tokens, sichtbare Abnahmekriterien je Task), ein PNG je Bildschirm, `screens.html` (der HTML-Export von Pencil) und die `.pen`-Datei. Sein Aussehen kommt aus dem `DESIGN.md` des Projekts; ein Projekt ohne bekommt eines, angepasst aus dem Referenz-Paket [awesome-design-md](https://github.com/VoltAgent/awesome-design-md) (DESIGN.md-Dateien bekannter Produkte, ein Ordner zum Lesen, nichts zum Laden), und es landet als `design/DESIGN.md` für spätere Tickets. Diese Datei und die eigene `.pen`-Datei des Projekts (`design.file`) sind das Einzige, was der Designer im Repository ändern darf; alles andere dort wird zurückgenommen. Umsetzer, Reviewer und Design-Abgleich bekommen die absoluten Pfade von spec.md und den Bildern im Zustandsordner des Tickets, den jede Station lesen darf. Der Designer hat auch `ui-ux-pro-max`. (Vor Dezember 2026 landeten die Dateien in `design/<Ticket>/` auf dem Ticket-Branch und damit im Produkt; ein damals entworfenes Ticket liest sie weiter dort.)
- **Freigabe:** `gate` zeigt den Entwurf im Issue und wartet auf `/approve`; jede andere Antwort geht zurück an den Designer, bis `pipeline.max_design_rounds`. `advisory` zeigt ihn und baut sofort. Mit `questions: assume` wartet nichts.
- **Implementierer:** braucht kein Pencil. Sein Prompt verweist auf `spec.md` und die Bilder seiner Task, und er benennt seine Screenshots danach (`after-<Bildschirm>.png`).
- **Design-Abgleich** (Sonnet 5.5, `pipeline.modes.design_check`): nach grünen Checks, vor dem Review vergleicht er die Bilder des Baus mit denen des Entwurfs. In `gate` gehen blockierende Abweichungen wie Review-Befunde zurück an den Implementierer; der Pull Request zeigt Entwurf und Bau nebeneinander mit den Befunden.
- **Ohne Pencil** (ein GitHub-Runner, eine nicht angemeldete App) schreibt der Designer nur `spec.md`, und der Abgleich fällt mangels Bildern aus. Ein Designer, der scheitert, hält das Ticket nie an. Design-Dateien zählen nicht zu `max_changed_lines`.

Pencil braucht seine Desktop-App, angemeldet, auf dem Runner (ein eigener Mac): `mcp.pencil.open` öffnet das Dokument des Tickets darin, bevor der Designer startet. Auf dem Mac mini startet die App beim Anmelden (ein LaunchAgent mit `open -g -a Pen`). Ein Profil kann eigene Werte nennen: `design.dir` (wohin `DESIGN.md` kommt), `design.file` (eine `.pen`-Datei, in der weitergearbeitet wird), `design.system` und `design.reference` (ein Ordnername des Pakets).

## Dark-Modus

Im Dark-Modus ist dein Teil das Ticket: ein Issue mit dem Label `factory:go`. Alles danach macht die Factory: Sie entscheidet offene Punkte selbst, plant, baut, prüft, repariert angehaltene Pull Requests und merged. Der Schalter **Dark-Modus** auf der Einstellungsseite setzt alle Werte dafür, für ein Projekt oder für alle; im Profil sieht das so aus:

```yaml
overrides:
  pipeline:
    modes: { plan_check: gate, review: gate, judge: gate }
    questions: assume              # keine Fragen an dich, kein Warten auf /approve
  delivery:
    auto_merge: true
    auto_merge_rules:
      allow_assumptions: true      # auch Tickets mit eigenen Annahmen der Factory werden gemergt
      require_judge: false         # ein Richter ohne Szenarien hält nichts an
      max_changed_lines: null      # keine Größengrenze
  pr_agent:
    mode: merge                    # prüft und merged, was die Auslieferung offen ließ
    fix: all                       # repariert angehaltene Pull Requests, bis gemergt ist
    needs_human: assume            # entscheidet die Punkte, die ein Review dir überließ, und schreibt die Annahmen auf
    merge:
      max_changed_lines: null
```

Der Schalter steht nur auf **an**, wenn jeder dieser Werte gesetzt ist. Sind es nur einige, zeigt er „teilweise“ und nennt die Werte, die noch Arbeit an dich zurückgeben. Ausschalten setzt jeden Wert auf den Standard aus `factory.yaml` zurück.

Was auch im Dark-Modus mit Absicht anhält:

- **Sensible Tickets und Projekte ohne CI** (`auto_merge_rules.allow_sensitive`, `allow_without_ci`): Der Schalter lässt sie, wie sie sind, also anfangs aus. Ohne sie würde eine Änderung allein auf die Checks der Factory hin gemergt.
- **Änderungen unter `.github/` und `.factory/`** (`pr_agent.merge.never_paths`, `limits.protected_paths`): Die merged ein Mensch, damit kein Agent die Regeln lockert, unter denen er arbeitet.
- **Budgets und Rundenlimits** (`limits.daily_budget_usd`, `pipeline.max_ci_rounds`, `pipeline.max_rework_rounds`, `delivery.max_conflict_rounds`, `pr_agent.max_fix_rounds`): Ist eines verbraucht, hält das Ticket oder der Pull Request für dich an, statt ohne Ende Geld auszugeben.
- **Was nur du liefern kannst:** ein Secret, ein Zugang, ein Programm oder Gerät außerhalb des Repos.
- **Das Label `do-not-merge`** an einem Pull Request.

**Punkte, die ein Review dir überlässt** (`pr_agent.needs_human`): Das Review des PR-Agenten führt eine gesenkte Hürde, eine unverträglich geänderte Schnittstelle oder eine neue Abhängigkeit unter `needs_human`. Mit `hold` (Standard) wartet der Pull Request auf dich. Mit `assume` entscheidet sie eine Reparatur-Runde: Sie nimmt die Lesart, die sich später am leichtesten ändern lässt, ändert den Code nur, wo ein Punkt es verlangt, und schreibt jeden Punkt und ihre Annahme in einen Kommentar am Pull Request unter „Annahmen, bitte prüfen“. Das nächste Review erfährt, was entschieden wurde, und meldet dieselben Punkte nicht noch einmal. Das wirkt nur, wo Reparatur-Runden laufen (`pr_agent.fix`).

**Ein Richter als Tor ohne Szenarien:** Sonst hält ein Tor, das kein Urteil abgibt, das Ticket an. Mit `require_judge: false` hält ein Richter, der gelaufen ist und kein Szenario zu prüfen fand, nichts an; ein Richter, der durchfallen lässt oder gar nicht lief, hält weiter an.

Der Merge eines Tickets bei der Auslieferung folgt den Regeln in `delivery.auto_merge_rules`:

- die Checks sind grün, das Review hat freigegeben, und der Richter hat bestanden oder (mit `require_judge: false`) nichts zu prüfen gehabt
- der Richter hatte mindestens 3 Szenarien, wenn er welche hatte
- die Änderung umfasst höchstens `max_changed_lines` Zeilen (anfangs 200, im Dark-Modus keine Grenze)
- das Ticket ist nicht als sensibel markiert
- die Änderung hat keine geschützten Pfade angefasst
- der Branch enthält den aktuellen Basis-Branch; hat sich dieser inzwischen bewegt, wird er eingearbeitet und die Checks laufen erneut. Sie laufen nicht noch einmal, wenn git ohne Konflikt gemergt hat, die Basis keine Datei des Tickets geändert hat und der letzte Lauf der Checks genau auf dem Stand vor dem Merge grün war (`delivery.skip_unrelated_base_checks`, standardmäßig an). Das gilt nur für ein Projekt mit eigener CI auf Pull Requests: sie läuft weiterhin und findet, was eine Änderung in den Dateien einer anderen kaputt macht. Für den Lauf, der doch stattfindet, kann ein Check einen schnelleren Befehl nennen (`checks[].after_base` im Profil, siehe unten)

Lehnt GitHub den Merge vorerst ab (Checks laufen noch, der Branch liegt hinter der Basis), versucht der Orchestrator es mit wachsendem Abstand wieder (`delivery.merge_retry`, Standard 15, 30, 60, 120 Minuten); nach `hold_after` Ablehnungen aus demselben Grund auf demselben Stand der Basis (Standard 5) bleibt der Pull Request für den PR-Agenten oder dich. Ist eine Regel nicht erfüllt, bleibt der Pull Request offen, und der Kommentar am Issue nennt den Grund; im Dark-Modus übernimmt ihn dann der PR-Agent, prüft ihn und merged ihn nach seinen eigenen Regeln. Neue Projekte starten ohne Auto-Merge.

## Mehr Autonomie

Drei Schalter lassen die Factory mehr allein machen. Zusammen sieht das im Profil so aus:

```yaml
overrides:
  pipeline:
    questions: assume
  limits:
    max_parallel_tickets: 8
    daily_budget_usd: 40
  delivery:
    auto_merge: true
    auto_merge_rules: { require_judge: false, allow_assumptions: true }
```

- **Annahmen statt Rückfragen** (`pipeline.questions: assume`): Intake und Planer entscheiden offene Punkte selbst, nehmen die Lesart, die sich später am leichtesten ändern lässt, und schreiben jede Annahme in einen Kommentar am Issue und in den Pull Request („Annahmen, bitte prüfen“). Angehalten wird nur noch für das, was nur du liefern kannst: ein Programm oder Gerät außerhalb des Repos (etwa ein installiertes Spiel), einen Zugang, ein Geheimnis, oder eine Entscheidung, deren falsche Annahme teuer wäre. Große Pläne warten nicht mehr auf `/approve`.
- **Mergen ohne Richter-Szenarien** (`auto_merge_rules.require_judge: false`): Hat der Richter nichts zu prüfen, merged die Factory, sobald alle Checks auf dem Pull Request grün sind, das Review freigegeben hat und die übrigen Regeln erfüllt sind. Ein Richter, der ausdrücklich durchfällt, hält den Merge weiter auf. Tickets mit Annahmen bleiben beim Menschen, solange `allow_assumptions` nicht gesetzt ist.
- **Projekte ohne CI** (`auto_merge_rules.allow_without_ci`, Standard aus): Die Factory stellt fest, ob auf den Pull Requests eines Projekts überhaupt etwas läuft (ein Workflow mit `on: pull_request`, ein Check, den der Branch-Schutz verlangt, oder ein Workflow aus `delivery.trigger_workflows`). Wenn nicht, steht das im Pull Request, im Abschlussbericht und auf dem Board („keine CI auf Pull Requests“): Geprüft haben dann nur die Checks der Factory. Mit Auto-Merge bleibt ein solcher Pull Request bei dir und nennt den Grund; mit `allow_without_ci: true` wird er allein auf die Checks der Factory hin gemergt. Auf Checks, die nie kommen, wartet die Factory nicht.
- **Dein Review am Pull Request** (`pull_request_review` in der `factory.yml` des Projekts): Schickst du auf einem Pull Request der Factory ein Review mit „Request changes“ ab, geht das Ticket mit dem Text des Reviews und seinen Kommentaren an Zeilen als Befunde zurück an den Implementierer (Phase `rework_human`). Checks und Review laufen neu, der Pull Request wird aktualisiert, und die Factory antwortet unter jedem deiner Kommentare mit dem Commit, der ihn aufgenommen hat. Einzelne Kommentare ohne abgeschicktes Review starten nichts: Du kannst frei kommentieren und alles zusammen mit „Request changes“ abschicken. Reviews anderer starten ebenfalls nichts. Höchstens `pipeline.max_rework_rounds` solcher Runden laufen, dann hält das Ticket für dich an. Jedes deiner Reviews, auch eine Freigabe, wird festgehalten, zusammen damit, ob das Review der Factory zum selben Urteil gekommen war; `python3 -m factory report` zeigt, wie oft beide übereinstimmten.
- **Orchestrator** (`python3 -m factory orchestrate`, im Aufruf-Workflow nach Zeitplan): schaut nach allen Tickets des Projekts und
  - startet Tickets neu, deren Lauf abgebrochen ist (kein Lauf und seit `orchestrator.stale_minutes` kein Ereignis; ein neuerer Lauf lässt es nur warten, solange er noch der eigene des Tickets sein kann: nicht der Lauf eines anderen Tickets, kein Review und kein Orchestrator-Lauf, und nicht älter als `stale_minutes`) oder die an einem Fehler der Maschinerie hängen geblieben sind, höchstens `orchestrator.max_auto_restarts` Mal; Stopps, die an der Arbeit liegen (Budget, Nacharbeitsrunden, Richter), bleiben für dich;
  - holt CI-Ergebnisse nach, die nie angekommen sind (rot: Nacharbeit, grün: Merge);
  - bringt ausgelieferte Pull Requests, die GitHub als Merge-Konflikt mit der Basis meldet, selbst wieder auf den Stand: der nächste Lauf arbeitet die Basis ein, der Implementierer löst den Konflikt (Phase `rework_base`), danach prüfen Checks, Review und Richter neu. Höchstens einmal pro Commit der Basis, nur bei freiem Platz und Tagesbudget; ein Konflikt, der auf einem schon eingearbeiteten Stand der Basis bleibt (oder bei dem GitHubs Update-Branch ablehnt), bleibt für die Reparatur-Runde des PR-Agenten oder für dich, und der Merge wird nicht mehr versucht;
  - gibt freie Plätze an wartende Tickets.

  Plätze und Geld begrenzen `limits.max_parallel_tickets` und `limits.daily_budget_usd` (Ausgaben aller Tickets eines UTC-Tages). Ein Ticket ohne Platz wartet mit dem Label `factory:queued`; jeder Lauf, der endet, startet das älteste wartende selbst, der Zeitplan ist nur das Netz darunter.

### Ein Merge nach dem anderen, und ein Merge, der die Basis bricht

Mit Auto-Merge gelten zwei weitere Sicherungen. Beide sind an und brauchen keine Einrichtung.

- **Ein Merge nach dem anderen je Basis-Branch** (`delivery.merge_lock`): Basis einarbeiten, Checks auf dem Ergebnis und Merge laufen, während das Ticket die Sperre seiner Basis hält. Ein zweites Ticket, das gleichzeitig fertig wird, wartet (bis `merge_lock.wait_minutes`), arbeitet dann eine Basis ein, die die Änderung des ersten schon enthält, und wird darauf geprüft. Hat es zu lange gewartet, merged es später der Orchestrator: Er bringt den Branch zuerst auf den Stand der Basis, die Checks des Projekts laufen neu, und erst dann wird gemergt. Die Sperre ist ein Ref auf dem Remote (`refs/factory/merge-lock/<basis>`), den nur ein Lauf anlegen kann; er startet keinen Workflow und erscheint auf keiner Seite. Eine Sperre, die ein abgebrochener Lauf hinterlassen hat, wird nach `merge_lock.stale_minutes` gelöst.
- **Merge-Queue von GitHub** (`delivery.merge_queue: auto`): Hat der Basis-Branch eine Merge-Queue, geht der Pull Request dort hinein statt direkt gemergt zu werden, und GitHub übernimmt das "einer nach dem anderen, jeder auf dem Stand der anderen geprüft". Die Workflows des Projekts brauchen dafür den Auslöser `merge_group`, wie es GitHubs Dokumentation beschreibt. Gibt die Queue einen Pull Request zurück, bleibt er für dich. Merge-Queues gibt es nur in Repositories einer Organisation.
- **Der Richter noch einmal** (`delivery.rejudge_after_base`): Hat die eingearbeitete Basis Dateien geändert, die auch das Ticket geändert hat, urteilt der Richter vor dem Merge neu über den zusammengeführten Stand (höchstens zweimal je Ticket).
- **Die Basis nach dem Merge beobachten** (`delivery.after_merge`): Der Orchestrator schaut auf die CI des Merge-Commits auf dem Basis-Branch. Ist sie rot und war der Commit davor es nicht, öffnet die Factory einen Pull Request, der den Merge zurücknimmt (und merged ihn mit Auto-Merge: sofort, wenn seither nichts anderes gelandet ist, sonst sobald seine Checks grün sind), öffnet das Issue wieder mit dem Label `factory:reverted` und schreibt das Ende des CI-Logs hinein. **Danach pausiert Auto-Merge in diesem Projekt**, bis der Revert gemergt und die Basis wieder grün ist; dann geht es von selbst weiter (mit einem Kommentar am zurückgenommenen Ticket), und das Label markiert nur noch dieses Ticket. `after_merge.pause: label` hält die Pause, bis du das Label entfernst, `off` schaltet sie ab; Label entfernen hebt die Pause immer sofort auf. `factory:go` am zurückgenommenen Ticket schickt es mit dem CI-Log zurück zum Implementierer (nach einem Squash- oder Rebase-Merge wird sein Branch aus dem Pull Request wiederhergestellt). Eine Basis, die schon vor dem Merge rot war, wird dem Ticket nicht angelastet. Für einen Merge mit dem Job-Token startet GitHub keinen Workflow: Hat der Merge-Commit gar keinen Check, startet der Orchestrator die Workflows aus `delivery.trigger_workflows` selbst auf dem Basis-Branch; ohne sie läuft dort nichts, und die Beobachtung endet nach `after_merge.wait_hours`. Der Orchestrator läuft nach Zeitplan und direkt nach jedem automatischen Merge, eine rote Basis fällt also beim nächsten Durchlauf auf, innerhalb der Stunde. Das Board zeigt ein zurückgenommenes Ticket unter "Angehalten" mit dem Schritt "Merge zurückgenommen".

## PR-Agent

Ein unabhängiger Reviewer für jeden offenen Pull Request eines Projekts, auch für die, die nicht von der Factory kommen: deine, die von Mitarbeitenden, von Dependabot und Pull Requests der Factory, die deliver für dich liegen ließ. Er prüft jeden neuen Stand und merged im Modus `merge` den Pull Request, sobald das Review freigibt und die CI grün ist. Eingeschaltet je Projekt (Einstellungsseite, Abschnitt „PR-Agent“, oder im Profil):

```yaml
overrides:
  pr_agent:
    mode: merge          # off | review | merge
    dry_run: false       # true: sagt nur „würde mergen“
    authors: [owner, collaborators, bots, factory]
```

- **Regeln** liest er vom Basis-Branch, nie aus dem Pull Request; ein Pull Request kann die Regeln, nach denen er geprüft wird, also nicht lockern: `.factory/review.md`, je Bereich `.factory/review/*.md` mit `paths:` im Kopf, dazu `CLAUDE.md` und `AGENTS.md` der Wurzel und jedes geänderten Ordners.
- **Review** (`stations/pr-reviewer.md`): ein frischer Agent, der nur liest, auf dem neuesten Commit. Ein blockierender Befund braucht die genaue Zeile, den zitierten Code, eine konkrete Eingabe, die ihn erreicht, und einen Blick auf Aufrufer und Schutzprüfungen; Stil und „was wäre wenn“ blockieren nie. Gesenkte Hürden (Tests gelöscht oder übersprungen, Grenzwerte gelockert, CI-Schritte entfernt) kommen unter `needs_human`: Das Review darf freigeben, gemergt wird aber nicht ohne dich. Er erscheint als GitHub-Review mit Kommentaren an den Zeilen, als Freigabe, wo GitHub es erlaubt. Mit `FACTORY_REVIEW_TOKEN` (Token einer zweiten Identität als Repository-Secret) zählen seine Freigaben und Änderungswünsche für den Branch-Schutz.
- **Merge-Regeln** (feste Regeln, kein Modell): neuester Stand geprüft und freigegeben, kein `needs_human`, jeder Check grün (oder jeder aus `pr_agent.merge.required_checks`), wobei ein Commit ganz ohne Check nie grün ist, keine offene Diskussion (seine eigenen blockierenden Kommentare erledigt er, sobald ein späteres Review freigibt), kein Label `do-not-merge`, höchstens `max_changed_lines`, nichts unter `never_paths` (`.github/`, `.factory/`), kein Konflikt und `min_age_minutes` seit dem Review. Der Branch einer Person bleibt nach dem Merge stehen; ein so gemergtes Factory-Ticket endet, als hätte deliver es gemergt.
- **Reparatur-Runden** (`pr_agent.fix`, anfangs aus): Ein Pull Request, den nur noch etwas hält, das ein Agent beheben kann, muss nicht auf dich warten. Mit `fix: factory` oder `fix: all` gehen die Hindernisse an einen Agenten zurück, er pusht einen Commit, der neue Stand wird geprüft, und das wiederholt sich, bis die Regeln erfüllt sind und gemergt ist.
  - *Was zurückgeht:* die blockierenden Befunde des Reviews, rote Checks (mit dem Ende des fehlgeschlagenen Logs), ein Konflikt mit der Basis (die Basis wird eingearbeitet, der Konflikt gelöst) und offene Review-Diskussionen (unter dem Kommentar mit dem Commit beantwortet, dann erledigt).
  - *Was nie eine Runde startet:* ein Punkt unter `needs_human` (außer mit `pr_agent.needs_human: assume`, siehe „Dark-Modus“), eine Änderung unter `never_paths`, das Label `do-not-merge`, ein Entwurf, die Größengrenze. Solange so etwas den Pull Request hält, würde eine Runde Geld kosten und ihn trotzdem nicht mergen. Laufende Checks und die Wartezeit nach dem Review sind keine Hindernisse; der Agent wartet.
  - *Wessen Pull Requests:* `factory` nur die auf einem Branch der Factory: Das Ticket geht zurück zum Implementierer (Phase `rework_pr`), Checks, Review und Richter laufen wie bei jeder Nacharbeit. `all` auch deine und die von Mitarbeitenden in diesem Repo: Die Station `pr_fixer` (`stations/pr-fixer.md`) arbeitet auf dem Branch des Pull Requests und pusht einen Commit dorthin. Nie der Branch eines Forks, nie der eines Bots.
  - *Grenzen:* einmal je Stand, eine Runde ohne Änderung wird also nicht wiederholt; höchstens `max_fix_rounds` je Pull Request (Standard 3, `0`: keine Grenze), danach sagt der Agent das einmal in einem Kommentar, und der Pull Request bleibt für dich. Jede Runde kostet einen Fixer-Lauf (`fix_budget_usd`) und ein Review, beides aus `limits.daily_budget_usd`; ein Lauf des Orchestrators startet höchstens `max_reviews_per_sweep` Reviews und, für sich gezählt, `max_fixes_per_sweep` Reparatur-Runden (Standard: so viele wie Reviews). Mit `dry_run: true` schreibt der Agent nur „würde reparieren“ ins Log.
  - *Gut zu wissen:* Der Fixer kann `.github/` und `.factory/` nicht ändern. Ein Push mit dem Job-Token startet von selbst keinen Workflow des Projekts; die Factory gibt angehaltene Läufe frei oder startet die Workflows aus `delivery.trigger_workflows` auf dem Branch, wie beim Pull Request eines Tickets. Log und Schublade des Pull Requests zeigen jede Runde (Reparatur angestoßen, repariert, Reparatur ohne Ergebnis, Reparatur aufgegeben).
- **Budget und Board:** Ein Review kostet Geld wie die Stationen eines Tickets, und beides zählt auf `limits.daily_budget_usd`. Ist das Tagesbudget verbraucht, startet kein Review mehr (das Orchestrator-Panel sagt das einmal je Lauf), und der nächste Tag holt es nach; gemergt wird weiter, was schon geprüft ist. Das Board des Projekts führt jeden offenen Pull Request, um den sich der Agent kümmert, als eigene Art Karte unter „Pull Requests beim PR-Agenten“: das Urteil des Reviews, warum noch nicht gemergt ist, und ein Link. Diese Karten haben keine Stationen: Ein Pull Request bekommt ein Review, sonst nichts.
- **Auslöser:** `factory.yml` des Projekts startet `review-pr.yml` bei jedem Push auf einen Pull Request aus demselben Repo und beim Kommentar `/factory review` des Besitzers. Der Orchestrator fordert für jeden noch nicht geprüften Stand ein Review an (höchstens `max_reviews_per_sweep` je Lauf; Läufe von Dependabot bekommen keine Secrets und kommen deshalb immer so) und merged, was die Regeln erfüllt, sobald die CI grün ist. Auf diesen Lauf muss ein Pull Request nicht warten: Der Review-Lauf versucht den Merge, sobald sein Urteil gespeichert ist (`min_age_minutes` wartet er selbst ab), und wird die CI des Projekts auf dem Branch grün, versucht er es wieder (ci-result); der Check seines eigenen Review-Laufs (`merge.own_checks`, Standard `pr / review`) zählt nicht mehr als laufend, sobald das Review dieses Stands gespeichert ist. Hat das `factory.yml` eines Projekts noch keine Eingabe `pr`, prüft der Orchestrator im eigenen Lauf. Zustand: `prs/N/` auf dem State-Branch; die Entscheidungen stehen im Orchestrator-Bereich des Boards.

### Reviews, die zählen: eine zweite Identität

GitHub lässt niemanden einen Pull Request freigeben oder blockieren, den er selbst geöffnet hat. Die Factory öffnet ihre Pull Requests mit dem Job-Token (`github.token`), ihr eigenes Review darauf kann deshalb nur ein Kommentar sein: Es blockiert nie, und einen Branch-Schutz, der eine Freigabe verlangt, kann die Factory nie erfüllen. Das Review sagt das dann in seiner letzten Zeile („Nur Kommentar: …“).

Eine zweite Identität löst das. Ist das Secret `FACTORY_REVIEW_TOKEN` gesetzt, schreibt die Factory ihre Reviews mit diesem Token: Blockierende Punkte erscheinen als „Changes requested“, eine Freigabe als „Approved“. Das gilt für das Review des Tickets und für den PR-Agenten.

Zwei Wege zu einem solchen Token:

- **Eine GitHub App** (am besten): Lege in deinem Konto eine App mit den Repository-Rechten „Pull requests: Read and write“ und „Contents: Read“ an, installiere sie im Projekt und erzeuge in einem Workflow-Schritt ein Installations-Token (etwa mit `actions/create-github-app-token`). Ein Installations-Token gilt eine Stunde, es liegt also nichts Langlebiges herum.
- **Ein Bot-Konto**: ein eigener GitHub-Nutzer, der im Projekt Mitarbeiter mit Schreibrecht ist, und ein fein abgestuftes persönliches Token dieses Nutzers, beschränkt auf das Projekt, mit „Pull requests: Read and write“ und „Contents: Read“.

Dann eintragen und weiterreichen:

```bash
gh secret set FACTORY_REVIEW_TOKEN --repo OWNER/REPO
```

Die `factory.yml` aus `templates/product/` gibt das Secret schon an die Jobs, die Reviews schreiben (`ticket`, `orchestrate`, `pr`); eine ältere `factory.yml` braucht dort unter `secrets:` die Zeile `FACTORY_REVIEW_TOKEN: ${{ secrets.FACTORY_REVIEW_TOKEN }}`.

Nimm dafür nie dein eigenes Token: Das Review wäre dann deins, und meist bist du es, dessen Freigabe der Branch-Schutz verlangt. Nur der Auslieferungs-Job und der PR-Agent bekommen das Token. Agenten und die Checks des Projekts starten mit einer bereinigten Umgebung und sehen es nie, und aus allem, was die Factory aufschreibt, wird es entfernt.

Ohne das Secret ändert sich nichts: Das Review wird als Kommentar mit dem Hinweis geschrieben, und die Einstellungsseite führt das Secret als „nicht gesetzt, freiwillig“.

### CI, die sofort startet: ein Token für Pushes

Was der Job-Token (`github.token`) pusht oder öffnet, behandelt GitHub als Arbeit eines Workflows: Die CI des Projekts wird an diesem Pull Request zur Freigabe zurückgehalten oder gar nicht gestartet. Die Factory gibt zurückgehaltene Läufe selbst frei, aber nur, wenn einer ihrer Jobs nachsieht: direkt nach dem eigenen Push, falls GitHub den Lauf bis dahin auflistet, sonst beim nächsten Lauf des Orchestrators. Bis dahin wartet der Pull Request, ohne dass etwas läuft.

Ist das Secret `FACTORY_PUSH_TOKEN` gesetzt, pusht die Factory Ticket-Branches und öffnet Pull Requests mit diesem Token. GitHub startet die Workflows des Projekts dann sofort, wie beim Push eines Menschen, und die Factory wartet weder auf zurückgehaltene Läufe noch startet sie die Workflows aus `delivery.trigger_workflows` ein zweites Mal. Alles andere (Kommentare, Labels, der Zustand der Factory, das Mergen) bleibt beim Job-Token.

Drei Arten von Token gehen:

- **Eine GitHub App** (am besten): Repository-Rechte „Contents: Read and write“ und „Pull requests: Read and write“, im Projekt installiert. Ihre Pull Requests gehören der App, du kannst sie also weiter reviewen.
- **Ein Bot-Konto**: ein Collaborator mit Schreibrecht und ein feingranulares Token, auf das Projekt beschränkt, mit denselben zwei Rechten.
- **Dein eigenes feingranulares Token**, auf das Projekt beschränkt, mit denselben zwei Rechten. Die Pull Requests sind dann deine: GitHub lässt dich dort kommentieren, aber weder freigeben noch Änderungen verlangen; „Dein Review am Pull Request“ schickt ein Ticket also nicht mehr zurück. In Ordnung, wenn die Factory allein mergt; nicht, wenn du Merges mit deinem Review steuern willst.

```bash
gh secret set FACTORY_PUSH_TOKEN --repo OWNER/REPO
```

Die `factory.yml` aus `templates/product/` gibt das Secret an die Jobs `ticket`, `orchestrate` und `pr`; eine ältere `factory.yml` braucht dort unter `secrets:` die Zeile `FACTORY_PUSH_TOKEN: ${{ secrets.FACTORY_PUSH_TOKEN }}`. Das Token bekommen die Jobs, die pushen (Arbeit, Zusammenführen, Auslieferung, Orchestrator und PR-Agent); der Richter, der den Code des Produkts ausführt, bekommt es nicht. Agenten und die Checks des Projekts starten mit einer bereinigten Umgebung und sehen es nie, und aus allem, was die Factory aufschreibt, wird es entfernt. Ein Token, das GitHub ablehnt (abgelaufen oder ohne Zugriff), hält kein Ticket auf: Dann pusht der Job-Token, wie ohne das Secret. Dateien unter `.github/workflows/` kann das Token nur ändern, wenn du ihm zusätzlich „Workflows: Read and write“ gibst; die Factory ändert sie nie.

## Wartungs-Stationen

Stationen, die zu keinem Ticket gehören und trotzdem Code ändern und eigene Pull Requests öffnen (`factory/maintenance.py`). Jeder Lauf arbeitet auf einem Branch `factory/maint-<Station>-<JJJJMMTT>[-n]` vom aktuellen Basis-Branch: die Station mit Schreibrechten, der Schutz, der `.github/` und `.factory/` zurücksetzt, die Checks des Projekts (nach `check_rounds` Versuchen noch rot: es wird nichts gepusht), der Reviewer auf dem Diff (blockierende Punkte gehen einmal an die Station zurück), dann Push und Pull Request. Der Branch hat keine Ticketnummer, also übernimmt der PR-Agent den Pull Request wie jeden anderen: Review, Reparatur-Runden, Merge-Prüfung. Mit `merge: review` trägt der Pull Request das Label `do-not-merge` (`pr_agent.hold_label`) und wartet auf dich; entfernst du das Label, merged ihn der PR-Agent, sobald seine Prüfung besteht. Mit `merge: auto` merged ihn der PR-Agent selbst (beides braucht `pr_agent.mode: merge`). Läufe, Funde und Kosten stehen im Orchestrator-Panel des Boards und zählen zu `limits.daily_budget_usd`; jeder Lauf liegt unter `maint/<Station>/runs/` auf dem State-Branch.

**Sicherheits-Station** (`maintenance.security`, standardmäßig aus, `factory/security.py`): Nach jedem gemergten Pull Request prüft sie dessen Diff, und alle `every` (Standard `7d`) das ganze Repository samt Abhängigkeiten.

```yaml
overrides:
  maintenance:
    security:
      enabled: true
      merge: review              # Sicherheits-Fixes warten auf dich; auto: der PR-Agent merged sie
      merge_dependencies: auto   # Updates von Abhängigkeiten, in einem eigenen Pull Request
      scanners: [semgrep, pip-audit, npm-audit, gitleaks]   # auch bandit; nur installierte laufen
```

- *Vorgehen:* Zuerst laufen die Scanner, ohne Modell; einer, der auf dem Runner fehlt, wird mit einem Hinweis übersprungen. Eine Triage ohne Schreibrechte (`stations/security-triage.md`) sortiert Fehlalarme mit Begründung aus, ergänzt, was die Scanner im geänderten Code übersehen, und gruppiert die echten Funde. Jede Gruppe, höchstens `max_prs` je Lauf und die schwersten zuerst, wird ein Pull Request (`stations/security.md`): ein Test, der den Fund beweist, wo das geht, die Behebung der Ursache, grüne Checks und eine Beschreibung von Risiko, Beweis und Änderung. Updates von Abhängigkeiten bekommen einen eigenen Pull Request.
- *Nicht behebbare Funde:* ein Issue mit dem Label `security` in einem privaten Repository; ein Entwurf einer Sicherheitsmeldung (Security Advisory) in einem öffentlichen, damit keine Details eines Angriffs veröffentlicht werden. Das Token des Jobs darf keine Advisories schreiben: Gib `FACTORY_PUSH_TOKEN` das Recht "Repository security advisories: write", sonst öffnet die Station ein Issue, das nur sagt, dass ein Fund dich braucht, ohne Details. In einem öffentlichen Repository bleiben die Sitzungen der Station auf dem Runner, und der State-Branch enthält keine Titel von Funden.
- *Keine Doppelten, keine Konflikte:* Jeder Fund hat einen Fingerabdruck; einer mit offenem Pull Request oder Issue, oder einer, der in den letzten 30 Tagen als Fehlalarm verworfen wurde, wird nicht noch einmal aufgenommen. Dateien, die offene Pull Requests oder laufende Tickets ändern, bleiben in diesem Lauf unberührt.
- *Übersprungen:* die eigenen Pull Requests der Wartungs-Stationen, Pull Requests, die nur `skip_paths` ändern (Dokumentation), und Pull Requests ohne Code.
- *Auslöser:* Der Job `maintenance` der `factory.yml` startet `maintenance.yml`, wenn ein Pull Request gemergt wird (`after-merge:<N>`); dessen Arbeits-Job läuft nur, wenn eine Wartungs-Station eingeschaltet ist. Ein Merge mit dem Token des Jobs startet keinen Workflow, und ein Lauf kann scheitern: Der Orchestrator führt eine Marke ("geprüft bis Commit X") und startet für jeden Merge danach, der noch keinen Lauf hatte, einen (höchstens `max_runs_per_sweep` je Lauf), und den Vollscan, wenn er fällig ist, über die Eingabe `maintenance` der `factory.yml` (`security:pr:<N>`, `security:full`; auch von Hand). Eine `factory.yml` ohne diese Eingabe bekommt den Lauf im eigenen Job des Orchestrators.
- *Eine ältere factory.yml eines Projekts:* Ergänze die Eingabe `maintenance` unter `workflow_dispatch`, `&& !inputs.maintenance` im `if:` des Jobs `ticket`, `|| inputs.maintenance` in der `concurrency`-Gruppe und den Job `maintenance` aus `templates/product/.github/workflows/factory.yml`.

**Doku-Station** (`maintenance.docs`, standardmäßig aus, `factory/docs.py`): bringt die Dokumentation nach Merges auf den Stand des Codes, gesammelt. Ist der Basis-Branch hinter ihrer Marke ("dokumentiert bis Commit X") weiter, ist kein Doku-Pull-Request offen und kein Doku-Lauf unterwegs, startet der Orchestrator einen Lauf über alle seither gemergten Pull Requests; Merges, die kommen, während ein Doku-Pull-Request offen ist, warten auf den nächsten, so streitet die Station nie mit sich selbst um dieselben Seiten.

```yaml
overrides:
  maintenance:
    docs:
      enabled: true
      mode: review               # review: der Pull Request wartet auf dich; merge: der PR-Agent merged ihn
docs:                            # der Aufbau der Doku des Projekts (Profil, oberste Ebene)
  paths: [docs/, README.md, CHANGELOG.md]   # nur diese Dateien darf die Station ändern
  reference: docs/reference/                # erzeugte Referenzseiten
  notes: "Anleitungen nach docs/guide/, eine Seite je Befehl."
  facts:
    commands:
      - { name: "mytool --help", run: "python -m mytool --help", page: cli.md }
    files: [config.example.yaml]
```

- *Vorgehen:* Eine Triage ohne Schreibrechte (`stations/docs-triage.md`, Rolle `docs_triage`) liest die gemergten Pull Requests und die Dokumentation und listet, welche Seite was braucht; braucht keine etwas, endet der Lauf und die Marke rückt weiter. Der Schreiber (`stations/docs-writer.md`, Rolle `docs_writer`) ändert diese Seiten auf Englisch (`language`) im Aufbau des Profils. Was er außerhalb von `docs.paths` ändert, wird verworfen, ebenso Änderungen an `.github/` und `.factory/`. Die Checks des Projekts und die Link-Prüfung der Factory (jeder relative Link und jedes Bild einer geänderten Seite muss auf eine Datei zeigen, die es gibt; Web-Links werden nicht abgerufen) müssen grün sein, der Reviewer liest mit, und der Pull Request nennt die Pull Requests, die er abdeckt.
- *Erzeugte Referenzseiten:* Python führt die `docs.facts.commands` des Profils im Repository aus (mit derselben bereinigten Umgebung wie die Checks) und schreibt ihre Ausgabe, und die `docs.facts.files`, als Seiten unter `docs.reference`. Die Agenten schreiben sie nie: Sie werden nach dem Schreiber neu geschrieben, also sagt eine Seite immer, was der Code sagt. Haben sich nur diese Seiten geändert, entsteht der Pull Request ohne Agent.
- *Aufräumen:* Einmal, von Hand, geht die Station die ganze Dokumentation durch (`docs:cleanup`, Budget `budget_cleanup_usd`): der Knopf "Doku aufräumen" in der Schublade des Orchestrators auf dem Board, oder die Eingabe `maintenance` der `factory.yml`.
- *Der Implementierer:* Solange die Station an ist, sagt der Prompt des Implementierers, dass Doku-Seiten Sache der Station sind und er die Hilfe im Code (Hilfe von Befehlen, Docstrings, Fehlermeldungen) richtig hält.

## Ein Projekt anbinden

Am einfachsten über die Web-Oberfläche: im Board oben rechts „+ Projekt verbinden" (oder `http://127.0.0.1:8787/settings#verbinden`).

1. Repo eintragen (Name als `owner/name` oder die Adresse von GitHub; deine eigenen Repos werden vorgeschlagen) und „Prüfen" klicken. Die Seite zeigt, was schon da ist und was fehlt, und schlägt aus den Dateien des Repos Setup und Checks vor.
2. Ziel-Branch, Runner und die Kommandos der Checks ansehen oder ändern, dann „Verbinden".
3. Die Seite legt die Labels an, erlaubt Actions, Pull Requests zu öffnen, öffnet einen Pull Request mit Profil, Workflow und Ticket-Vorlage und nimmt das Projekt ins Board auf. Arbeitet das Projekt nicht auf dem Standard-Branch, kommt ein zweiter Pull Request dazu, der nur den Workflow auf den Standard-Branch bringt.
4. Für dich bleibt: die Pull Requests mergen und den Zugang der Agents als Secret eintragen (für Claude Code `CLAUDE_CODE_OAUTH_TOKEN`, für Stationen in der Codex CLI `CODEX_API_KEY`). Die Seite zeigt das Kommando; den Token fasst sie nicht an.

Auf einen Branch, an dem gearbeitet wird, schreibt die Seite nie direkt. Ein verbundenes Projekt zeigt unter seinem Namen jederzeit denselben Stand („Stand neu prüfen"), und „aus dem Board nehmen" entfernt es wieder aus der Anzeige.

Dasselbe von Hand:

1. `setup/attach-project.sh OWNER/REPO` legt die Labels an und erlaubt Actions, Pull Requests zu öffnen.
2. Den Inhalt von `templates/product/` ins Repo kopieren und `.factory/profile.yaml` anpassen (Checks, Szenarien-Repo).
3. Einen Modell-Zugang als Secret setzen, eines von beiden:
   ```bash
   gh secret set ANTHROPIC_API_KEY --repo OWNER/REPO
   ```
   ```bash
   gh secret set CLAUDE_CODE_OAUTH_TOKEN --repo OWNER/REPO
   ```
   Der zweite Weg nutzt dein Claude-Abo; den Token erzeugt `claude setup-token`.
4. Für den Richter ein privates Szenarien-Repo anlegen und dessen Deploy-Key (nur lesend) als Secret `SCENARIOS_DEPLOY_KEY` im Produkt-Repo hinterlegen.

Für Projekte, die nicht auf dem Standard-Branch entwickeln oder einen eigenen Runner brauchen:

- **Ziel-Branch:** `base: develop` im Aufruf-Workflow (beide Stellen). Tickets starten dann von diesem Branch, Pull Requests zielen auf ihn, und das Profil wird von dort gelesen. Der Aufruf-Workflow selbst muss auf dem Standard-Branch liegen, weil GitHub Issue-Ereignisse nur dort auswertet.
- **Pflicht-Checks:** Öffnet die Factory einen Pull Request mit dem Job-Token, hält GitHub dessen Workflows oft zur Freigabe zurück (`action_required`). Nur diese Läufe melden sich am Pull Request; solange sie warten, bleibt er blockiert, auch wenn dieselben Checks anders gestartet grün sind. Die Factory gibt solche Läufe deshalb nach dem Öffnen und nach jedem eigenen Push selbst frei. Ein Workflow, der auf dem neuesten Commit noch auf Freigabe wartet, zählt als ausstehender Check: Der Pull Request wird also nicht allein auf andere Checks hin gemergt. Der Lauf des Orchestrators und der PR-Agent geben ihn frei, sobald sie ihn finden. Hält GitHub nichts zurück, gilt: Ein Pull Request der Factory startet keine Workflows des Projekts. Verlangt der Branch-Schutz Checks, nennt das Profil sie unter `overrides.delivery.trigger_workflows`; die Factory startet sie dann selbst auf dem Ticket-Branch. Die Workflows brauchen dafür den Auslöser `workflow_dispatch`.
- **CI als Tor, ohne dass Agents warten:** Braucht die CI eine Maschine, die es nur einmal gibt (ein Mac mit Unity-Lizenz), bleibt der Arbeits-Job auf GitHubs Runnern (`runtime: { work: linux }`), und im Ticket laufen nur die Checks, die diese Maschine nicht brauchen. Die schwere Suite läuft als CI auf dem Pull Request und wartet dort auf ihren Runner. Ihr Ergebnis kommt über einen letzten Job im CI-Workflow zurück, der `report-ci.yml` aufruft (Beispiel im Kopf der Datei): Die Factory startet die CI mit dem Job-Token, und für solche Läufe startet GitHub kein `workflow_run`; `workflow_dispatch` ist der eine Weg zurück. Für Läufe, die ein Mensch auslöst, hört der Aufruf-Workflow zusätzlich mit `workflow_run` auf diese Workflows (ihre `name:`, nur auf `factory/**`-Branches). Ist die CI rot, geht das Ticket mit dem Log der fehlgeschlagenen Schritte zur Nacharbeit zurück (`rework_ci`) und läuft danach wieder bis zum Pull Request; nach `pipeline.max_ci_rounds` roten Runden hält es an. Die Einstellungsseite trägt den Auslöser beim Verbinden ein, wenn Pflicht-Checks angegeben sind.
- **Schnellere Checks vor dem Merge:** Vor einem Merge arbeitet die Factory den neuesten Basis-Branch ein und lässt die Checks noch einmal laufen. Ein Check kann nur für diesen Lauf einen schnelleren Befehl nennen; überall sonst bleibt `run` die ganze Suite:
  ```yaml
  checks:
    - name: tests
      run: python3 -m pytest tests -q
      after_base: python3 -m pytest tests -q -n auto   # pytest-xdist: die Suite auf allen Kernen des Runners
      timeout_minutes: 30
  ```
  Parallel laufende Suites (`-n auto` von pytest-xdist, `jest --maxWorkers`) lohnen sich nur auf einem Runner mit freien Kernen: dem Arbeits-Job einen eigenen Runner geben oder `limits.max_parallel_tickets` senken. Ebenso geht ein Befehl, der nur die von der Änderung der Basis betroffenen Tests startet; die CI des Projekts auf dem Pull Request lässt weiter die ganze Suite laufen.
- **Langsam gebaute Ordner:** `warm_dirs: [Library]` im Profil nennt Ordner, die git ignoriert und die die Werkzeuge des Projekts nur langsam neu bauen (Unitys `Library/`). Jeder Ticket-Ordner und jeder parallele Arbeiter startet mit einer Kopie aus dem Checkout des Runners, auf APFS als Klon ohne zusätzlichen Platz. Nach grünen Checks übernimmt der Runner den neueren Stand, damit das nächste Ticket warm startet.
- **Eigener Runner:** `runtime: { work: unity }` im Profil schickt den Arbeits-Job auf den Runner der Fähigkeit. Die kleinen Steuer-Jobs (route, deliver, CI-Rückmeldung, Orchestrator, Ergebnis) laufen auf GitHubs Runnern, außer der Aufruf-Workflow gibt jedem `uses:`-Job `runner: '["factory-mac"]'` mit; dann läuft die ganze Factory auf eigenen Maschinen. Auf eigenen Runnern räumt der Checkout ignorierte Ordner nicht weg. Dort läuft der Agent ohne Sandbox und darf nur die Programme aus `agent_commands` starten. Der Checkout lässt ignorierte Ordner wie Unitys `Library/` stehen.
- **Spotlight auf einem Mac mit Runnern:** Spotlight indexiert jede neue Datei, und der Ordner `_work` eines Runners bekommt mit jedem Job neue Checkouts und Build-Ergebnisse; bei vielen Runnern braucht sein Indexer (`mds_stores`) spürbar CPU. Das Board legt beim Start und wenn die Einstellungsseite einen Runner hinzufügt eine Datei `.metadata_never_index` in den Ordner `_work` jedes Runners in deinem Home-Ordner (`~/actions-runner*`); `setup/install-board-service.sh` tut das auch. Das braucht keine Administratorrechte und geschieht nur unter macOS. Zeigt Spotlight dort trotzdem Aktivität, trag die Runner-Ordner unter Systemeinstellungen → Spotlight → Datenschutz ein.

Danach: Issue nach der Vorlage schreiben, Label `factory:go` setzen. Das Label zählt nur, wenn der Besitzer des Repos es setzt.

## Bedienen

| Du willst | So geht es |
|---|---|
| ein Ticket starten | Label `factory:go` am Issue |
| eine Rückfrage beantworten | im Issue antworten; das Ticket läuft weiter |
| einen großen Plan freigeben | mit `/approve` antworten, oder mit einem Änderungswunsch |
| ein angehaltenes Ticket neu starten | „Neu starten“ auf dem Board, oder `factory:go` erneut setzen; es macht an der Stelle weiter, mit frischem Budget. Ein Kommentar von dir davor geht als Hinweis an den Implementierer |
| ein Ticket, dessen Lauf abgebrochen ist, weiterlaufen lassen | „Erneut anstoßen“ im Ticket auf dem Board: startet den Workflow für das Issue neu, das Ticket macht in seiner Phase weiter. Ein Lauf, der noch arbeitet, wird nicht verdoppelt; der neue wartet dahinter |
| alles in einem Projekt anhalten | „Projekt anhalten“ auf dem Board: schaltet den Factory-Workflow ab und bricht seine Läufe ab; „Fortsetzen“ schaltet ihn wieder an |
| die Leitungen testen, ohne Tokens | Actions → factory → Run workflow, Haken bei „Trockenlauf“ |

Der Zustand eines Tickets liegt im Branch `factory-state` des Produkt-Repos unter `tickets/<nummer>/`: alle Vertragsdateien, `status.json` und `events.jsonl`.

## Board

Ein kleines Kanban-Board zeigt alle Tickets nach ihrem Stand: Eingang, Planung, Umsetzung, Prüfung, Wartet auf dich, Angehalten, Pull Request, Fertig.

```bash
python3 -m factory board
```

Als Dienst, der beim Anmelden startet und nach einem Absturz wiederkommt (macOS): `setup/install-board-service.sh`. Sein Log ist `~/Library/Logs/software-factory-board.log`; jede Zeile beginnt mit der Zeit, zu der sie geschrieben wurde (ISO 8601, UTC), damit sie sich Läufen und Ereignissen zuordnen lässt.

**Das Board aktuell halten.** Tickets laufen immer mit dem neuesten Code der Factory (`run-ticket.yml@main`), das Board läuft mit dem Code, mit dem es gestartet wurde. Es kennt deshalb seinen eigenen Commit und schaut alle fünf Minuten nach `origin/main`. Ist es zurück, steht das in der Leiste jeder Seite: „Board läuft auf `e702b46`, `main` ist 3 Commits weiter“. „Aktualisieren und neu starten“ holt den neuen Stand (`git merge --ff-only origin/main`) und startet das Board neu; die Seite lädt neu, sobald es wieder antwortet. Angefasst wird nur ein sauberer Checkout von `main`. Steht der Checkout auf einem anderen Branch, hat er Änderungen ohne Commit oder eigene Commits, nennt das Board den Grund und ändert nichts.

Lass das Board deshalb aus einem eigenen, sauberen Klon von `main` laufen, nicht aus dem Checkout, in dem du an der Factory arbeitest:

```bash
git clone https://github.com/HanSur94/software-factory.git ~/software-factory-board
~/software-factory-board/setup/install-board-service.sh
```

<p align="center"><img src="docs/assets/board-kanban-dark.webp" alt="Das Board mit Kennzahlen, den Tickets, die dich brauchen, und dem Fließband als Kanban" width="100%"></p>

<table>
  <tr>
    <td width="50%"><img src="docs/assets/flow-signal-dark.webp" alt="Stellwerk: die Stationen als Netz, Linien zeigen den Durchsatz"><br><sub><b>Stellwerk:</b> wo Tickets liegen und wie sie fließen</sub></td>
    <td width="50%"><img src="docs/assets/ticket-dark.webp" alt="Ein geöffnetes Ticket mit dem Ablauf seiner Stationen"><br><sub><b>Ticket:</b> jeder Schritt mit Modell und Dauer</sub></td>
  </tr>
  <tr>
    <td width="50%"><img src="docs/assets/flow-timetable-dark.webp" alt="Fahrplan: jedes Ticket auf einer Zeitachse"><br><sub><b>Fahrplan:</b> wohin die Zeit ging</sub></td>
    <td width="50%"><img src="docs/assets/flow-line-dark.webp" alt="Linie: die Stationen als Abschnitte der Halle"><br><sub><b>Linie:</b> das Band von der Seite</sub></td>
  </tr>
</table>


Danach `http://127.0.0.1:8787` öffnen. Jedes Projekt hat sein eigenes Board unter `/p/OWNER/REPO` (lokale Läufe unter `/p/local/N`): oben was dich braucht, darunter das Fließband mit einer Bahn je Station, am Ende die fertigen Tickets. Die Startseite zeigt alle Projekte als Kacheln mit offenen Punkten, laufender Arbeit und Kosten; ist nur ein Projekt verbunden, öffnet sie direkt dessen Board. Über die Leiste oben wechselst du zwischen den Projekten. Das Board liest nur: den Branch `factory-state` der Repos unter `board.repos` in `settings.local.yaml` (über `gh`) und die lokalen Läufe unter `board.local`. Es aktualisiert sich alle 8 Sekunden; ein Ticket, an dem gerade gearbeitet wird, hat einen blauen Rand.

Angehaltene Tickets haben auf ihrer Karte den Knopf **Neu starten**, Tickets in Arbeit im geöffneten Ablauf den Knopf **Erneut anstoßen**. Beide starten den Workflow `factory.yml` des Projekts für dieses Issue, mit deinem `gh`-Zugang; wie die Einstellungsseite nimmt das Board solche Anfragen nur von sich selbst auf diesem Rechner an.

Ein Klick auf eine Karte öffnet den Ablauf des Tickets:

- **Stationen** der Reihe nach: welche fertig ist, welche gerade läuft, mit Dauer und Kosten je Station und je Lauf
- **Skills:** welche einer Station angeboten wurden und welche der Agent wirklich aufgerufen hat
- **Tools:** wie oft welches Tool lief (Bash, Read, Edit, …)
- **Ort:** wo die Station lief, etwa „GitHub-Runner, frische VM, kein Docker“
- **Aktivität:** jeder Tool-Aufruf der Agents mit Uhrzeit, während des Laufs alle paar Sekunden aktualisiert. Der Richter fehlt dort mit Absicht, denn was er tut, verrät die Szenarien.
- **Tokens und Kontextfenster:** je Lauf die genauen Tokens (Eingabe, Ausgabe, aus dem Cache gelesen, in den Cache geschrieben) und wie voll das Kontextfenster höchstens war
- darunter Auftrag, Plan, Funde des Reviews, Fehlerbilder des Richters und der Verlauf der Ereignisse

Ein Klick auf eine **Station** im Ablauf öffnet daneben ihre Sitzungen: den Auftrag an die Station, was der Agent gesagt hat, jeden Tool-Aufruf mit Eingabe und Ergebnis, die Antwort am Ende und die Dateien, die die Station geschrieben hat. Zugangsdaten werden vor dem Schreiben entfernt. Die Sitzung des Richters bleibt in seinem Job.

Oben im Board steht der Stand deines **Claude-Abos**: wie viel Prozent des Kontingents verbraucht sind und wann es sich zurücksetzt. Die Claude-CLI meldet diesen Wert bei jedem Lauf; er gilt für das ganze Abo, nicht nur für die Factory. Je Ticket zeigt das Board, um wie viele Prozentpunkte der Wert während des Tickets gestiegen ist.

Unter dem Board steht eine Tabelle über alle Tickets: Dauer und Kosten je Station, Arbeitszeit, Durchlaufzeit, Gesamtkosten, Tokens, Abo-Verbrauch und benutzte Skills.

**Qualität** wird aus den Ereignissen der Tickets gezählt, in der Übersicht und in `python3 -m factory report`:

- **Ohne Nacharbeit:** von den Tickets, die einen Pull Request erreicht haben, die, die nie zum Implementierer zurückgingen.
- **Gemergt:** gemergt, ohne Merge geschlossen und noch offen, von denselben Tickets.
- **Was Tickets zurückgeschickt hat:** Jede Nacharbeits-Runde zählt für die Station, deren Urteil davor kam (Checks, Review, Richter, CI des Projekts, dein eigenes Review). Das Review nennt die Art jedes blockierenden Befunds (`correctness`, `tests`, `scope`, `style`, `security`), und der Bericht zählt sie.
- **Je Woche und je Projekt:** nach der Woche, in der ein Ticket gestartet ist.

Ein Check, der an seinem Zeitlimit endet, ist an keinem Test gescheitert. Er läuft einmal neu, bevor er als fehlgeschlagen zählt (`verify.retry_timed_out_checks`), und der Bericht sagt, wie viele fehlgeschlagene Checks so endeten. Sind das die meisten, heb `timeout_minutes` des Checks im Profil des Projekts an oder mach die Suite schneller.

**Maßnahmen gegen Nacharbeits-Runden** (`pipeline.measures`) lassen sich einzeln einschalten. Jeder Lauf eines Agenten merkt sich, unter welchen Maßnahmen er lief, und der Bericht und die Karte „Qualität“ stellen die Tickets mit einer Maßnahme neben die ohne. Die Tickets ohne sind meist die älteren; lies es als Vorher und Nachher. Schalte eine ein, zähl zwei Wochen, dann die nächste:

- `self_review` (an): Als letzten Schritt geht der Implementierer sein eigenes Diff gegen die Liste durch, nach der auch der Reviewer prüft (`stations/_review-checklist.md`, eine Datei für beide).
- `observable_criteria` (aus): Der Planer schreibt jedes Kriterium als Verhalten, das man von außen sieht, und die Plan-Prüfung achtet darauf. Das ist für Tickets, die der Richter zurückschickt.

Die Factory liest dafür jeden Agent-Lauf Zeile für Zeile mit und veröffentlicht ihren Stand vor jeder Station und währenddessen etwa alle 15 Sekunden.

## Lokal laufen lassen

Derselbe Ablauf ohne GitHub, mit dem Claude-Login dieses Rechners:

```bash
python3 -m factory local --repo ../mein-projekt --issue 1 --issue-file ticket.md --scenarios ../mein-projekt-scenarios --budget 5
```

Das Issue ist eine Markdown-Datei (erste Zeile ist der Titel). Gearbeitet wird in einem eigenen Worktree unter `~/.cache/software-factory/<projekt>/`; der Arbeitsstand im Projektordner bleibt unberührt. Lokal gibt es keine Sandbox: Der Implementierer darf nur die Programme starten, die das Profil unter `agent_commands` nennt.

Tests der Factory selbst, ohne Modellaufrufe:

```bash
python3 -m pytest -q
```

## Sicherheit

- Agents und Checks bekommen eine bereinigte Umgebung ohne GitHub-Token. Git-Operationen übers Netz macht nur das Steuerskript.
- Änderungen an `.github/` und `.factory/` werden vor jedem Commit verworfen. Das Profil wird immer vom Basis-Branch gelesen.
- Stationen, die nur lesen sollen, können den Arbeitsstand nicht verändern: Was sie ändern, wird zurückgesetzt.
- Der Richter gibt nur Wert und Fehlerbild heraus. Ein Fehlerbild, das Text aus einem Szenario enthält, wird zurückgehalten.
- Jedes Ticket hat ein Budget; ist es aufgebraucht, hält das Ticket an.
- Docker wird nicht benutzt. Auf GitHub läuft jeder Job in einer frischen virtuellen Maschine, die danach verworfen wird; lokal läuft die Factory ohne Sandbox in einem eigenen Worktree.

### Eine Sandbox für die Befehle des Agenten

Die Liste `agent_commands` sagt, welche Programme ein Agent starten darf. Sie sagt nicht, was diese Programme tun: Ein Testläufer führt beliebigen Code aus. Auf einem Runner, der nicht verworfen wird (ein Mac mini, eine Unity-Maschine), könnte dieser Code überall schreiben und mit jedem Host sprechen. `agent.sandbox: native` schließt das:

```yaml
agent:
  sandbox: native                     # none (Vorgabe) | native | container (unten)
  sandbox_required: true              # der Lauf scheitert, wenn dieser Runner die Sandbox nicht bauen kann
  sandbox_write: ["~/.npm", "Library"]  # Caches und Ordner neben dem Worktree; relativ: im Worktree
  network:
    allow: ["api.example.com", "*.example.org"]   # zusätzlich zur Standardliste
    # defaults: false                 # nur die hier genannten Hosts
```

- **Schreiben** geht nur im Worktree des Laufs, im Ordner des Tickets, im temporären Ordner und in den Ordnern aus `sandbox_write`. Lesen ist nicht begrenzt.
- **Das Netz** läuft über einen Proxy, der nur Hosts von der Liste durchlässt. Die Standardliste enthält die Modell-API, GitHub und die Paketquellen von npm, PyPI, crates.io, Go, RubyGems, Maven, Gradle, NuGet und Unity. Alles andere wird abgelehnt.
- **Was abgelehnt wurde**, steht im Ereignis des Laufs und auf dem Board bei den Fakten des Schritts: „Von der Sandbox blockiert: example.org:443“. Braucht ein Projekt den Host, trägt es ihn in `network.allow` ein.

Die Agenten-CLI baut die Sandbox mit den Mitteln des Betriebssystems: Seatbelt auf macOS (eingebaut), bubblewrap und socat auf Linux (`apt-get install bubblewrap socat`; auf GitHubs eigenen Linux-Runnern installieren die Workflows der Factory sie, wenn der Modus `native` ist). Ein Runner ohne sie führt den Befehl ohne Sandbox aus, und das Board sagt „Sandbox: verlangt, aber nicht aktiv“; mit `sandbox_required` scheitert der Lauf stattdessen. Diese Sandbox hat heute nur Claude Code; eine Station mit einem anderen Harness sagt das auf dem Board.

Grenzen: Die Sandbox umfasst die Shell-Befehle und alles, was sie starten. Die eigenen Datei-Werkzeuge der CLI und MCP-Server sind nicht darin; für sie gelten weiter die Berechtigungsregeln der CLI. Hosts werden nach Namen geprüft, der Inhalt einer Verbindung nicht. Einen Runner prüft man einmal mit einem echten Lauf: `FACTORY_SANDBOX_LIVE=1 python3 -m pytest tests/test_sandbox.py -k live`.

**Eine ganze Station im Container** (`agent.sandbox: container`, nur Linux-Runner) ist der andere Weg. Die Agenten-CLI selbst, ihre Datei-Werkzeuge und alles, was sie startet, laufen in einem Wegwerf-Container:

```yaml
agent:
  sandbox: container
  sandbox_required: true
  container:
    image: ghcr.io/me/my-project-agent:1   # bringt die Agenten-CLI und die Werkzeuge mit, die die Befehle des Projekts brauchen
    # engine: podman                       # Vorgabe: docker
    # network: none                        # Vorgabe: bridge; oder ein Netz, das auf dem Runner eingerichtet ist
    # args: ["--cpus", "4"]                # weitere Argumente für "docker run"
```

- **Der Container sieht nur die Ordner des Laufs**, unter den Pfaden, die sie auf dem Runner haben: den Worktree, den Ticket-Ordner, die Git-Daten des Repos, die vorhandenen Caches aus `sandbox_write` und die Skill-Packs (nur lesbar). Der Home-Ordner des Runners, andere Tickets und seine Schlüssel sind nicht da. Der Home-Ordner im Container ist leer und wird nach dem Lauf gelöscht.
- **Der Zugang zum Modell** kommt als Umgebungsvariable in den Container, nur mit ihrem Namen. Ein Login, der im Home-Ordner des Runners liegt, ist nicht da; ein Lauf im Container braucht also das Token oder den API-Schlüssel.
- **Das Netz** ist das Container-Netz, das du nennst. Dieser Modus hat keine eigene Liste erlaubter Hosts: `bridge` ist offen, `none` erreicht nichts (auch das Modell nicht), und ein Netz mit einem Proxy nach außen richtest du auf dem Runner selbst ein.
- **Das Image gehört dem Projekt.** Die Factory baut oder lädt keins, über das hinaus, was `docker run` tut. Welche Befehle laufen dürfen, bleibt die Liste `agent_commands`; RTK entfällt, weil sein Hook ein Programm des Runners ist. Eine Station in der Codex CLI läuft dort ohne Codex' eigene Sandbox, weil der Container die Sandbox ist.
- Nicht für macOS oder einen Unity-Rechner: Dort sagt der Modus „Sandbox: verlangt, aber nicht aktiv“, und der Lauf geht ohne weiter oder scheitert mit `sandbox_required`.

## Stand

Umgesetzt sind unbeaufsichtigte Läufe mit Holdout-Richter und der Dark-Modus mit Auto-Merge. Er ist je Projekt einzuschalten und läuft in einem Testprojekt.

Noch offen gegenüber der Spezifikation:

- Parallele Arbeiter eines Tickets laufen auf demselben Runner im selben Job, nicht auf mehreren Maschinen. Mehrere Tickets laufen nebeneinander, jedes in einem eigenen Lauf.
- Der Runner wird je Job gewählt (Arbeit, Richter), nicht je Station.
- Die Plan-Prüfung nutzt einen eigenen Prompt nach dem Muster frischer Prüfer. Der Skill `egm-review-loop` ist vorbereitet (`roles.plan_check.entry`), aber unbeaufsichtigt noch nicht erprobt.
- Kein Merge-Queue und kein Rollback. Statt der Queue arbeitet die Auslieferung den Basis-Branch vor dem Merge ein und prüft erneut; der Richter läuft danach nicht noch einmal.
- Ein automatischer Merge durch den Job-Token löst keine weiteren Workflows aus und wird nicht als menschliches Urteil gezählt.
- Der Richter spielt Szenarien über die Kommandozeile durch. Für Spiele (Messwerte, zerlegte Screenshots) fehlt die Umsetzung.
- Pull Requests, die der Job-Token öffnet, lösen keine anderen Workflows aus oder nur zurückgehaltene. Die Factory gibt zurückgehaltene Läufe frei und kann benannte Workflows selbst starten; das Secret `FACTORY_PUSH_TOKEN` („CI, die sofort startet“) nimmt die Wartezeit weg.
- Board und Einstellungen gibt es nur auf Deutsch. Englisch sprechen die Rechner-Seite (Schalter oben rechts, neben Hell und Dunkel) und alles, was die Factory in Issues und Pull Requests schreibt (`ui.language: de | en`, je Projekt in dessen Overrides). Befehle (`/approve`) und Labels sind in beiden Sprachen gleich. Die Texte stehen in `factory/i18n/`, eine Datei je Sprache. Was ein Agent schreibt (Rückfragen, Befunde, die Zusammenfassung des Plans), steht in der Sprache des Issues.

## Lizenz

MIT, siehe [LICENSE](LICENSE). Freie Software: benutzen, ändern und weitergeben ist ausdrücklich erlaubt.
