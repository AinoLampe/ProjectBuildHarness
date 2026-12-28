# ai-harness

`harness ui --project <dir>` edits a project's settings on a local web page; see
[docs/settings-ui.md](docs/settings-ui.md).

## Supported systems

Linux and Windows are supported; CI runs the tests on both. macOS is expected to work but is
not tested. All text exchanged with `claude`, Git and Docker is UTF-8, whatever the system
encoding is.

### Windows

What it needs:

* `claude`, as installed by `npm install -g @anthropic-ai/claude-code` (`claude.cmd`), and Git.
* Docker Desktop with **Linux containers**. With Windows containers the sandbox cannot run.

What differs or does not work:

* Linked dependency folders (`implementation.parallel_link_paths`, used in parallel mode) are
  symbolic links, which Windows only allows with Developer Mode or in an elevated terminal.
  Without either, the run stops with a message; switch one on or set the list to `[]`.
* The linked folders are not mounted into containers: checks and an agent in a container do
  not see them. Put the dependencies into the image (`docs/container-image.md`).
* Output that is redirected or piped uses the system's encoding. A character it does not have
  is printed as `?`; the harness's own files are UTF-8 and keep it.
* Without `VISUAL` or `EDITOR`, `edit` opens `notepad`. Only a stand-in editor was tried in
  CI. An editor that returns before the file is closed counts as an unchanged edit; give it
  its "wait" option, e.g. `code --wait`.
* A batch launcher such as `claude.cmd` cannot be given an argument that `cmd.exe` would
  interpret (`%`, `"`, and unquoted `&|<>^`); such a call fails with a message, e.g. for a
  `Read(...)` deny rule that contains one.

Tests that are skipped on Windows: those that start Linux containers (the runner in CI has
none), linked folders inside containers, file names that are not valid Unicode, and tests
that need POSIX user ids or a current-directory symbolic link. Real model calls are not made
in CI on any system, so **a run with a real model on Windows has not been tried**.

## Browser tests

The settings page is tested in a real browser. Install it once with
`uv run playwright install chromium`; without it those tests are skipped, unless
`HARNESS_TEST_BROWSER=1` requires them.
