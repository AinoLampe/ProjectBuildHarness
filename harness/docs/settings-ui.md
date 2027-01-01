# The web page: `harness ui`

`harness ui --project <dir>` opens a page in your browser with which you take a
project from requirements to finished implementation: you set it up, start,
stop and resume the run, answer the interview, approve results, answer open
questions and watch the progress. The files stay the source of truth: you can
still edit them by hand, and `harness run` and the other commands work as before.

```bash
harness ui --project ~/my-project              # opens the browser
harness ui --project ~/my-project --no-browser # only prints the address
harness ui --project ~/my-project --port 8765
```

Without `--port` the page is served on port 8737, or on the next free one if
that is taken. Open exactly the address it prints; it ends with a token. The page
has two areas, **Run** and **Settings**.

## Running the project

**Start** appears once the settings are valid and `requirements.md` is not
empty; until then the page links to what is missing. In a project that has been
run before the button is **Resume**, and **Rebuild from** generates a stage and
everything after it again (the old results are moved to `spec/.invalidated/`).

The page shows the stage, what is going on and for how long, epics, tickets with
their review rounds, parallel sessions, spend, warnings and decisions. It asks
the server every second; closing or reloading the tab does not affect the run.

### Stopping and resuming

**Stop** ends the run and every command it started. Finished stages and tickets
are kept; the step that was running is done again when you resume. A started
interview keeps its answered rounds, and an open approval is shown again without
a new call to Claude. Ending `harness ui` (Ctrl+C) stops the run too: a run
does not go on without the server, and it is not resumed by itself.

Only one run can work on a project at a time, whether it was started here or in
a terminal. While one is active, settings, presets and requirements are
read-only.

## When you are needed

- **Interview:** one page per round. Every blocking question needs an answer or
  "Decide later". A question can come with two to four proposed answers, the
  recommended one first: choose one, write your own answer or decide later.
  Nothing is chosen for you. Text you have not sent is kept when you reload, and
  earlier rounds, with their proposals, can be read again.
- **Approvals:** the formatted document with **Approve**, **Edit** (you see the
  difference before approving) and **Reject** (feedback required; the stage is
  generated once more, and a second rejection ends the run).
- **Open questions:** escalations and differences found by the final check are
  listed with proposals and what each one does, and the implementer's questions
  with proposed answers; the recommended choice is marked and comes first. Choose
  one or write an answer, then resume.
- **Next phase:** when the active phase is implemented, the page offers to
  activate the next one.
- **When a run ends,** see below.

### After a run has stopped

The page says what happened and what to do, and offers the options that fit the
way the run ended, the stage and the state of the project, the recommended one
first. Each button says what it keeps and what is done again, and shows the
matching terminal command where there is one.

| Option | What it does |
|---|---|
| Continue the run / Try again | Resumes; finished stages, tickets and answered interview rounds are kept |
| Rebuild from a stage | Asks first, moves that stage and everything after it to `spec/.invalidated/` and makes them again |
| Open a settings group, edit the requirements or instructions | Goes to the Settings area |
| Answer the open questions, activate the next phase | As described above |
| Show the run log, copy the technical details | Changes nothing |

If Claude answers in a form the harness cannot read, it asks Claude once more by
itself. Only if that fails too, the run stops and offers **Try again**. In the
concept stage this repeats only that last step; other stages are run again. A sentence where the harness expects a structured
suggestion, assumption or question is accepted.

### Run log

**Run log**, at the bottom of the Run area, lists what `harness log` lists: time,
stage, model, tokens, cost and session of each entry, newest first, with a filter
by stage. It can be read while a run is going on. Lines it cannot read are
counted and left out.

### Notifications

The tab title is marked `(!)` while something waits for you and `(done)` when a
run has ended. **Allow notifications** additionally asks your browser to tell
you, once per event. The permission belongs to the address, so it is remembered
as long as the port stays the same.

## Settings

| Group | Content |
|---|---|
| Requirements | The text of `requirements.md` and `instructions.md` |
| Models | How Claude is reached (subscription or API key); model, reasoning effort and maximum output per stage |
| Budget | Limit and warning per run (not enforced with a subscription), model prices |
| Approvals | Where the harness waits for your approval; rounds of questions |
| Implementation | Review, tests, review rounds, parallel sessions |
| Sandbox | Network, container image and user, time limits |
| Project | New or existing project, draft concept, requirement structuring, prompts |

A setting you leave alone is not written to the file; the page shows its
default. **Reset to default** removes it from the file again. Settings that are
used rarely are under **Advanced**. Settings with only one possible value, and
`project.root`, `project.requirements` and `project.instructions` (which the
harness does not use), are not shown.

When you switch how Claude is reached, the page adjusts `provider` of the text
stages itself and marks the stages whose model needs a new choice.

A new project shows the models of the balanced preset for the chosen way of
reaching Claude, so no preset is needed. Typing in a model field filters the
list (`hai` shows the Haiku models). Below a name without a version (`opus`,
`sonnet`, `haiku`) the page says which model it stands for: with a subscription,
the current model of that family, as Claude Code picks it; with an API key the
text stages need a full name, and the page offers it as a button.

**Discard** asks for confirmation before it drops unsaved changes.

**Review changes** shows the difference that **Save** writes. Comments, the
order of keys and settings you did not change are kept. A value the harness
would not accept is shown at its field and cannot be saved. If the file was
changed elsewhere after the page loaded it, nothing is written; you can reload
the file and keep your entries.

In a project without `harness.config.yaml`, the page first asks for a project
name, offers a preset (optional) and asks for your requirements.

### Requirements and instructions

Both are edited as plain text and saved like the settings: shown as a difference
first, refused if the file changed on disk, with the file's line endings kept.
The page reads and writes only these two files.

If a run has already started an increment, saving changed requirements asks
first: the next `harness run` archives the current spec and progress and starts a
new increment, and open escalations stop that run until you resolve them.
Changing only `instructions.md` does not start a new increment or generate
approved stages again.

### Presets

A preset is a named set of settings. Applying it only fills the form: each
section the preset contains (for example all stage models) replaces that section,
others stay. Nothing is written until you save.

Each built-in preset also sets the models for requirements and survey. After
applying a preset, **No preset (balanced defaults)** puts the default models
back; it does not restore models you had picked by hand before.

The built-in presets are read-only. **Save as preset** stores the current
settings, without the `project` section, so you can apply them in another
project. Your presets are YAML files in the `presets` folder of the harness
config directory:

| System | Folder |
|---|---|
| Linux | `~/.config/harness/presets` (or under `$XDG_CONFIG_HOME`) |
| macOS | `~/Library/Application Support/harness/presets` |
| Windows | `%APPDATA%\harness\presets` |

### When changes apply

At the next run. Artifacts you have already approved are not generated
again just because a model changed; `harness run --from <stage>` does that.

## Security

- The server listens on `127.0.0.1` only. It is not meant to be reached from
  other computers, and there is no login.
- Every request for data needs the token of this start, and requests naming
  another host or coming from another web page are refused. Anyone who has the
  address can change the settings and start runs while the server runs, so do
  not share it.
- API keys and tokens are never entered, stored or shown. Set them up in your
  environment (see [subscription mode](subscription-mode.md)).
- Documents written by Claude are shown without raw HTML and images, and the
  page's security policy blocks scripts from elsewhere.
- The page loads nothing from the internet. Runs still need Claude.
