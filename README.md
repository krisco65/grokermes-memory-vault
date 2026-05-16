# Grokermes Memory Vault

Local source-preserving long-term memory for [Hermes Agent](https://github.com/NousResearch/hermes-agent).

Hermes built-in memory is intentionally small. That is fine for compact preferences, but it fails when a user expects an agent to remember large documents, Discord attachments, project history, research notes, coaching records, roleplay lore, or business context.

Grokermes Memory Vault gives Hermes a profile-scoped local vault:

- raw sources are copied intact;
- chunks are indexed with SQLite FTS5;
- relevant snippets are recalled before each turn;
- daily logs preserve ongoing conversation context;
- doctor checks verify that sources still exist and match their checksums;
- the agent gets a `memory_vault` tool for source-grounded recall.

The design rule is simple:

> Raw sources are sacred. Summaries are replaceable. Every durable memory should point back to evidence.

## What It Solves

Common failure mode:

1. User uploads a large document.
2. Agent says "I saved it to memory."
3. Built-in memory only stores a tiny summary or pointer.
4. Later, the agent asks the user to repeat information that was already in the document.

Grokermes Memory Vault makes this visible and fixable by storing the document as a source, indexing it, and giving the agent a retrieval tool.

## Install

From a cloned repo:

```bash
./scripts/install.sh --profile myprofile
```

Manual install:

```bash
mkdir -p ~/.hermes/profiles/myprofile/plugins
cp -R grokermes-memory-vault ~/.hermes/profiles/myprofile/plugins/grokermes-memory-vault
hermes -p myprofile config set memory.provider grokermes-memory-vault
```

Restart your gateway after installing:

```bash
hermes -p myprofile gateway run --replace
```

For launchd/systemd setups, restart however you normally run your Hermes gateway service.

## Recommended Discord Prompt

Add a channel prompt telling the agent when to use the vault:

```yaml
discord:
  channel_prompts:
    "YOUR_CHANNEL_ID": |
      Before asking the user to repeat information that may exist in uploaded files,
      project docs, daily notes, or prior long-running work, search Grokermes Memory
      Vault and session_search first. Raw vault sources are authoritative; summaries
      are convenience views.
```

## Tool

The provider exposes one Hermes tool: `memory_vault`.

Actions:

- `ingest`: copy and index a local text/Markdown/JSON/YAML/CSV-style file or text blob.
- `search`: FTS5 search across vault chunks.
- `read`: read a full source or a specific chunk.
- `append`: append a dated operator note to the daily log, then index it.
- `list`: list recent sources.
- `doctor`: verify database counts and source-file checksums.
- `pin`: add a compact pointer to Hermes built-in `MEMORY.md`.

Example agent tool intent:

```text
Use memory_vault(action="ingest", source_path="/path/to/project-brief.md", tags="project,onboarding")
```

## Vault Layout

By default, the vault lives at:

```text
$HERMES_HOME/memory-vault/
  README.md
  index.md
  sources/
  daily/
  summaries/
  facts/
  state/
  archive/
  vault.db
```

All storage is profile-scoped. A `myprofile` profile gets its own vault; another profile gets a different vault.

## Config

In `config.yaml`:

```yaml
memory:
  provider: grokermes-memory-vault

plugins:
  grokermes-memory-vault:
    vault_dir: memory-vault
    auto_log_turns: true
    prefetch_limit: 5
```

No API keys are required.

## Safety

The plugin refuses to ingest paths that look like secrets, credentials, auth stores, tokens, keys, or `.env` files.

It also rejects large files over 5 MB and non-text binary files.

Still: this is a local agent memory tool. Do not point it at private credentials, token stores, browser profiles, or anything you would not want your agent to later quote back.

## Status

Early alpha. Built from a real Hermes + Grok Discord memory failure where a bot claimed it saved a full document but only wrote a tiny stub.

Good next features:

- import/export commands;
- source-to-summary reconciliation;
- optional embeddings via `sqlite-vec`;
- Obsidian vault mode;
- Hindsight/Mem0 bridge;
- Discord attachment auto-ingest helpers.
