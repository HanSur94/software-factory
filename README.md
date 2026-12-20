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

A GitHub issue with the label `factory:go` becomes a reviewed pull request here: agents plan, write and review the code, and a separate judge tests the result against scenarios the implementer never saw. In dark mode the pull request is then merged without a human; otherwise you merge by hand.

<p align="center">
  <a href="https://hansur94.github.io/software-factory/?lang=en"><img src="docs/assets/belt-en.svg" alt="The production line: a ticket drops in, robot arms stamp, plan, weld and seal it, and it leaves as a pull request" width="100%"></a>
</p>

<p align="center"><b><a href="https://hansur94.github.io/software-factory/?lang=en">Project page</a></b> · <a href="#quick-start">Quick start</a> · <a href="#board">Board</a> · <a href="CONTRIBUTING.md">Contributing</a> · <a href="README.de.md">Deutsch</a></p>

> **Language:** What the factory writes on issues and pull requests is in German or English: set `ui.language: en` (the default is `de`). The machine page has a language switch for German and English. The board and the settings page are still in German only, so this README names the German labels where you need them to find a button. The station prompts are in English.

## One real ticket

Not a staged example: this is a run of the factory in a test project, a small to-do list for the command line. The issue asked for a command `todo remove N`. Times and costs come from the files of that run.

| Station | Model | Time | Cost | Result |
|---|---|--:|--:|---|
| Intake | Haiku 5.5 | 15 s | $0.004 | fixed mandate, size S, 5 acceptance criteria |
| Planner | Fable 5.2 | 63 s | $0.175 | 1 task, 9 acceptance criteria, 5 named risks |
| Plan check | Opus 5.5 | 19 s | $0.165 | passed, 0 blocking points |
| Implementer | Sonnet 5.5 | 27 s | $0.105 | `todo/cli.py` and `tests/test_cli.py` |
| Checks | – | < 1 s | – | project tests green |
| Reviewer | Opus 5.5 | 39 s | $0.232 | approved, 0 blocking, 5 remarks |
| Judge | Opus 5.5 | 53 s | $0.294 | 6 of 6 hidden scenarios passed |
| **Total** | | **3 min 37 s** | **$0.98** | from label to verdict |

That ticket is small. In eight days of real use in two private projects (16 to 23 November 2026), counted from the state files:

- **196** tickets, 53 of them split into parts; **93** became a pull request, 22 of those are merged
- **76 %** of the pull requests needed at least one rework round (71 of 93)
- **37 min** agent working time per ticket (median); a quarter took more than 81 min
- **4.9 million** tokens per ticket (median, cache reads included)
- **62 of 92** tickets passed every scenario of the judge in their last verdict

What does not work yet is listed under [Status](#status).

## Quick start

You need:

- Python 3.12 and `pip install -r requirements.txt`
- the [GitHub CLI](https://cli.github.com/) `gh`, signed in with `gh auth login`
- [Claude Code](https://claude.com/claude-code) and a Claude subscription; on GitHub as the secret `CLAUDE_CODE_OAUTH_TOKEN` from `claude setup-token`

```bash
git clone https://github.com/HanSur94/software-factory.git
cd software-factory
pip install -r requirements.txt
python3 -m factory board          # board and settings at http://127.0.0.1:8787
```

On the board choose "+ Projekt verbinden" (connect project, see [Connecting a project](#connecting-a-project)), then set the label `factory:go` on an issue. It also works without GitHub: [Running locally](#running-locally).

## How a ticket flows

| Station | Who | Reads | Writes |
|---|---|---|---|
| Intake | Haiku 5.5 | the issue | `ticket.json` with a fixed mandate, or a question in the issue |
| Planner | Fable 5.2 | ticket, repo | `plan.md`: tasks with acceptance criteria |
| Plan check | Opus 5.5 | ticket, plan | `plan-review.json` |
| Designer (optional) | Opus 5.5 | ticket, plan, repo, Pencil | `tickets/<ticket>/design/` on the state branch: spec, pictures, `.pen` file; waits for `/approve` in gate mode |
| Implementer | Sonnet 5.5 | one task | code and tests; independent tasks at the same time, each in its own folder |
| Checks | the project's commands | the branch | the result; on failure Haiku 5.5 sums up the logs |
| Design check (optional) | Sonnet 5.5 | pictures of design and build | `design-check.json` |
| Reviewer | Opus 5.5 | diff, ticket, plan | `review.md` |
| Tester (optional) | Sonnet 5.5 | the running app in a headless Chromium | `test-report.json`: each criterion tried in the browser, with screenshots |
| Judge | Opus 5.5 | the built state, the scenario repo | `verdict.json`: score and failure, never the scenario text |
| Delivery | script | the verdict | the pull request with the reviewer's findings as a review on it and, in dark mode, the merge; or the next round |

Every station starts with fresh context and sees only the files of the stations before it. A plain script (`factory/pipeline.py`) is in charge, not an agent: it runs the stations in a fixed order, counts rounds and budget, and stops at a limit.

### Parallel workers

Tasks of a plan that do not depend on each other and touch different files run at the same time. Each worker gets its own folder: a git worktree `wt-<ticket>-<task>` on its own branch, starting from the state of the ticket branch. The workers do not see each other.

The control script decides what may run together, not an agent. It reads `depends_on` and `files` of the tasks in the plan:

- A task starts only when everything it depends on is done.
- Two tasks that name the same file or folder do not run in the same wave.
- A task without `files` runs alone.
- Never more than `pipeline.parallel_tasks` workers (default 3) run at once; with 1 everything runs one after another.

When the workers of a wave are done, the script puts their commits onto the ticket branch one by one and deletes the folders. If a commit does not fit onto the others, it is discarded and its task runs again in the ticket's folder, where it sees what the others built. Checks, review and judge test the merged state as before. The remaining budget of the ticket is split among the workers of a wave. If one worker fails, the ticket stops; what the others finished is kept.

Parallel workers shorten the lead time. They do not save cost, and they use up the subscription quota faster.

**On several runners.** All workers of a wave run in one job on one machine, so its cores, its memory or a Unity licence limit how wide a wave can be. With `pipeline.distributed_workers: true` the work job hands the wave out instead: the workflow starts one job per task, each on its own runner. A worker job checks out the ticket branch as it stands, runs its task, and pushes its commit to a branch of its own (`<ticket branch>--<task>`). A last job puts the commits onto the ticket branch in plan order, as a local wave does, and starts the run that goes on with the ticket. A commit that does not fit, or a task whose job never reported, runs again in that next run, in the ticket's folder. If a worker fails, the ticket stops and keeps what the others finished. The board shows for every run which runner it was on.

A wave is handed out only when at least two runners can take the jobs. With GitHub's runners that is always so. With your own runners the factory reads the list of runners; the token of a job may not read it, so then `pipeline.worker_runners` says how many there are (0, the default, means unknown: the wave runs in the work job as before). Every wave that is handed out costs one more run of the workflow, and its jobs wait for free runners like any other job.

While a wave is out, the board reads what each worker job has written so far: the ticket's "Technik" part names every worker with its state and its runner ("Arbeiter T2: läuft, Runner mac-2"), and the live view shows the workers' tool calls side by side. When the wave is collected, the ticket's history says which runner built which task.

**Trying it without a model.** A dry run whose issue title contains "wave of 3" (2 to 6) plans that many independent tasks. With `pipeline.distributed_workers: true` in the project's overrides this starts the worker jobs and the `combine` job on real runners and spends no tokens: Actions → factory → Run workflow, tick "Trockenlauf", for an issue titled for example "Dry run: wave of 3".

On GitHub these are four jobs with different permissions (`.github/workflows/run-ticket.yml`), and two more when a wave is handed out:

- `route` reads the project profile and picks the runners
- `work` runs from intake to review and pushes the ticket branch
- `workers` runs one task of a wave per job, `combine` puts their commits together (only with `pipeline.distributed_workers`)
- `judge` is the only job that sees the scenario repo; only `verdict.json` leaves it
- `deliver` opens the pull request or starts the next round

## Layout

```
factory.yaml          everything you can choose: models, order, thresholds, limits, runners
contracts/            schemas of the contract files, each with a version number
stations/             one prompt per station
factory/              the control script
  pipeline.py           order, loops, budget, parking
  stations.py           run a station, check its contract file
  agent.py              the running agent: environment, time limit, transcript, result
  harness/              one adapter per agent CLI (today claude.py for Claude Code)
  hosts.py              ticket system and code host: GitHub or local files
  state.py              state: a branch in the product repo or a local folder
  judge.py, deliver.py  judge and delivery
  report.py             key figures from the event log
  board.py, board.html  the Kanban board in the browser
  theme.css, theme.js   shared look of board and settings page, light/dark/auto
action.yml            brings this repo's code into the jobs of the product repos
templates/product/    what a product repo needs: workflow, profile, issue template
plugin/               interactive station: the skill factory-handoff
tests/                contract tests and the whole flow as a dry run
```

Subsystems talk to each other only through contract files. You swap a part by replacing its file and running the tests.

## Configuration

Three layers decide how the factory works; each overrides the one before:

1. `factory.yaml`: the documented defaults
2. `settings.yaml`: what you changed for all projects, written by the settings page
3. the `overrides` section in a project's profile: what differs only there

The result is checked against `contracts/config.schema.json` before every run. A wrong value stops the run with a message that names the key.

### Settings page

```bash
python3 -m factory board
```

Then open `http://127.0.0.1:8787/settings` (or click "Einstellungen" at the top right of the board). At the top you choose what the values apply to:

- **All projects ("Alle Projekte"):** Saving writes `settings.yaml`, and only what differs from `factory.yaml`. Local runs use the values at once. Runs on GitHub read the factory from `main`, so "Speichern und veröffentlichen" (save and publish) commits and pushes the file as well. What concerns only your machine, that is the board's projects (`board.repos`, `board.local`) and the machine monitoring (`machine`), goes into `settings.local.yaml`. Git ignores that file so that your project list is not published with the factory.
- **One project:** Saving writes the `overrides` section in `.factory/profile.yaml` as a commit on the project's default branch. Empty fields take the value for all projects. The page also shows the project's checks there and whether the two credentials (secrets) are set; you have to enter them yourself.

You can set the flow (advisory, blocking or off per station, number of rounds), delivery including the rules for automatic merging, thresholds and budgets, per station the model, effort, budget, time limit, fallback model and skills, the runners, the skill packs and the board. The switch **Dark-Modus** sets every value of dark mode at once (see "Dark mode"). For everything without a field of its own, "Erweitert" (advanced) offers `settings.yaml` as text.

The page is the only part of the board that writes. It accepts only requests that come from itself on this machine.

### By hand

The same values can be changed in the files. The most common moves:

- **Change the model of a role:** the line `model` under `roles.<role>`.
- **The reviewer's model by the size of the change:** `roles.reviewer.by_size: [{ max_lines: 300, model: claude-sonnet-5-5 }]`. The first entry the change's lines fit into wins (an entry may also set `effort`); a larger change keeps the role's `model`, and its `fallback` still applies. Off by default. The reviewer's event records the model it ran with, its verdict event the changed lines, so the share of `changes` verdicts can be compared before it becomes a default.
- **Arm a station:** `pipeline.modes`. `advisory` only reports, `gate` blocks and sends back, `off` skips. At the start plan check, review and judge are advisory; `python3 -m factory report` shows from when a station agrees with your verdict often enough.
- **Judge rounds:** a judge as a gate sends the change back up to `pipeline.max_judge_rounds` times, then the ticket waits for you. It also stops as soon as two verdicts in a row have the same score and the same failing scenarios (`stop_repeating_judge`). Write a comment for the implementer before you start it again: a restart without one stops again at once (`judge_restart_needs_comment`).
- **Swap runners:** `runtime.capabilities` says where a capability runs. A project names only the capability in its profile (`runtime: { work: unity }`).
- **Differ for one project:** the `overrides` section in the project's profile.
- **Choose the agent CLI:** `agent.harness` for all stations, `roles.<role>.harness` for a single one (also on the settings page, per station). There are `claude` (Claude Code) and `codex` (Codex CLI).

Budget, satisfaction threshold and the rule for arming are example values.

### MCP servers for single roles

Agents run without any MCP server (`agent.strict_mcp`). Some tools exist only as one, for example design files that can be read only through their app. Such a server can be given to single roles. All of it is voluntary, and no ticket needs it to finish.

```yaml
mcp:
  pencil:
    enabled: false                 # a project switches it on: settings page or overrides in its profile
    command: /Applications/Pen.app/Contents/Resources/app.asar.unpacked/out/mcp-server-darwin-arm64
    args: ["--app", "desktop", "--agent", "claudeCodeCLI"]
    tools: write                   # read: only tools that change nothing; write: all, for roles that may write
    open: ["open", "-g", "-a", "Pen"]   # opens the ticket's document in the app before the run
roles:
  designer:
    mcp: [pencil]
  implementer:
    mcp: [open_design]
```

- **Only the role's servers:** a run gets a configuration file with the servers its role names and that are switched on. Other roles do not see them, and servers configured on the machine stay out.
- **Only the tools the role may call:** a role that only reads (reviewer) gets the tools that change nothing, whatever the server allows. Which those are, the server says itself (`readOnlyHint`); for a server that does not, name them under `read_tools`.
- **A server that fails is left out:** before a run the server is started for a moment and asked for its tools. If the program is missing on the runner, does not start or does not answer, the run goes on without it. The agent event and the board say which servers a run had, which were left out and why, and which tools it called.
- **What the server is for** goes into the prompt of the roles that have it (`note`).

Two servers are prepared and switched off: Pencil (`.pen` design files) and Open Design. Pencil's server belongs to the desktop app, so it works on a runner where that app is installed and signed in (your own Mac), not on a GitHub runner. Only the designer has it: reading a design's content takes Pencil's `execute` tool, which also writes, so the implementer and the reviewer get the designer's exported files instead. Open Design's server (`od mcp`) needs its daemon running; on macOS `od` is often `/usr/bin/od`, so enter the full path the app shows. Design files the runner should read belong in the project's repository (for example `design/*.pen`), and the ticket names the file.

### Harnesses

A station needs only this from the agent: run a prompt in a folder, report result and cost. What a CLI calls and prints for that is written in an adapter under `factory/harness/`. An adapter builds the call (`argv`), reads the output line by line into neutral events (`text`, `tool`, `result`) and says in `capabilities` what the CLI can do itself: budget limit, fallback model, effort, command allowlists, plugins, skill tool, cost reporting. Time limit, cleaned environment, session log and contracts stay in `agent.py` and apply to every adapter alike.

On GitHub every job installs the CLIs of the harnesses its stations run in; the judge job only the judge's. `agent.versions.<harness>` sets the version, for the default harness also `agent.version`, otherwise `latest`.

A harness that has neither command allowlists nor a sandbox of its own runs only on a sandbox runner (`FACTORY_SANDBOXED=1`); otherwise the station stops with a message. Which secrets a project needs follows from the harnesses its stations run in.

**Codex CLI** (`codex exec --json`) is the second harness. A station runs in it with two lines:

```yaml
overrides:
  roles:
    reviewer: { harness: codex, model: gpt-6.2-sol, fallback: null }
```

- **Access:** the secret `CODEX_API_KEY` (an OpenAI API key). The product's workflow hands it on like the Claude secrets; an older `factory.yml` needs the line `CODEX_API_KEY: ${{ secrets.CODEX_API_KEY }}` in its three `secrets:` blocks. Locally a login of the CLI works too (`codex login`).
- **Limits:** Codex cannot be limited to named commands. Every run is in Codex's own sandbox instead: it writes only in its worktree and the ticket's folder, and its commands reach no network unless `agent.codex.network: true`. On GitHub's throwaway runners the runner is the sandbox.
- **Cost:** Codex reports tokens, not money. The factory prices them with the table `agent.prices` (USD per million tokens by model). A role in Codex whose model has no price is refused when the configuration is read, because the ticket's budget could not be kept. Codex has no budget limit of its own: a single run ends at the station's time limit, the ticket at its budget.
- **Skills:** Codex has no Skill tool. The prompt says where the skill files are, and a run that reads a skill's file counts as having used it.
- The model of a role must belong to its harness: `roles.reviewer.model: claude-opus-5-5` with `harness: codex` is refused.

**Comparing two harnesses on one ticket.** A local run can build the same ticket a second time with every station in another CLI:

```bash
python3 -m factory local --repo . --issue 7 --issue-file issue.md                   # the ordinary run
python3 -m factory local --repo . --issue 7 --issue-file issue.md --harness codex   # the same ticket, every station in Codex
python3 -m factory board --local ~/.cache/software-factory/<repo>/state ~/.cache/software-factory/<repo>/compare/codex/state
```

- The comparison run is kept apart: its own state, worktree and plugin cache under `compare/<harness>/` in the project's workdir, and its own branch (`factory/codex/7-...`). Both results stay.
- `agent.compare.<harness>` says which model each role gets there; `default` is for a role without a line. A role whose model already belongs to that harness keeps it.
- The board's overview shows a card "Vergleich" for every ticket it finds in more than one of these folders: cost, time, tokens, tool calls, rework rounds and the verdicts of review and judge per run, and cost and time per station.

A new harness is one module next to `claude.py` and one line in `factory/harness/__init__.py`.

### Skill packs and interface work

A skill pack is a git repository pinned to a commit (`plugins.<name>.repo`, `ref`). A station loads only the packs whose skills it names (`roles.<role>.skills`, as `pack:skill`), and `roles.<role>.skill_when` says when the agent reads a skill, since every skill read costs context.

- **A pack in a folder of a larger repository:** `path: plugins/frontend-design`. Only that folder is checked out and loaded.
- **A pack with scripts of its own:** `commands`, with `{dir}` for the pack's folder. A run that loads the pack and may write may start them; a read-only role works from the skill's texts.
- **A pack that is switched off or could not be fetched** drops out: its skills are not offered, the ticket runs without them. `skills_offered` and `skills_used` in the agent event and on the board show what a run had.

Two packs are for tickets that change an interface: `ui-ux-pro-max` (styles, palettes, font pairings, UX and accessibility rules, with a local search script) and `frontend-design` (design of new views). The implementer reads them only when a task changes what a user sees, and follows the project's own look first. The reviewer reads the rules of `ui-ux-pro-max` only when the diff changes the interface: a broken acceptance criterion or basic accessibility (contrast, keyboard, focus, reduced motion) is blocking, taste is minor. Both packs can be switched off per project on the settings page.

An interface change needs pictures. The implementer gets a screenshot helper (`factory/shot.py`, needs Playwright or a Chrome on the runner). When a round changes interface files and no picture came, the photographer station starts the app once per ticket and takes them (`evidence.ask_when_missing`). If none comes then either, the board and the pull request say so. A project helps with two lines in its profile: `evidence.ui_paths` (globs of the files users see; without it the kind of file and folders like `web/` or `components/` decide) and `evidence.view` (the command that starts the app and the address to open). Without `evidence.view` and `evidence.capture` the pull request's note on missing pictures names them. The helper can click (`--click`), type into a field (`--fill`) and press keys (`--press`) before the shot. A later job of the same ticket (a resolved conflict, a red CI, a restart) starts with an empty folder for pictures; when it takes none of its own, the pictures of the earlier round stay, marked as such, instead of turning into a "no pictures" warning. That warning is an event once per ticket and set of files, not once per round.

### Tester: the app in a real browser

After the review, a change that touches interface files can go to the tester (`pipeline.modes.tester`, off by default). The factory starts the app from the project's profile, on a free port of its own so tickets side by side never share one, and waits until it answers:

```yaml
tester:
  start: "npm --prefix web run build && cd web && python3 e2e/serve.py {port}"
  url: "http://localhost:{port}"
  notes: "The sample project opens on its own."   # optional hints for the tester
```

The tester (Sonnet 5.5) then uses it through the Playwright MCP server (`mcp.playwright`, switched on with the mode): a headless Chromium with a profile in memory that may open only the app's own address. It reads the page's accessibility tree, clicks and types, takes screenshots, reads the console, and checks every acceptance criterion one by one. Its report says per criterion what it did and what the page did; the screenshots it names go to the ticket's folder on the state branch (`tester/`), and the pull request lists the result with them. `advisory` only reports; `gate` sends failed criteria (and the console errors seen on the way) back to the implementer, within the rework limit. The factory installs the browser once per runner (`tester.install`, into `tester.browsers`); the server needs Node 20+. Tools that run code outside the sandbox or read local files (`mcp.<name>.deny_tools`) are never offered. An app that does not start, a missing browser or a failed run is recorded as skipped with the reason; the tester never stops a ticket.

### Designer and design check

A ticket whose plan has a task users see can get a design before it is built (`pipeline.modes.design`, off by default; issues #81 to #83). The planner marks such tasks `ui: true`; a plan without the field is read by the tasks' files.

- **Designer** (Opus 5.5): between the plan check and the implementation. It works in Pencil (pen.dev) and writes its ticket's files into `tickets/<ticket>/design/` on the factory's state branch, beside `plan.md`, never into the product repository: `spec.md` (screens, states, tokens, visual acceptance criteria per task), a PNG per screen, `screens.html` (Pencil's HTML export) and the `.pen` file. Its look comes from the project's `DESIGN.md`; a project without one gets one adapted from the reference pack [awesome-design-md](https://github.com/VoltAgent/awesome-design-md) (DESIGN.md files of known products, a folder to read, nothing to load), and it is committed as `design/DESIGN.md` for later tickets. That file and the project's own `.pen` file (`design.file`) are the only things the designer may change in the repository; whatever else it changes there is undone. The implementer, the reviewer and the design check get the absolute paths of spec.md and the pictures in the ticket's state folder, which every station may read. The designer also has `ui-ux-pro-max`. (Before December 2026 the files went to `design/<ticket>/` on the ticket branch and so into the product; a ticket designed then keeps reading them there.)
- **Gate:** `gate` posts the design on the issue and waits for `/approve`; any other answer goes back to the designer, up to `pipeline.max_design_rounds`. `advisory` posts it and builds at once. With `questions: assume` nothing waits.
- **Implementer:** needs no Pencil. Its prompt points at `spec.md` and the pictures of its task, and it names its screenshots after them (`after-<screen>.png`).
- **Design check** (Sonnet 5.5, `pipeline.modes.design_check`): after green checks, before the review, it compares the pictures of the build with the design's. In `gate` blocking differences go back to the implementer like review findings; the pull request shows design and build side by side with the findings.
- **Without Pencil** (a GitHub runner, an app that is not signed in) the designer writes `spec.md` only, and the check is skipped for lack of pictures. A designer that fails never stops the ticket. Design files do not count toward `max_changed_lines`.

Pencil needs its desktop app, signed in, on the runner (a Mac of your own): `mcp.pencil.open` opens the ticket's document in it before the designer starts. On the Mac mini the app starts at login (a LaunchAgent with `open -g -a Pen`). A profile can name its own `design.dir` (where `DESIGN.md` goes), `design.file` (a `.pen` file to keep working in), `design.system` and `design.reference` (a folder name of the pack).

## Dark mode

In dark mode your part is the ticket: an issue with the label `factory:go`. Everything after that is the factory's: it settles open points itself, plans, builds, checks, repairs pull requests that are held, and merges. The switch **Dark-Modus** on the settings page sets every value this needs, for one project or for all; in the profile it looks like this:

```yaml
overrides:
  pipeline:
    modes: { plan_check: gate, review: gate, judge: gate }
    questions: assume              # no questions to you, no waiting for /approve
  delivery:
    auto_merge: true
    auto_merge_rules:
      allow_assumptions: true      # tickets the factory made assumptions for are merged too
      require_judge: false         # a judge with no scenarios to test holds nothing back
      max_changed_lines: null      # no size limit
  pr_agent:
    mode: merge                    # reviews and merges what delivery left open
    fix: all                       # repairs held pull requests until they are merged
    needs_human: assume            # decides the points a review left for you, and writes down what it assumed
    merge:
      max_changed_lines: null
```

The switch is **on** only when every one of these values is set. With some of them set it says "teilweise" (partial) and names the ones that still hand work back to you. Switching it off puts each value back to the default of `factory.yaml`.

What stays a stop in dark mode, on purpose:

- **Sensitive tickets and projects without CI** (`auto_merge_rules.allow_sensitive`, `allow_without_ci`): the switch leaves them as they are, off by default. Without them a change would be merged on the factory's own checks alone.
- **Changes under `.github/` and `.factory/`** (`pr_agent.merge.never_paths`, `limits.protected_paths`): a person merges them, so no agent loosens the rules it works under.
- **Budgets and round limits** (`limits.daily_budget_usd`, `pipeline.max_ci_rounds`, `pipeline.max_rework_rounds`, `delivery.max_conflict_rounds`, `pr_agent.max_fix_rounds`): when one runs out, the ticket or pull request stops for you instead of spending without end.
- **What only you can provide:** a secret, an access, a program or device outside the repository.
- **The label `do-not-merge`** on a pull request.

**Points a review leaves for you** (`pr_agent.needs_human`): the PR agent's review puts a lowered gate, an incompatible interface change or a new dependency under `needs_human`. With `hold` (the default) the pull request waits for you. With `assume` a fix round decides them instead: it takes the reading that is easiest to change later, changes the code only where a point needs it, and writes each point and what it assumed into a comment on the pull request under "Annahmen, bitte prüfen" (assumptions, please check). The next review is told what was decided and does not raise the same points again. This works only where fix rounds run (`pr_agent.fix`).

**A judge as a gate without scenarios:** normally a gate that gives no verdict stops the ticket. With `require_judge: false` a judge that ran and found no scenario to test holds nothing back; a judge that fails, or that did not run at all, still stops it.

A ticket's own merge at delivery follows the rules in `delivery.auto_merge_rules`:

- the checks are green, the review approved, and the judge passed or (with `require_judge: false`) had nothing to test
- the judge had at least 3 scenarios, where it had any
- the change is at most `max_changed_lines` lines (200 by default, no limit in dark mode)
- the ticket is not marked as sensitive
- the change touched no protected paths
- the branch contains the current base branch; if the base has moved in the meantime, it is brought in and the checks run again. They do not run again when git merged without a conflict, the base changed none of the ticket's files and the last check run was green on exactly the commit the merge started from (`delivery.skip_unrelated_base_checks`, on by default). This holds only for a project with its own CI on pull requests, which still runs and catches what one change breaks in another's files. For the run that does happen a check can name a faster command (`checks[].after_base` in the profile, see below)

If a rule is not met, the pull request stays open and the comment on the issue names the reason; in dark mode the PR agent then takes it over, reviews it and merges it by its own gate. New projects start without auto-merge.

If the rules are met but GitHub refuses the merge for now (required checks still running, the branch behind its base, mergeability not worked out yet), the factory waits instead of giving up: the event `merge_waiting` tells the sweep to try again, with a growing pause between the tries (`delivery.merge_retry.backoff_minutes`, default 15, 30, 60, 120 minutes). After `merge_retry.hold_after` refusals for the same reason on the same base commit (default 5) the pull request is held for the PR agent or you instead. The same refusal is written to the events once. A branch that is only behind its base is brought up to date by GitHub (update branch), and the project's checks start again on it. A conflict found when the base is brought in at delivery is resolved right away (phase `rework_base`), not at the next sweep. After each automatic merge the factory starts the orchestrator at once, so the other open pull requests on the same base are checked within minutes. The factory resolves a conflict at most `delivery.max_conflict_rounds` times (default 3); after that it stays with you.

## More autonomy

Three switches let the factory do more on its own. Together they look like this in the profile:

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

- **Assumptions instead of questions** (`pipeline.questions: assume`): Intake and planner settle open points themselves, take the reading that is easiest to change later, and write every assumption into a comment on the issue and into the pull request ("Annahmen, bitte prüfen": assumptions, please check). The ticket stops only for what only you can provide: a program or device outside the repo (such as an installed game), an access, a secret, or a decision where a wrong assumption would be expensive. Big plans no longer wait for `/approve`.
- **Review on the pull request** (`delivery.review_on_pr`, on by default): The reviewer's findings appear as a GitHub review on the pull request, blocking findings as comments on their lines; findings outside the diff and minor points go into the review's text. It is posted once per commit, so each rework round that reaches the pull request posts a new one. GitHub refuses "Request changes" from the pull request's own author, and the factory reviews with the token it opened the pull request with, so the review is then posted as a comment whose first line names the verdict.
- **Merging without judge scenarios** (`auto_merge_rules.require_judge: false`): If the judge has nothing to test, the factory merges as soon as all checks on the pull request are green, the review approved and the other rules are met. A judge that explicitly fails still holds the merge. Tickets with assumptions stay with a human as long as `allow_assumptions` is not set.
- **Projects without CI** (`auto_merge_rules.allow_without_ci`, off by default): The factory finds out whether a project runs anything on its pull requests (a workflow with `on: pull_request`, a check the branch protection requires, or a workflow named in `delivery.trigger_workflows`). If not, the pull request, the closing report and the board say so ("keine CI auf Pull Requests"): only the factory's own checks have tested the change. With auto-merge on, such a pull request stays with you and says why; with `allow_without_ci: true` it is merged on the factory's checks alone. The factory never waits for checks that will not come.
- **Your review on the pull request** (`pull_request_review` in the project's `factory.yml`): when you submit a review with "Request changes" on a pull request of the factory, the ticket goes back to the implementer with the review's text and its comments on lines as findings (phase `rework_human`). Checks and review run again, the pull request is updated, and the factory answers under each of your comments with the commit that took it up. Single comments without a submitted review start nothing, so you can comment freely and send the batch with "Request changes". Reviews of other people start nothing either. At most `pipeline.max_rework_rounds` such rounds run before the ticket stops for you. Every review of yours, approvals included, is written down with whether the factory's own review had reached the same verdict; `python3 -m factory report` shows how often the two agreed.
- **Orchestrator** (`python3 -m factory orchestrate`, on a schedule in the calling workflow): looks at all tickets of the project and
  - restarts tickets whose run broke off (no run and no event for `orchestrator.stale_minutes`; a newer run only makes it wait while that run may still be the ticket's own: not another ticket's run, not a review or a sweep, and not older than `stale_minutes`) or that got stuck on a fault of the machinery, at most `orchestrator.max_auto_restarts` times; stops caused by the work itself (budget, rework rounds, judge) stay with you;
  - fetches CI results that never arrived (red: rework, green: merge);
  - brings delivered pull requests that GitHub reports as a merge conflict with the base back up to date by itself: the next run brings in the base, the implementer resolves the conflict (phase `rework_base`), then checks, review and judge test again. At most once per commit of the base and `delivery.max_conflict_rounds` times in all, only with a free slot and daily budget left; a conflict that stays on a base it already took in (or that GitHub's update branch refuses) is held for the PR agent's fix round or for you, and its merge is not tried again;
  - with auto-merge on, brings a pull request that is behind its base up to date and tries a merge GitHub refused for now again;
  - gives free slots to waiting tickets.

  `limits.max_parallel_tickets` and `limits.daily_budget_usd` (spending of all tickets of one UTC day) limit slots and money. A ticket without a slot waits with the label `factory:queued`; every run that ends starts the oldest waiting one itself, the schedule is only the net underneath.

### One merge at a time, and a merge that breaks the base

With auto-merge on, two more safeguards apply. Both are on by default and need no setup.

- **One merge at a time per base branch** (`delivery.merge_lock`): Bringing in the base branch, running the checks on the result and merging happen while the ticket holds the lock of its base. A second ticket that finishes at the same time waits (up to `merge_lock.wait_minutes`), then takes in a base that already has the first ticket's change, and is tested on it. If it waited too long, the orchestrator merges it later: it first brings the branch up to date, the project's checks run again, and only then it is merged. The lock is a ref on the remote (`refs/factory/merge-lock/<base>`) that only one run can create; it starts no workflow and shows on no page. A lock a dead run left behind is broken after `merge_lock.stale_minutes`.
- **GitHub's merge queue** (`delivery.merge_queue: auto`): Where the base branch has a merge queue, the pull request goes into the queue instead of being merged directly, and GitHub does the "one at a time, each tested on the others". The project's workflows need the trigger `merge_group` for that, as GitHub's own documentation says. A pull request the queue gives back stays for you. Merge queues exist only on repositories of an organization.
- **The judge once more** (`delivery.rejudge_after_base`): If the base that was brought in changed files the ticket also changed, the judge gives a new verdict on the merged state before the merge (at most twice per ticket).
- **Watching the base after the merge** (`delivery.after_merge`): The orchestrator looks at the CI of the merge commit on the base branch. If it is red and the commit before it was not, the factory opens a pull request that reverts the merge (and merges it under auto-merge: at once when nothing else landed since, otherwise when its checks are green), reopens the issue with the label `factory:reverted`, and writes the end of the CI log into it. **Automatic merges of the project then pause** until the revert has landed and the base is green again; then they go on by themselves (with a comment on the reverted ticket), and the label only marks that ticket. `after_merge.pause: label` keeps the pause until you take the label away, `off` switches it off; taking the label away always ends the pause at once. Setting `factory:go` on the reverted ticket sends it back to the implementer with the CI log (after a squash or rebase merge its branch is restored from the pull request). A base that was already red before the merge is not blamed on the ticket. GitHub starts no workflow for a merge done with the job token: when the merge commit has no check at all, the orchestrator starts the workflows of `delivery.trigger_workflows` on the base branch itself; without them nothing runs there, and the watch ends after `after_merge.wait_hours`. The orchestrator runs on its schedule and right after every automatic merge, so a red base is noticed at the next sweep, within the hour. The board shows a reverted ticket under "Angehalten" with the step "Merge zurückgenommen".

## PR agent

An independent reviewer for every open pull request of a project, also the ones the factory did not open: yours, a collaborator's, Dependabot's, and factory pull requests that deliver left for you. It reviews each new head commit and, in merge mode, merges the pull request as soon as the review approves and the CI is green. Switched on per project (settings page, section "PR-Agent", or the profile):

```yaml
overrides:
  pr_agent:
    mode: merge          # off | review | merge
    dry_run: false       # true: only says "would merge"
    authors: [owner, collaborators, bots, factory]
```

- **Rules** come from the base branch, never from the pull request, so a pull request cannot loosen the rules it is judged by: `.factory/review.md`, per area `.factory/review/*.md` with `paths:` in their front matter, and the `CLAUDE.md` and `AGENTS.md` of the root and of each changed folder.
- **Review** (`stations/pr-reviewer.md`): a fresh read-only agent on the head commit. A blocking finding needs the exact line, the quoted code, a concrete input that reaches it and a check of callers and guards; style and "what if" never block. Lowered gates (tests deleted or skipped, thresholds relaxed, CI steps removed) go under `needs_human`: the review may approve, but the pull request is not merged without you. Posted as a GitHub review with comments on the lines; an approval when GitHub allows it. `FACTORY_REVIEW_TOKEN` (a second identity's token as a repository secret) makes its approvals and change requests count for the branch protection.
- **Merge gate** (fixed rules, no model): the newest head reviewed and approved, no `needs_human`, every check green (or every check in `pr_agent.merge.required_checks`), and a commit without any check is never green, no unresolved review discussion (its own blocking comments it resolves once a later review approves), no label `do-not-merge`, at most `max_changed_lines`, nothing under `never_paths` (`.github/`, `.factory/`), no conflict, and `min_age_minutes` since the review. A person's branch stays after the merge; a factory ticket merged this way ends as if deliver had merged it.
- **Fix rounds** (`pr_agent.fix`, off by default): a pull request that is held only by something an agent can repair does not have to wait for you. With `fix: factory` or `fix: all` the blockers go back to an agent, it pushes a commit, the new head is reviewed, and this repeats until the gate passes and the pull request is merged.
  - *What goes back:* the blocking findings of the review, red checks (with the end of the failed log), a conflict with the base (the base is merged in and the conflict resolved), and unresolved review discussions (answered under the comment with the commit, then resolved).
  - *What never starts a round:* a `needs_human` point (unless `pr_agent.needs_human: assume`, see "Dark mode"), a change under `never_paths`, the label `do-not-merge`, a draft, the size limit. While one of these holds the pull request, a round would cost money and still not merge it. Checks that are still running and the wait after the review are not blockers; the agent waits.
  - *Whose pull requests:* `factory` only those on a factory branch: the ticket goes back to its implementer (phase `rework_pr`), and checks, review and judge run as in any rework. `all` also the owner's and collaborators' pull requests in this repository: the station `pr_fixer` (`stations/pr-fixer.md`) works on the pull request's own branch and pushes a commit to it. Never a fork's branch, never a bot's.
  - *Limits:* once per head, so a round that changed nothing is not repeated; at most `max_fix_rounds` per pull request (default 3, `0`: no limit), then the agent says so once in a comment and the pull request stays with you. Each round costs one fixer run (`fix_budget_usd`) and one review, both from `limits.daily_budget_usd`; a sweep starts at most `max_reviews_per_sweep` reviews and, counted on its own, `max_fixes_per_sweep` fix rounds (default: as many as reviews). With `dry_run: true` the agent only logs "would fix".
  - *Good to know:* the fixer cannot change `.github/` or `.factory/`. A push with the job's token starts no workflow of the project by itself; the factory releases held runs or starts the workflows of `delivery.trigger_workflows` on the branch, as it does for a ticket's pull request. The log and the drawer of the pull request show each round (fix requested, fixed, fix without a result, gave up fixing).
- **Budget and board:** a review costs money like a ticket's stations do, and both draw on `limits.daily_budget_usd`. Once the day's budget is used up, no review starts (the orchestrator panel says so once per sweep) and the sweep asks again the next day; merging what is already reviewed goes on. On the project's board the agent has a strip of its own under the orchestrator's: its mode, what it did last, how many pull requests are open, wait for a review or need you. The strip opens its drawer: today's reviews, merges and cost, the open pull requests as cards of their own kind (a review only, no stations), and the agent's log. Every action goes into the pull request's `pr.json` on the state branch (`log`: requested, reviewed, merged, held, waits for the budget), with the run that did it, also for reviews that `review-pr.yml` started outside a sweep. A card or a log row opens the pull request: why it is not merged, every round's review (earlier rounds are kept as `reviews/rN.md`), the reviewer's session and that pull request's log. "Review now" starts a review of a head that has none yet.
- **Trigger:** `factory.yml` of the project runs `review-pr.yml` on every push to a pull request of the same repository and on the owner's comment `/factory review`. The orchestrator requests a review for every head that was not reviewed yet (at most `max_reviews_per_sweep` per sweep; Dependabot's runs get no secrets, so they always come this way) and merges what passes once the CI is green. A pull request need not wait for that sweep: the review run tries the merge as soon as its verdict is stored (it waits out `min_age_minutes` itself), and the project's CI turning green on the branch tries it again (ci-result); the review run's own check (`merge.own_checks`, default `pr / review`) does not count as pending once the review of that head is stored. A project whose `factory.yml` predates the agent has no `pr` input: the orchestrator then reviews in its own run. State: `prs/N/` on the state branch; decisions appear in the orchestrator panel of the board.

### Reviews that count: a second identity

GitHub lets nobody approve or request changes on a pull request they opened themselves. The factory opens its pull requests with the job token (`github.token`), so its own review on them can only be a comment: it never blocks, and a branch protection that requires an approving review can never be met by the factory. The review then says so in its last line ("Nur Kommentar: …").

A second identity fixes that. With the secret `FACTORY_REVIEW_TOKEN` set, the factory posts its reviews with that token: blocking findings appear as "Changes requested", an approving review as "Approved". This holds for the ticket's own review and for the PR agent.

Two ways to get such a token:

- **A GitHub App** (best): create an App in your account with the repository permissions "Pull requests: Read and write" and "Contents: Read", install it on the project, and create an installation token in a workflow step (for example with `actions/create-github-app-token`). An installation token lives for one hour, so nothing long-lived is stored.
- **A bot account**: a separate GitHub user that is a collaborator of the project with write access, and a fine-grained personal access token of that user, limited to the project, with "Pull requests: Read and write" and "Contents: Read".

Then store it and pass it on:

```bash
gh secret set FACTORY_REVIEW_TOKEN --repo OWNER/REPO
```

The `factory.yml` from `templates/product/` already hands the secret to the jobs that post reviews (`ticket`, `orchestrate`, `pr`); an older `factory.yml` needs the line `FACTORY_REVIEW_TOKEN: ${{ secrets.FACTORY_REVIEW_TOKEN }}` under `secrets:` of those jobs.

Never use your own personal token for this: the review would be yours, and you are usually the one whose approval the branch protection asks for. Only the delivery job and the PR agent get the token. Agents and the project's checks start with a scrubbed environment and never see it, and it is removed from everything the factory writes down.

Without the secret nothing changes: the review is posted as a comment with the note, and the settings page lists the secret as "nicht gesetzt, freiwillig".

### CI that starts at once: a token for pushes

GitHub treats whatever the job token (`github.token`) pushes or opens as the work of a workflow: the project's CI on that pull request is held for an approval or not started at all. The factory releases held runs itself, but only when one of its jobs looks: right after its own push if GitHub has listed the run by then, otherwise at the next sweep. Until then the pull request waits with nothing running.

With the secret `FACTORY_PUSH_TOKEN` set, the factory pushes ticket branches and opens pull requests with that token. GitHub then starts the project's workflows right away, as for a person's push, and the factory neither waits for held runs nor starts the workflows of `delivery.trigger_workflows` a second time. Everything else (comments, labels, the factory's state, merging) stays with the job token.

Three kinds of token work:

- **A GitHub App** (best): repository permissions "Contents: Read and write" and "Pull requests: Read and write", installed on the project. Its pull requests are the App's, so you can still review them.
- **A bot account**: a collaborator with write access and a fine-grained token limited to the project, with the same two permissions.
- **Your own fine-grained token**, limited to the project, with the same two permissions. The pull requests are then yours: GitHub lets you comment on them but not approve them or request changes, so "Your review on the pull request" no longer sends a ticket back. Fine when the factory merges on its own; not when you want to gate merges with your review.

```bash
gh secret set FACTORY_PUSH_TOKEN --repo OWNER/REPO
```

The `factory.yml` from `templates/product/` hands the secret to the jobs `ticket`, `orchestrate` and `pr`; an older `factory.yml` needs the line `FACTORY_PUSH_TOKEN: ${{ secrets.FACTORY_PUSH_TOKEN }}` under `secrets:` of those jobs. The jobs that push get the token (work, combine, deliver, the orchestrator and the PR agent); the judge, which runs the product's code, does not. Agents and the project's checks start with a scrubbed environment and never see it, and it is removed from everything the factory writes down. A token GitHub refuses (expired, or without access) does not stop a ticket: the job token pushes instead, as without the secret. The token cannot change files under `.github/workflows/` unless you also give it "Workflows: Read and write"; the factory never changes those.

## Maintenance stations

Stations that are not tied to a ticket and still change code and open pull requests of their own (`factory/maintenance.py`). Each run works on a branch `factory/maint-<station>-<YYYYMMDD>[-n]` from the current base: the station with write access, the guard that restores `.github/` and `.factory/`, the project's checks (red after `check_rounds` attempts: nothing is pushed), the reviewer on the diff (blocking points go back to the station once), then the push and the pull request. The branch has no ticket number, so the PR agent takes the pull request like any other: review, fix rounds, merge gate. With `merge: review` the pull request carries the label `do-not-merge` (`pr_agent.hold_label`) and waits for you; remove the label and the PR agent merges it once its gate passes. With `merge: auto` the PR agent merges it on its own (`pr_agent.mode: merge` needed either way). Runs, findings and cost appear in the orchestrator panel of the board and count against `limits.daily_budget_usd`; each run is kept under `maint/<station>/runs/` on the state branch.

**Security station** (`maintenance.security`, off by default, `factory/security.py`): after every merged pull request it looks at that pull request's diff, and every `every` (default `7d`) at the whole repository and its dependencies.

```yaml
overrides:
  maintenance:
    security:
      enabled: true
      merge: review              # security fixes wait for you; auto: the PR agent merges them
      merge_dependencies: auto   # dependency bumps, in a pull request of their own
      scanners: [semgrep, pip-audit, npm-audit, gitleaks]   # also bandit; only installed ones run
```

- *Method:* the scanners run first, without a model; one that is not installed on the runner is skipped with a note. A read-only triage (`stations/security-triage.md`) drops false positives with a reason, adds what the scanners miss in the changed code, and groups the real findings. Each group, at most `max_prs` per run and the most severe first, becomes one pull request (`stations/security.md`): a failing test that proves the finding where that is possible, the fix of the cause, green checks, and a description of the risk, the proof and the change. Dependency bumps get a pull request of their own.
- *Unfixable findings:* an issue with the label `security` in a private repository; a draft security advisory in a public one, so exploit details are not published. GitHub's job token cannot write advisories: give `FACTORY_PUSH_TOKEN` "Repository security advisories: write", otherwise the station opens an issue that says a finding needs you, without its details. In a public repository the station's sessions stay on the runner, and the state branch holds no finding titles.
- *No duplicates, no conflicts:* each finding has a fingerprint; one with an open pull request or issue, or one dismissed as a false positive in the last 30 days, is not taken up again. Files that open pull requests or running tickets change are left alone in that run.
- *Skipped:* the maintenance stations' own pull requests, pull requests that change only `skip_paths` (documentation) and pull requests without code.
- *Triggers:* the job `maintenance` of `factory.yml` runs `maintenance.yml` when a pull request is merged (`after-merge:<N>`); its run job starts only when a maintenance station is on. A merge made with the job's token starts no workflow, and a run can fail: the orchestrator keeps a marker ("scanned up to commit X") and starts a run for every merge after it that has none yet (at most `max_runs_per_sweep` per sweep), and the full scan when it is due, through the input `maintenance` of `factory.yml` (`security:pr:<N>`, `security:full`; also by hand). A `factory.yml` without that input gets the run inside the orchestrator's own job.
- *A project's factory.yml from before this:* add the input `maintenance` under `workflow_dispatch`, `&& !inputs.maintenance` to the `if:` of the job `ticket`, `|| inputs.maintenance` to the `concurrency` group, and the job `maintenance` from `templates/product/.github/workflows/factory.yml`.

**Docs station** (`maintenance.docs`, off by default, `factory/docs.py`): brings the documentation up to date with the code after merges, in batches. When the base branch is past its marker ("documented up to commit X"), no docs pull request is open and no docs run is on its way, the orchestrator starts one run over every pull request merged since; merges that come in while a docs pull request is open wait for the next one, so the station never competes with itself over the same pages.

```yaml
overrides:
  maintenance:
    docs:
      enabled: true
      mode: review               # review: the pull request waits for you; merge: the PR agent merges it
docs:                            # the project's layout (profile, top level)
  paths: [docs/, README.md, CHANGELOG.md]   # the only files the station may change
  reference: docs/reference/                # generated reference pages
  notes: "Guides go to docs/guide/, one page per command."
  facts:
    commands:
      - { name: "mytool --help", run: "python -m mytool --help", page: cli.md }
    files: [config.example.yaml]
```

- *Method:* a read-only triage (`stations/docs-triage.md`, role `docs_triage`) reads the merged pull requests and the documentation and lists which page needs what; when no page needs anything the run ends and the marker moves on. The writer (`stations/docs-writer.md`, role `docs_writer`) changes those pages in English (`language`), in the profile's layout. Everything it changes outside `docs.paths` is thrown away, as are changes to `.github/` and `.factory/`. The project's checks and the factory's link check (every relative link and image in a changed page must point to a file that exists; web links are not fetched) must pass, the reviewer reads it, and the pull request lists the pull requests it covers.
- *Generated reference pages:* Python runs the profile's `docs.facts.commands` in the repository (with the same scrubbed environment as the checks) and writes their output, and the `docs.facts.files`, as pages under `docs.reference`. The agents never write them: they are written again after the writer, so a page always says what the code says. When only these pages changed, the pull request is made without an agent.
- *Cleanup:* once, by hand, the station goes through the whole documentation (`docs:cleanup`, budget `budget_cleanup_usd`): the button "Doku aufräumen" in the orchestrator's drawer on the board, or the input `maintenance` of `factory.yml`.
- *The implementer:* while the station is on, the implementer's prompt says that documentation pages are the station's, and that it keeps the help in the code (command help, docstrings, error messages) accurate.

## Connecting a project

The easiest way is the web interface: "+ Projekt verbinden" at the top right of the board (or `http://127.0.0.1:8787/settings#verbinden`).

1. Enter the repo (the name as `owner/name` or the GitHub address; your own repos are suggested) and click "Prüfen" (check). The page shows what is already there and what is missing, and suggests setup and checks from the files of the repo.
2. Look at or change the target branch, the runner and the commands of the checks, then click "Verbinden" (connect).
3. The page creates the labels, allows Actions to open pull requests, opens a pull request with profile, workflow and ticket template, and adds the project to the board. If the project does not work on the default branch, a second pull request follows that only brings the workflow onto the default branch.
4. What is left for you: merge the pull requests and enter the access to Claude as a secret. The page shows the command; it does not touch the token.

The page never writes directly to a branch that is being worked on. A connected project always shows the same state under its name ("Stand neu prüfen": check again), and "aus dem Board nehmen" (remove from the board) takes it out of the display again.

The same by hand:

1. `setup/attach-project.sh OWNER/REPO` creates the labels and allows Actions to open pull requests.
2. Copy the contents of `templates/product/` into the repo and adapt `.factory/profile.yaml` (checks, scenario repo).
3. Set a model access as a secret, one of the two:
   ```bash
   gh secret set ANTHROPIC_API_KEY --repo OWNER/REPO
   ```
   ```bash
   gh secret set CLAUDE_CODE_OAUTH_TOKEN --repo OWNER/REPO
   ```
   The second way uses your Claude subscription; `claude setup-token` creates the token.
4. For the judge, create a private scenario repo and store its deploy key (read-only) as the secret `SCENARIOS_DEPLOY_KEY` in the product repo.

For projects that do not develop on the default branch or need a runner of their own:

- **Target branch:** `base: develop` in the calling workflow (both places). Tickets then start from that branch, pull requests target it, and the profile is read from there. The calling workflow itself must be on the default branch, because GitHub evaluates issue events only there.
- **Required checks:** When the factory opens a pull request with the job token, GitHub often holds that pull request's workflows back for approval (`action_required`). Only those runs report to the pull request; as long as they wait, it stays blocked, even if the same checks are green when started another way. The factory therefore approves such runs itself after opening and after every push it makes. A workflow that still waits for approval on the newest commit counts as a pending check, so the pull request is not merged on the strength of other checks alone; the orchestrator's sweep and the PR agent release it when they find it. If GitHub holds nothing back, this applies: a pull request of the factory starts no workflows of the project. If branch protection requires checks, the profile names them under `overrides.delivery.trigger_workflows`; the factory then starts them itself on the ticket branch. The workflows need the trigger `workflow_dispatch` for that.
- **CI as a gate without agents waiting:** If the CI needs a machine that exists only once (a Mac with a Unity licence), the work job stays on GitHub's runners (`runtime: { work: linux }`), and only the checks that do not need that machine run in the ticket. The heavy suite runs as CI on the pull request and waits for its runner there. Its result comes back through a last job in the CI workflow that calls `report-ci.yml` (example at the top of that file): the factory starts the CI with the job token, and for such runs GitHub starts no `workflow_run`; `workflow_dispatch` is the one way back. For runs a human triggers, the calling workflow also listens to these workflows with `workflow_run` (their `name:`, only on `factory/**` branches). If the CI is red, the ticket goes back to rework with the log of the failed steps (`rework_ci`) and then runs up to the pull request again; after `pipeline.max_ci_rounds` red rounds it stops. The settings page enters the trigger when connecting if required checks are given.
- **Faster checks before the merge:** before a merge the factory brings in the newest base and runs the checks once more. A check can name a faster command for that run only, while `run` stays the full suite everywhere else:
  ```yaml
  checks:
    - name: tests
      run: python3 -m pytest tests -q
      after_base: python3 -m pytest tests -q -n auto   # pytest-xdist: the suite on every core of the runner
      timeout_minutes: 30
  ```
  Running the suite in parallel (pytest-xdist's `-n auto`, `jest --maxWorkers`) pays only on a runner with cores to spare: give the work job a runner of its own or lower `limits.max_parallel_tickets`. A command that runs only the tests the base's change affects is just as possible; the project's CI on the pull request still runs the full suite.
- **Slowly built folders:** `warm_dirs: [Library]` in the profile names folders that git ignores and that the project's tools rebuild only slowly (Unity's `Library/`). Every ticket folder and every parallel worker starts with a copy from the runner's checkout, on APFS as a clone without extra space. After green checks the runner takes over the newer state so that the next ticket starts warm.
- **Own runner:** `runtime: { work: unity }` in the profile sends the work job to the runner of that capability. The small control jobs (route, deliver, CI report, orchestrator, outcome) run on GitHub's runners unless the calling workflow gives every `uses:` job `runner: '["factory-mac"]'`; then the whole factory runs on your own machines. On your own runners the checkout does not clear ignored folders such as Unity's `Library/`. There the agent runs without a sandbox and may only start the programs from `agent_commands`.
- **Spotlight on a Mac with runners:** Spotlight indexes every new file, and a runner's `_work` folder gets new checkouts and build output with every job; with many runners its indexer (`mds_stores`) takes a noticeable share of the CPU. The board puts a `.metadata_never_index` file into the `_work` folder of every runner in your home folder (`~/actions-runner*`) when it starts and when the settings page adds a runner; `setup/install-board-service.sh` does the same. No administrator rights are needed, and only macOS is touched. If Spotlight still shows activity there, add the runner folders under System Settings → Spotlight → Privacy.

After that: write an issue from the template and set the label `factory:go`. The label counts only if the owner of the repo sets it.

## Operating

| You want to | How |
|---|---|
| start a ticket | label `factory:go` on the issue |
| answer a question | reply in the issue; the ticket carries on |
| approve a big plan | reply with `/approve`, or with a change request |
| restart a stopped ticket | "Neu starten" (restart) on the board, or set `factory:go` again; it carries on where it stopped, with fresh budget. A comment from you before that goes to the implementer as a hint |
| let a ticket whose run broke off carry on | "Erneut anstoßen" (kick again) in the ticket on the board: starts the workflow for the issue again, the ticket carries on in its phase. A run that is still working is not doubled; the new one waits behind it |
| stop everything in a project | "Projekt anhalten" (stop project) on the board: disables the factory workflow and cancels its runs; "Fortsetzen" (resume) turns it back on |
| test the plumbing without tokens | Actions → factory → Run workflow, tick "Trockenlauf" (dry run) |

The state of a ticket lives in the branch `factory-state` of the product repo under `tickets/<number>/`: all contract files, `status.json` and `events.jsonl`.

## Board

A small Kanban board shows all tickets by their state: intake, planning, implementation, review, waiting for you, stopped, pull request, done.

```bash
python3 -m factory board
```

As a service that starts at login and comes back after a crash (macOS): `setup/install-board-service.sh`. Its log is `~/Library/Logs/software-factory-board.log`; every line starts with the time it was written (ISO 8601, UTC), so a line can be matched to runs and events.

**Keeping the board current.** Tickets always run with the factory's newest code (`run-ticket.yml@main`); the board runs the code it was started with. So it knows its own commit and looks at `origin/main` every five minutes. When it is behind, the bar of every page says so: "Board läuft auf `e702b46`, `main` ist 3 Commits weiter". "Aktualisieren und neu starten" takes the new code (`git merge --ff-only origin/main`) and restarts the board; the page reloads once it answers again. Only a clean checkout of `main` is touched. On another branch, with uncommitted changes or with commits of its own, the board names the reason and changes nothing.

So run the board from its own clean clone of `main`, not from the checkout you develop the factory in:

```bash
git clone https://github.com/HanSur94/software-factory.git ~/software-factory-board
~/software-factory-board/setup/install-board-service.sh
```

<p align="center"><img src="docs/assets/board-kanban-dark.webp" alt="The board with key figures, the tickets that need you and the production line as a Kanban" width="100%"></p>

<table>
  <tr>
    <td width="50%"><img src="docs/assets/flow-signal-dark.webp" alt="Signal box: the stations as a network, lines show the throughput"><br><sub><b>Signal box ("Stellwerk"):</b> where tickets sit and how they flow</sub></td>
    <td width="50%"><img src="docs/assets/ticket-dark.webp" alt="An open ticket with the flow of its stations"><br><sub><b>Ticket:</b> every step with model and duration</sub></td>
  </tr>
  <tr>
    <td width="50%"><img src="docs/assets/flow-timetable-dark.webp" alt="Timetable: every ticket on a time axis"><br><sub><b>Timetable ("Fahrplan"):</b> where the time went</sub></td>
    <td width="50%"><img src="docs/assets/flow-line-dark.webp" alt="Line: the stations as sections of the hall"><br><sub><b>Line ("Linie"):</b> the belt seen from the side</sub></td>
  </tr>
</table>

The captures show the board with a sample project.

Then open `http://127.0.0.1:8787`. Every project has its own board at `/p/OWNER/REPO` (local runs at `/p/local/N`): at the top what needs you, below it the production line with one lane per station, at the end the finished tickets. The start page shows all projects as tiles with open points, running work and cost; if only one project is connected, it opens that project's board directly. You switch between projects in the bar at the top. The board only reads: the branch `factory-state` of the repos under `board.repos` in `settings.local.yaml` (through `gh`) and the local runs under `board.local`. It refreshes every 8 seconds; a ticket that is being worked on has a highlighted edge.

Stopped tickets have the button **Neu starten** on their card, tickets in progress have the button **Erneut anstoßen** in the opened flow. Both start the project's workflow `factory.yml` for that issue, with your `gh` access; like the settings page, the board accepts such requests only from itself on this machine.

A click on a card opens the flow of the ticket:

- **Stations** in order: which is done, which is running, with duration and cost per station and per run
- **Skills:** which were offered to a station and which the agent really called
- **Tools:** how often which tool ran (Bash, Read, Edit, …)
- **Place:** where the station ran, for example "GitHub runner, fresh VM, no Docker"
- **Activity:** every tool call of the agents with its time, refreshed every few seconds during the run. The judge is missing there on purpose, because what it does gives the scenarios away.
- **Tokens and context window:** per run the exact tokens (input, output, read from cache, written to cache) and how full the context window was at most
- below that the mandate, the plan, the findings of the review, the failures the judge reported and the history of events

A click on a **station** in the flow opens its sessions next to it: the order to the station, what the agent said, every tool call with input and result, the answer at the end and the files the station wrote. Credentials are removed before writing. The judge's session stays in its job.

At the top of the board is the state of your **Claude subscription**: what percentage of the quota is used and when it resets. The board reads it with the login of the Claude CLI on this machine; it applies to the whole subscription, not only to the factory. Per ticket the board shows by how many percentage points the value rose during the ticket.

Below the board is a table of all tickets: duration and cost per station, working time, lead time, total cost, tokens, subscription use and skills used.

**Quality** is counted from the tickets' events, on the overview and in `python3 -m factory report`:

- **Without rework:** of the tickets that reached a pull request, those that never went back to the implementer.
- **Merged:** merged, closed without a merge and still open, of the same tickets.
- **What sent tickets back:** each rework round counts for the station whose verdict came before it (checks, review, judge, the project's CI, your own review). The reviewer names the kind of every blocking finding (`correctness`, `tests`, `scope`, `style`, `security`), and the report counts them.
- **Per week and per project:** by the week a ticket started.

A check that ends at its time limit has not failed a test. It runs once more before it counts as failed (`verify.retry_timed_out_checks`), and the report says how many failed checks ended that way. If that is most of them, raise the check's `timeout_minutes` in the project's profile or make the suite faster.

**Measures against rework rounds** (`pipeline.measures`) can be switched on one at a time. Every agent run notes the measures it worked under, and the report and the quality card show the tickets with a measure next to those without. The tickets without are mostly the older ones, so read it as before and after. Switch on one, count for two weeks, then the next:

- `self_review` (on): as its last step the implementer goes through its own diff against the list the reviewer uses (`stations/_review-checklist.md`, one file for both).
- `observable_criteria` (off): the planner writes every acceptance criterion as behaviour that can be observed from outside the code, and the plan check looks for it. This is for tickets the judge sends back.

For this the factory reads every agent run line by line and publishes its state before every station and about every 15 seconds while it runs.

## Running locally

The same flow without GitHub, with the Claude login of this machine:

```bash
python3 -m factory local --repo ../my-project --issue 1 --issue-file ticket.md --scenarios ../my-project-scenarios --budget 5
```

The issue is a Markdown file (the first line is the title). Work happens in a separate worktree under `~/.cache/software-factory/<project>/`; the working state in the project folder stays untouched. Locally there is no sandbox: the implementer may only start the programs the profile names under `agent_commands`.

Tests of the factory itself, without model calls:

```bash
python3 -m pytest -q
```

## Security

- Agents and checks get a cleaned environment without a GitHub token. Only the control script does git operations over the network.
- Changes to `.github/` and `.factory/` are discarded before every commit. The profile is always read from the base branch.
- Stations that should only read cannot change the working state: what they change is reset.
- The judge gives out only the score and the failure. A failure that contains text from a scenario is held back.
- Every ticket has a budget; when it is used up, the ticket stops.
- Docker is not used. On GitHub every job runs in a fresh virtual machine that is thrown away afterwards; locally the factory runs without a sandbox in a separate worktree.

### A sandbox for the agent's commands

The list `agent_commands` says which programs an agent may start. It does not say what those programs do: a test runner runs any code. On a runner that is not thrown away (a Mac mini, a Unity machine) that code could write anywhere and talk to any host. `agent.sandbox: native` closes that:

```yaml
agent:
  sandbox: native                     # none (default) | native | container (below)
  sandbox_required: true              # fail the run when this runner cannot build the sandbox
  sandbox_write: ["~/.npm", "Library"]  # caches and folders besides the worktree; relative: in the worktree
  network:
    allow: ["api.example.com", "*.example.org"]   # on top of the default list
    # defaults: false                 # only the hosts named here
```

- **Writing** works only in the run's worktree, the ticket's folder, the temporary folder and the folders in `sandbox_write`. Reading is not limited.
- **The network** goes through a proxy that lets through only hosts on the list. The default list holds the model API, GitHub and the package registries of npm, PyPI, crates.io, Go, RubyGems, Maven, Gradle, NuGet and Unity. Everything else is refused.
- **What was refused** is in the run's event and on the board, in the step's facts: "Von der Sandbox blockiert: example.org:443". A project that needs the host adds it to `network.allow`.

The agent CLI builds the sandbox with the operating system's own means: Seatbelt on macOS (built in), bubblewrap and socat on Linux (`apt-get install bubblewrap socat`; on GitHub's own Linux runners the factory's workflows install them when the mode is `native`). A runner without them runs the command without a sandbox and the board says "Sandbox: verlangt, aber nicht aktiv"; with `sandbox_required` the run fails instead. Only Claude Code has this sandbox today; a station on another harness says so on the board.

Limits: the sandbox holds the shell commands and everything they start. The CLI's own file tools and MCP servers are not inside; those stay under the CLI's permission rules. Hosts are matched by name, the content of a connection is not inspected. Check a runner once with a real run: `FACTORY_SANDBOX_LIVE=1 python3 -m pytest tests/test_sandbox.py -k live`.

**A whole station in a container** (`agent.sandbox: container`, Linux runners only) is the other way. The agent CLI itself, its file tools and everything it starts run in a throwaway container:

```yaml
agent:
  sandbox: container
  sandbox_required: true
  container:
    image: ghcr.io/me/my-project-agent:1   # holds the agent CLI and the tools the project's commands need
    # engine: podman                       # default: docker
    # network: none                        # default: bridge; or a network set up on the runner
    # args: ["--cpus", "4"]                # further arguments of "docker run"
```

- **The container sees only the run's folders**, at the paths they have on the runner: the worktree, the ticket's folder, the repository's git data, the caches of `sandbox_write` that exist, and the skill packs (read-only). The runner's home folder, other tickets and its keys are not there. The home folder inside is an empty one that is deleted after the run.
- **Access to the model** reaches the container as an environment variable, by name. A login stored in the runner's home folder is not there, so a run in a container needs the token or the API key.
- **The network** is the container network you name. This mode has no host allowlist of its own: `bridge` is open, `none` reaches nothing (not the model either), and a network with an outgoing proxy is yours to set up on the runner.
- **The image is the project's.** The factory does not build or pull one for you beyond what `docker run` does. Which commands may run stays the list of `agent_commands`; RTK is left out, because its hook is a program of the runner. A station in the Codex CLI runs without Codex's own sandbox there, because the container is the sandbox.
- Not for macOS or a Unity machine: there the mode says "Sandbox: verlangt, aber nicht aktiv" and the run goes on without it, or fails with `sandbox_required`.

To report a vulnerability, see [SECURITY.md](SECURITY.md).

## Status

Unattended runs with a holdout judge and dark mode with auto-merge are implemented. Dark mode is switched on per project and runs in a test project.

Still open:

- Parallel workers of a ticket run on the same runner in the same job, not on several machines. Several tickets run side by side, each in its own run.
- The runner is chosen per job (work, judge), not per station.
- The plan check uses its own prompt in the pattern of fresh reviewers. The skill `egm-review-loop` is prepared (`roles.plan_check.entry`) but not yet tried unattended.
- No merge queue and no rollback. Instead of the queue, delivery brings in the base branch before the merge and checks again; the judge does not run a second time after that.
- An automatic merge by the job token triggers no further workflows and is not counted as a human verdict.
- The judge plays scenarios through the command line. For games (measurements, sliced screenshots) there is no implementation yet.
- Pull requests opened by the job token trigger no other workflows, or only held ones. The factory releases held runs and can start named workflows itself; the secret `FACTORY_PUSH_TOKEN` ("CI that starts at once") removes the wait.
- The board and the settings page are in German only. The machine page speaks German and English (switch at the top right), and so does everything the factory writes on issues and pull requests (`ui.language: de | en`, per project in its overrides). Commands people type (`/approve`) and label names are the same in both. The texts are in `factory/i18n/`, one file per language. What an agent writes (questions, findings, the plan's summary) is in the language of the issue.

## License

MIT, see [LICENSE](LICENSE). Free software: using, changing and passing it on is explicitly allowed.
