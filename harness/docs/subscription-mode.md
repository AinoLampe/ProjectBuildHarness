# Running the harness on a Claude subscription

By default (`runtime.backend: api`) the text stages (requirements, concept,
guidelines, tickets) call the Anthropic API with `ANTHROPIC_API_KEY` and the USD
budget is enforced. With `runtime.backend: claude_subscription` **every** stage —
text stages, survey, implementer and reviewer — runs through the `claude` CLI
on your Claude subscription login. The pipeline, stages and prompts are
identical; only the transport and the billing change.

## Set up from scratch

1. **Install Claude Code** and make sure `claude --version` works (version 2 or newer).
2. **Log in with your subscription**: run `claude login` and choose the
   subscription (Claude.ai) account. Check with `claude auth status` — it must
   show `"loggedIn": true`.
3. **Do not rely on an API key.** The harness removes `ANTHROPIC_API_KEY` (and
   `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL`, the Bedrock/Vertex/Foundry
   switches) from the environment of every `claude` subprocess, because an API key
   would otherwise take precedence over the login and be billed.
4. **Switch the config** — copy `examples/harness.config.subscription.yaml` or add to
   your `harness.config.yaml`:

   ```yaml
   runtime:
     backend: claude_subscription
   models:
     concept: { model: opus }      # no `provider` needed; aliases or full IDs
     ...
   ```

   A name without a version (`opus`, `sonnet`, `haiku`) is passed to Claude Code
   as it is, which uses its current model of that family, so it can change when
   Claude Code or your subscription does. The API does not take these names:
   with `runtime.backend: api` give the full name, for example
   `claude-sonnet-5-6`.

   Per-stage models (`models.<stage>.model`, including the `survey` → review and
   `requirements` → concept fallbacks) behave exactly as in api mode.
5. **Run** `harness run --project <dir>`. At start the harness runs a *preflight*
   (`claude` installed, version supported, logged in with a subscription) and aborts
   with an instruction if something is missing. `harness status` shows the backend.

### Agent in a container (`sandbox.agent_in_container: true`)

A container cannot use your interactive login. Create a long-lived token once:

```
claude setup-token
export CLAUDE_CODE_OAUTH_TOKEN=<the printed token>
```

In subscription mode `sandbox.agent_env_passthrough` defaults to
`[CLAUDE_CODE_OAUTH_TOKEN]`; the container is started with `-e CLAUDE_CODE_OAUTH_TOKEN`
(the *name* only — the value never appears in argv or logs). Listing
an API credential (e.g. `ANTHROPIC_API_KEY`) there explicitly is a config error in this mode. The preflight fails if the
variable is not set on the host.

Limitations: the scrubbing covers the process environment. An `apiKeyHelper` or `env`
block in your own `~/.claude/settings.json` can still inject an API key into the
implementer runs (it loads your settings); keep those out of the
settings when using the subscription. The preflight accepts any logged-in,
non-API-key `claude auth status`; it cannot distinguish a subscription from a
Console-billed login, so check that `claude login` used your Claude.ai account.

The chosen backend is journaled as a decision whenever it changes from the previously
recorded one (the implicit default is `api`), and shown by `harness status`.

## Which settings and tools the calls get

| Call | Tools | Settings and MCP servers |
|---|---|---|
| Text stages | none | none |
| Survey, reviewer | `Read`, `Glob`, `Grep` | none: no user, project or local settings, no MCP servers |
| Implementer | `Read`, `Edit`, `Write`, `Bash`, `Glob`, `Grep`, minus the harness's deny list | your user, project and local settings, as `claude` loads them, including CLAUDE.md and MCP servers |

This applies to both backends. The `Read(...)` deny rules of your user and project settings
are still passed to the survey and the reviewer. Because they load no settings, they ignore an `apiKeyHelper`,
`env` block or CLAUDE.md of yours; put what they need into the environment. Settings managed
by your organisation still apply.

## What is different from api mode

| | `api` | `claude_subscription` |
|---|---|---|
| Text stages | Anthropic SDK, `provider: anthropic` | `claude -p`, all tools disabled, empty temp cwd, no settings/CLAUDE.md |
| Model names | must have a USD rate | aliases (`opus`, `sonnet`, `haiku`) or IDs, no rate needed |
| Budget | `max_usd_per_run` enforced, warning at `warn_at_usd` | informational only: tokens and the CLI-reported cost are logged, never refused |
| Limits | API rate limits retried | see below |

`models.<stage>.max_tokens` is passed to the CLI as
`CLAUDE_CODE_MAX_OUTPUT_TOKENS`. Unset means no limit but the model's own maximum, which the
harness passes explicitly because the CLI's default can be lower. A response the CLI reports as cut
off is never accepted as complete.

## Reasoning effort

Each stage can set `models.<stage>.effort` to `low`, `medium`, `high`, `xhigh` or `max`. It is
passed to the CLI as `--effort` (in `api` mode, text stages send it as `output_config.effort`).
Unset sends nothing. A higher effort uses more output tokens, so a text stage with a low
`max_tokens` may stop with the "truncated" error. While an
effort is set, the harness removes `CLAUDE_CODE_EFFORT_LEVEL` from that call's environment,
because it would override the setting. Survey uses the review route and requirements the
concept route, with their effort, unless they have a route of their own.

## Usage limits

A subscription has rate limits and usage windows (for example the 5-hour window):

* **Short rate limits / overload**: retried with exponential backoff (bounded).
* **Usage limit reached** (or retries exhausted): the run **pauses cleanly** — the
  command prints when the limit resets (if the CLI said so), records a decision in the
  journal, and exits with code **6**. Finished stages and tickets stay on disk.
  Run `harness run --project <dir>` again after the reset; the existing resume
  logic continues where it stopped.

## Combining with parallel implementation (PBH-2)

`implementation.parallel_implementation_enabled` works in subscription mode, but all
sessions share one subscription's limits, so more sessions mean hitting a limit sooner.
A limit hit inside a parallel batch lets running sessions finish, then pauses the run
as above; unfinished units are retried on resume, and finished ones that could not
be merged because of the limit are merged then without being implemented again. Start with `max_parallel_sessions: 2`.

## Tests

CI runs the subscription tests without credentials (fake process runners). An opt-in
smoke test talks to a real, logged-in `claude`; it is skipped unless enabled
(`tests/contract/test_claude_code_text_adapter_smoke.py`, enabled with `HARNESS_LIVE_CLAUDE=1`). A text-stage call may take up to 60 minutes; a timeout ends the stage and is not retried.
