# The settings page

`harness ui --project <dir>` opens a page in your browser to edit the project's
`harness.config.yaml`, `requirements.md` and `instructions.md`. The files stay the source of truth: you can still edit
them by hand, and the CLI reads them as before.

```bash
harness ui --project ~/my-project              # picks a free port, opens the browser
harness ui --project ~/my-project --no-browser # only prints the address
harness ui --project ~/my-project --port 8765
```

Open exactly the address it prints; it ends with a token. Stop the server with
Ctrl+C.

## What you can set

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

## Requirements and instructions

Both are edited as plain text and saved like the settings: shown as a difference
first, refused if the file changed on disk, with the file's line endings kept.
The page reads and writes only these two files.

If a run has already started an increment, saving changed requirements asks
first: the next `harness run` archives the current spec and progress and starts a
new increment, and open escalations stop that run until you resolve them.
Changing only `instructions.md` does not start a new increment or generate
approved stages again.

## Presets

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

## When changes apply

At the next `harness run`. Artifacts you have already approved are not generated
again just because a model changed; `harness run --from <stage>` does that.

## Security

- The server listens on `127.0.0.1` only. It is not meant to be reached from
  other computers, and there is no login.
- Every request for data needs the token of this start, and requests naming
  another host or coming from another web page are refused. Anyone who has the
  address can change the settings while the server runs, so do not share it.
- API keys and tokens are never entered, stored or shown. Set them up in your
  environment (see [subscription mode](subscription-mode.md)).
- The page loads nothing from the internet and works offline.
