# User manual

The Project Build Harness takes a project from written requirements to implemented code with
the help of Claude. It works through the stages requirements, survey (existing projects only),
concept, guidelines, tickets and implement, and stops for your approval along the way. You can
run it from the command line (CLI) or from a web page on your own computer (UI).

## 1. Prerequisites

| What | Needed for | Check |
|---|---|---|
| Linux or Windows (macOS is expected to work, but is not tested) | everything | |
| [Git](https://git-scm.com/downloads) | everything | `git --version` |
| [uv](https://docs.astral.sh/uv/getting-started/installation/) | installing and running the harness | `uv --version` |
| Python 3.12 or newer (`uv` can download it) | everything | `uv run python --version` in `harness/` |
| [Claude Code](https://docs.claude.com/en/docs/claude-code/setup), version 2 or newer | survey, implement and review; with a subscription, every stage | `claude --version` |
| A Claude subscription **or** an Anthropic API key | model calls | see [section 3](#3-connect-to-claude) |
| [Docker](https://docs.docker.com/get-started/get-docker/) (on Windows: Docker Desktop with **Linux containers**) | running the tests of the generated project | `docker info` |

Windows also needs Developer Mode or an elevated terminal if you use parallel implementation
with linked dependency folders. See [harness/README.md](harness/README.md) for the other
differences on Windows. A run with a real model on Windows has not been tried yet.

## 2. First-time installation

1. Get the code and install the dependencies:

   ```bash
   git clone https://github.com/AinoLampe/ProjectBuildHarness.git
   cd ProjectBuildHarness/harness
   uv sync
   uv run harness --help
   ```

2. Build the container image once. Start Docker first, and run this from the repository root
   (`ProjectBuildHarness/`, one level above `harness/`):

   ```bash
   docker build -t harness.invalid/devcontainer:latest harness/docker/devcontainer
   ```

   The image is for Python projects. For other languages, or for projects with their own
   dependencies, see [harness/docs/container-image.md](harness/docs/container-image.md).

All `uv run harness ...` commands in this manual are run from the `harness/` folder.

## 3. Connect to Claude

Choose one of the two.

**Claude subscription**

```bash
claude login
claude auth status    # must show "loggedIn": true
```

See [harness/docs/subscription-mode.md](harness/docs/subscription-mode.md).

**Anthropic API key**, set in the terminal from which you start the harness:

```bash
export ANTHROPIC_API_KEY="your-key"       # Linux, macOS
```

```powershell
$env:ANTHROPIC_API_KEY = "your-key"       # Windows PowerShell
```

The budget limit of a run is only enforced with an API key.

## 4. The project folder

The harness works on a project folder, which you pass as `--project`. Use a folder of its own,
outside the harness repository. It needs two files:

* `harness.config.yaml`: the settings.
* `requirements.md`: what should be built, in your own words.

An optional `instructions.md` guides the structuring of the requirements and the concept
interview only; the concept, guidelines and tickets are not written with it, and the implementer
and the reviewer do not get it. Put rules for the implementation in one of these places:

* **The guidelines**: coding and escalation rules. Edit them at the guidelines approval (with
  `gates.guidelines: auto_approve` there is none).
* **A `CLAUDE.md` in the project folder**: rules for the implementer's behaviour. The reviewer
  does not load it. With parallel implementation, commit it, so that every session has it.

The results are written into the same folder, mostly under `spec/`.

Create the folder:

```bash
mkdir ~/my-project              # Linux, macOS
```

```powershell
mkdir $HOME\my-project          # Windows PowerShell
```

The examples below use `~/my-project`. In Windows PowerShell write `$HOME\my-project`.

## 5. Running from the UI

```bash
uv run harness ui --project ~/my-project
```

The browser opens. If it does not, open the printed address, including the token at its end.
Options: `--port <number>` (default 8737, or the next free one) and `--no-browser`.

### First-time setup of a project

1. Click **Set up the settings**.
2. Enter a **Project name**.
3. Optionally choose a preset and click **Apply**. Without one, the balanced default models
   are used. **No preset (balanced defaults)** brings them back after a preset.

   | Preset | For |
   |---|---|
   | Subscription – balanced | Claude subscription |
   | Subscription – best quality | Claude subscription; reaches usage limits sooner |
   | API – balanced | API key |
   | API – low cost | API key, smaller budget per run |

4. Write your **Requirements**.
5. Click **Save** and wait for **Saved.** Nothing is written to disk before this.

### Run

1. Open **Run** and click **Start** (**Resume** if the project has been run before).
2. Answer when you are asked. The tab title shows `(!)` while the harness waits for you and
   `(done)` when the run has ended.
   * **Interview:** answer each question or choose **Decide later**. Where answers are
     proposed, choose one or write your own.
   * **Approvals:** **Approve**, **Edit** or **Reject** with feedback. A second rejection ends
     the run.
   * **Open questions:** choose a proposal or write an answer, then resume.
   * **Next phase:** if the project is built in phases, the page offers to activate the next.
3. **Stop** ends the run. Finished stages and tickets are kept.
4. When a run has stopped, the page says why and offers the options that fit. The **Run log**
   at the bottom lists every call with tokens and cost.

**Rebuild from** generates a stage and everything after it again.

Ctrl+C in the terminal ends the server, and with it a running run. The page can only be
reached from your own computer. Do not share its address. More details:
[harness/docs/settings-ui.md](harness/docs/settings-ui.md).

## 6. Running from the CLI

### Set up the project

Copy the example settings and write your requirements. From `harness/`:

```bash
cp examples/harness.config.subscription.yaml ~/my-project/harness.config.yaml
echo "A command line tool 'greet NAME' that prints 'Hello, NAME!', with tests." > ~/my-project/requirements.md
```

```powershell
Copy-Item examples\harness.config.subscription.yaml $HOME\my-project\harness.config.yaml
Set-Content -Encoding utf8 $HOME\my-project\requirements.md "A command line tool 'greet NAME' that prints 'Hello, NAME!', with tests."
```

Change `project.name` in the copied file. With an API key, use this `harness.config.yaml`
instead:

```yaml
project:
  name: my-project
  root: .
  requirements: requirements.md
runtime:
  backend: api
models:
  concept:    { provider: anthropic, model: claude-sonnet-5-6 }
  guidelines: { provider: anthropic, model: claude-haiku-5-5 }
  tickets:    { provider: anthropic, model: claude-sonnet-5-6 }
  implement:  { agent: claude-code, model: claude-sonnet-5-6 }
  review:     { agent: claude-code, model: claude-sonnet-5-6 }
budget:
  max_usd_per_run: 10
  warn_at_usd: 6
```

The length of an answer is not limited: each text stage may use the model's own maximum. To
limit a stage, set `models.<stage>.max_tokens` (**Max output** on the settings page). With an API
key, the budget check before a call assumes the longest possible answer, so a run can stop for
the budget some dollars before it is used up; a lower `max_tokens` narrows that.

### Run

```bash
uv run harness run --project ~/my-project
```

The run asks its interview questions and approvals in the terminal. Run the same command again
to resume after a stop, an error or a usage limit.

A question can show numbered answers, the first one recommended. Type a number to choose it, or
type your own answer, `!defer` to decide later or `!edit` to write in your editor. A number
that is not listed, or an empty line, asks again.

When the implementer or reviewer needs you, the run stops with an escalation. It offers
choices with a recommendation, where there is a safe one: findings that nothing can verify have
none, and a question the implementer asked without proposing answers is answered in your own
words. The run page shows the choices to pick from; you can always answer in your own words
instead. In the terminal, `status` lists them:

* **Proposals** (a review that did not pass, a merge conflict, the final check): `--choose <n>`.
* **Questions of the implementer**: one `--choose <n>` for each question, in their order, for
  example `--choose 1 --choose 2`.

### Commands

Every command takes `--project <folder>`. Use `uv run harness <command> --help` for details.

| Command | What it does | Options |
|---|---|---|
| `run` | Runs or resumes the pipeline | `--from <stage>` generates again from `requirements`, `concept`, `guidelines`, `tickets` or `implement`; `--answers-file <file>` for scripted interviews |
| `status` | Shows progress, spend and open escalations | |
| `log` | Shows the model calls with tokens and cost | `--tail <n>`, `--stage <name>`, `--session <id>` |
| `resolve` | Answers an open escalation; then run again | `--ticket <id>` (omit for a run-level one) with either `--answer "..."` or `--choose <n>` (once per question of the implementer) |
| `gate` | Approves, edits or rejects a stage result | `--stage <name>` with one of `--approve`, `--edit <file>`, `--reject "..."` |
| `phase` | Activates the next phase | `--next` or `--activate <id>` |
| `survey` | Surveys an existing project again | |
| `ui` | Starts the web page | `--port <n>`, `--no-browser` |

### Exit codes of `run`

| Code | Meaning |
|---|---|
| 0 | Finished |
| 1 | Error: for example invalid settings, budget reached, second rejection, or another run is active |
| 2 | Active phase done; activate the next with `phase` |
| 4 | Finished with warnings |
| 5 | Escalation; answer with `resolve` |
| 6 | Subscription usage limit; run again after the reset |
| 7 | The setup or the project's files need attention; read the message |
| 8 | A model call failed; run again |
| 130 | Stopped |

Only one run at a time can work on a project, whether started from the CLI or the UI.

## 7. Trying the UI without costs

The test suite has a demo mode with a scripted stand-in for Claude. It needs no login and no
Docker, and all generated content is canned. Use an **empty throwaway folder**: the demo writes
its own files and settings into it. From `harness/`:

```bash
mkdir ~/harness-demo
FAKE_WORKER=full uv run python -m tests.fakes.fake_ui ui --project ~/harness-demo
```

```powershell
mkdir $HOME\harness-demo
$env:FAKE_WORKER = "full"
uv run python -m tests.fakes.fake_ui ui --project $HOME\harness-demo
```

Then follow [section 5](#5-running-from-the-ui); a preset is not needed.

## 8. Troubleshooting

| Message or symptom | What to do |
|---|---|
| `could not read config file ... harness.config.yaml` | The settings were never saved. In the UI: enter a name, then **Save**. On the CLI: create the file ([section 6](#6-running-from-the-cli)). |
| **Save** is greyed out | Nothing was changed, a field has an error (shown on the page), or a run is active. |
| `requirements.md is empty` | Write your requirements and save. |
| Docker is not running or not reachable | Start Docker and run again. |
| The default container image has not been built | Run the `docker build` command from [section 2](#2-first-time-installation). |
| `Preflight failed (runtime.backend: claude_subscription)` | Run `claude login`, check with `claude auth status`. |
| `Claude's answer could not be used` | Nothing to correct: run again (UI: **Try again**). Finished work and answered rounds are kept. If it happens again, rebuild from that stage or choose another model for it. |
| A run stopped and it is not clear why (UI) | Read the explanation on the Run page and open the **Run log**; on the CLI use `harness log`. |
| The server does not answer (UI) | Start `harness ui` again and open the new address. |
