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
  "Decide later". Text you have not sent is kept when you reload, and earlier
  rounds can be read again.
- **Approvals:** the formatted document with **Approve**, **Edit** (you see the
  difference before approving) and **Reject** (feedback required; the stage is
  generated once more, and a second rejection ends the run).
- **Open questions:** escalations and differences found by the final check are
  listed with proposals and what each one does. Choose one or write an answer,
  then resume.
- **Next phase:** when the active phase is implemented, the page offers to
  activate the next one.
- **When a run ends,** the page says why and what to do next, for example after
  a usage limit, a reached budget or a failed call.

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

**Review changes** shows the difference that **Save** writes. Comments, the
order of keys and settings you did not change are kept. A value the harness
would not accept is shown at its field and cannot be saved. If the file was
changed elsewhere after the page loaded it, nothing is written; you can reload
the file and keep your entries.

In a project without `harness.config.yaml`, the page first asks for a project
name, offers a preset and asks for your requirements.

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
