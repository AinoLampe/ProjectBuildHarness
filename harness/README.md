# ai-harness

`harness ui --project <dir>` runs the harness from a local web page: settings,
start and stop, interview, approvals, open questions and progress; see
[docs/settings-ui.md](docs/settings-ui.md).

## Supported systems

Linux and Windows are supported; CI runs the tests on both. macOS is expected to work but is
not tested. All text exchanged with `claude`, Git and Docker is UTF-8, whatever the system
encoding is.

## One run at a time

`harness run`, `harness survey` and a run started in `harness ui` hold a lock on the
project: on Linux and macOS on the project folder itself, on Windows on the file
`.<folder>-harness.lock` beside it. That file says who holds the lock. A second one is
refused. The operating system releases the lock when its process ends, also after a crash, so nothing
has to be cleaned up; the file itself can stay. The UI's run is a process of its own. It
stops, with everything it started, when you stop it or when `harness ui` ends. On Linux
also processes that detached themselves are found; on Windows and macOS see the limits of
stopping a command.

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

## Interrupted interviews

The interview of the concept stage saves every model result and every answer in
`spec/interview.json`. A run that stops before the concept is written continues
there: nothing you answered is asked again, and no finished model call is paid
for twice. Questions you had not answered yet are asked again unchanged.

The saved interview is used only for the same inputs (requirements,
instructions, draft concept, project state, prompt version, number of rounds,
phasing). Otherwise it is moved to `spec/.invalidated/` and the interview starts
again, as it does after `--from concept`, a rejected concept or a new increment.

With `--answers-file`, entry *n* of the file answers the *n*-th round of the
interview. A resumed interview skips the entries of the rounds it had saved, so
the same command can be run again. Do not remove entries from the file.
