# Kiri

A personal agent that actually works. It runs on your hardware - sandboxed or otherwise and prefers to use whatever the machine already has.

To do this, Kiri does not provide any integrations. Its primary tool is the shell — your CLIs, your scripts, whatever is on your PATH and/or any MCP servers of your choice.

## Features

- **Web search and fetch**, powered by Exa. Requires API Key.
- **Scheduling** Recurring and one-time jobs, and watches, in your `timezone`. A watch is "tell me when X": Kiri writes X as a shell check that runs on an interval with no model call, and she is woken once, when it passes. A watch that breaks or runs out tells you so. A job that fires late (Kiri was down) says so. What a job sends you is folded into the conversation, so you can reply to it.
- **Events** Drop a `.md` file in `~/.kiri/events` and Kiri runs it once, like a job firing now. Write it elsewhere and `mv` it in, or a half-written file gets read.
- **Tasks** Kiri hands work to sub-agents with `task`: waited ones run side by side and answer back into the turn, background ones message you when done. Send `/bg <prompt>` to start one yourself.
- **Files** Attach any file in the DM and it lands in `~/.kiri/inbox/<message-id>/` for the shell. Images Kiri can view (JPEG, PNG, GIF, WebP, up to 10 MB encoded) go straight to the model; any other image, such as a HEIC photo, lands in the inbox like any other file. Kiri sends files back with `send_file`.
- **Voice messages**, transcribed on-device with faster-whisper: Install with `uv sync --extra stt`.
- **Memory** Kiri conversations are rolling, similar to one long Claude Code session. Messages from the past are automatically summarized, and Kiri can read the originals back with `history`. Send `/new` to start a fresh conversation. Long-term memory is separate: plain files in `~/.kiri/memory` that Kiri writes and reads itself — greppable, editable, no schema.
- **Followups** While Kiri is working on a task, any messages you send will trigger a follow up - not interrupt her. Editing a message counts as one too. Commands stay commands mid-turn: `/bg` starts right away, and `/new`, `/retry`, or a skill waits its turn. To stop Kiri just say `stop` (or `/stop`); with nothing else running, it ends her background runs instead. If a turn errors or Kiri dies mid-turn, send `/retry` to pick up from the last checkpoint.
- **Slash commands** On Discord, `/stop`, `/new`, `/retry`, `/bg`, and `/skill` (pick the skill by name) appear in the `/` picker of Kiri's DM and run the same as the typed command. The picker does not echo the command into the chat; Kiri's own reply (`stopped.`, `fresh session.`) is the confirmation. Typed as plain text, the first four work the same, and a skill is `/<name>`.
- **Latency** `kiri usage` shows p50/p95 for every model call, tool, turn, and transcription over the last 7 days.
- **Questions** When a call is yours to make, Kiri asks mid-task instead of guessing, and writes the likely answers out for you so you tap rather than type. Something else is always an option. Each transport renders it natively — a Discord picker, or a numbered list in the terminal.
- **Model portability** Use any Anthropic, OpenRouter, or any OpenAI-compatible endpoint.
- **MCP** Drop a standard server config at `~/.kiri/mcp.json`
  (`mcp.example.json` shows the shape). A server that fails to start is skipped, and Kiri DMs you why.
- **Skills** Procedures Kiri reads before doing the thing they cover, so she isn't rediscovering your CLI's flags — or repeating the mistake that cost you an evening — every session. A few ship with Kiri; write your own as one `<name>/SKILL.md` in `~/.kiri/skills`. Only the one-line description stays in context; the body is read on demand. Invoke one yourself with `/<name>`.
- **Plugins** When no MCP server exists that you'd trust, write the tool yourself: a module in `src/kiri/tools/`. OAuth is shared plumbing (`kiri auth login <plugin>`), not something each plugin reinvents.

## Setup

```sh
cp kiri.example.toml kiri.toml
uv sync
uv run kiri
```

Three things are required: a provider api key, a Discord bot token, and your Discord user id as `owner_id`. Every key is documented in `kiri.example.toml`.

For the bot: create one in the [Discord developer portal](https://discord.com/developers/applications), you will need the **Message Content Intent**.

To talk to Kiri over **iMessage** instead, set `[transport] name = "photon"` and fill `[transport.photon]` with a Photon project id/secret and your `owner_handle` (see `kiri.example.toml`). `name = "discord,photon"` runs both surfaces from one process — one brain and memory, but each surface keeps its own conversation; ask Kiri to jot state to memory on one side and pick it up on the other. The gRPC stubs under `src/kiri/transports/photon/v1/` are generated from the vendored `proto/`; regenerate them with `uv run python -m kiri.transports.photon.generate` (needs the `grpcio-tools` dev dependency) after updating the protos.

Scheduled jobs only fire while Kiri is running, so recommended to use systemd (or Docker!) I've provided a systemd service at `deploy/kiri.service` and a `Dockerfile` — add the CLIs you want Kiri to have to its apt-get layer.

## Extending Kiri

Kiri ships no app integrations, so "how do I add one" is the first question anyone asks. The answer depends on **who the capability is for**, and it is not a matter of taste:

| Who is it for? | What you write |
|---|---|
| Every Kiri owner, and a good MCP server exists | an entry in `mcp.json` |
| Every Kiri owner, and none exists you'd trust | a plugin (`src/kiri/tools/`) |
| Kiri's own harness (jobs, sessions, routing) | a plugin |
| You alone (your accounts, your commute) | a program on your `PATH` — the shell already drives it |
| People and agents beyond Kiri | an MCP server, then consume it |

A tool's schema rides in *every* request Kiri ever makes, whether or not it's used — so the bar for a first-party tool is "the median owner wants this," not "I want this." Knowing *how* to use something Kiri can already reach isn't a tool at all; that's a skill. `CLAUDE.md` has the reasoning behind each of these.

### Writing a plugin

A module under `src/kiri/tools/`, exporting a `SCHEMA` and an `async run(args)` that returns a string — then one `registry.add(...)` line in `tools/registry.py`. MCP tools are wrapped into the same shape, so the registry can't tell them apart. `tools/web.py` is a complete example in 75 lines.

A plugin needing the session, the channel, or the jobs DB takes them at build time instead: export a `build(...)` returning the runner, and bind it in `registry.py` where those are in scope. `tools/ask.py` and `scheduling/tool.py` both do this.

The `description` is a prompt, not a docstring: it is the only thing Kiri uses to decide whether to call you. Return a string even on failure (`"error: ..."`) — a plugin that raises kills the turn, one that returns an error lets the model read it and adapt.

If it needs OAuth, construct an `oauth.OAuth` at module scope and `kiri auth login <name>` picks it up; tokens land in `credentials.json` with everything else. Never hand-roll a token flow in a plugin, and never wrap a capability in MCP just to reach the auth code that already exists — if the rail doesn't cover your service's flow, widen the rail.

### Writing a skill

One `<name>/SKILL.md` in `~/.kiri/skills`, with `name` and `description` in the frontmatter:

```markdown
---
name: todoist-cli
description: Manage tasks and projects via the `td` CLI. Use when the owner mentions tasks, inbox, today, upcoming, projects, labels, or filters.
---

- `td auth token view` prints the token to stdout. Always capture it into a shell
  variable -- invoking it bare leaks the secret into the transcript.
- Don't `curl` an attachment url and read the file: a rejected image pins itself
  in context and breaks the session. Use `td attachment view <url>`.
```

Only the `description` stays in context. The body is read on demand, so it can be as long as it needs to be. Keep each frontmatter field on one line — a wrapped line is rejected at boot rather than silently truncated.

**What belongs in a skill is inversely proportional to how easily Kiri could rediscover it with the shell.** A digest of `--help` earns its place only by saving round-trips. What `--help` will never say — this flag leaks a secret, that fetch kills the session, these two commands both look right and one is wrong — is the actual payload. Write the scars first.

Run `reload` after editing one.

## Development

```sh
uv run pytest -q
uv run ruff check --fix src tests   # lint + sort imports
```
