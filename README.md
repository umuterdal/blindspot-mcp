# Blindspot MCP

Blindspot is a local, general-purpose context engine for AI coding agents.

It exists for one job:

- help the agent understand a project
- help the agent understand symbols and relationships
- help the agent estimate change impact before editing
- do this across different languages and project layouts

Blindspot is intentionally small. It is not trying to be a deployment system, policy engine, rollout manager, or autonomous edit platform.

## Why

Most agents can edit files, search text, and run commands.
What they usually lack is a compact, reusable understanding layer for:

- project structure
- symbol ownership
- callers and references
- inheritance and composition
- likely blast radius of a change

That is the gap Blindspot fills.

Paid context engines already proved this model is useful. Blindspot is the local and reusable alternative.

## Design Goals

- Small MCP surface
- Works across languages and frameworks
- Gives structured context instead of file dumps
- Helps any agent write better code with fewer blind edits
- Stays useful even when framework-specific intelligence is missing

## Language Coverage

Blindspot keeps one public API and improves the engine underneath it.

- Strong support (full receiver/call-chain and return-type analysis, tree-sitter or syntax-aware line parsing): Python (including `.pyi`), PHP, JavaScript, TypeScript, Go, Java, C#, Kotlin, Ruby, Rust, C / C++, Objective-C, Dart / Flutter, Zig
- Framework/template support: Vue/Svelte SFCs (`<script>` blocks), Laravel Blade templates, Django/Rails/Next.js/Express/React Native/Node.js project-structure detection
- Additional support (syntax-aware extraction): Swift, Scala, Lua, Haskell, shell, plus plain-text/config files

What the engine resolves beyond plain symbol lookup:

- cross-file receiver typing: constructors, parameter types, generic bounds, casts, field/property chains, `attr_reader`/ivars, record fields
- return-type chains: factory methods, lambdas/streams/optional chains, deferred `__chain__` resolution through stored signatures
- collection callbacks and iteration: `forEach`/`map`/`filter`/`stream` element types, chained calls, closures, blocks, comprehensions
- language-specific constructs: Go channels/interfaces/struct fields, Kotlin extensions, Swift typealiases/enums, Scala generics, Rust stdlib iterators, JSDoc `@returns`

The contract does not change per language. `get_context(...)` stays the same; only the quality of the internal enrichment improves.

## How Retrieval Works

- **Deep index**: SQLite database with symbols, files, imports, call refs, pending calls, co-change pairs and a BM25 search index. Stored under the system temp dir by default (override with `--indexer-path`).
- **BM25 symbol search**: pure-Python inverted index over symbol name, signature, docstring and file path. Used for `get_context(query=...)` when you describe code in free text instead of giving a file/symbol. The chosen target/symbol/owner and runner-up candidates come back under `query_resolution`.
- **Optional embeddings**: with `fastembed` installed and `BLINDSPOT_ENABLE_EMBEDDINGS=1` (model override: `BLINDSPOT_EMBEDDING_MODEL`, default `BAAI/bge-small-en-v1.5`), a dense-vector index is blended with BM25 via Reciprocal Rank Fusion. Off by default so the baseline install stays dependency-free.
- **Git co-change signal**: the last 500 commits (commits touching more than 30 files are skipped) surface "files that historically move together" alongside the static call graph as an extra risk signal.
- **Text fallback**: `search_code` prefers `ugrep` → `ripgrep` → `ag` → `grep` → built-in Python search, whichever is installed. Supports literal (default), regex (opt-in), glob filtering, word-boundary "fuzzy" matching (mutually exclusive with regex) and pagination.

## Core Tools

Blindspot now exposes only the core context-engine surface:

- `set_project_path`: call once to bind Blindspot to the repo
- `get_project_snapshot`: one-shot repo overview at session start
- `get_context`: main entrypoint for file, symbol, relationship, and impact context
- `get_symbol_body`: exact symbol metadata or bounded source excerpt
- `get_edit_region`: small numbered excerpt around a symbol or line range
- `search_code`: fallback text search when structured context is not enough
- `find_files`: locate candidate files before drilling into one with `get_context`
- `refresh_index`: rebuild both the shallow file index and the deep symbol index if discovery or symbols get stale
- `build_deep_index`: rebuild the deep symbol index for richer relationship analysis

Tools are annotated for clients: read-only tools (`search_code`, `find_files`, `get_context`, `get_symbol_body`, `get_edit_region`, `get_project_snapshot`) are marked `readOnlyHint`, while `set_project_path`, `refresh_index`, and `build_deep_index` are marked as index/lifecycle writes.

## Server Options

```bash
blindspot-mcp --project-path /path/to/repo    # initial project
blindspot-mcp --transport stdio|sse|streamable-http   # transport (default: stdio)
blindspot-mcp --host 127.0.0.1 --port 8000    # SSE/HTTP bind host and port
blindspot-mcp --mount-path /mcp               # SSE mount path
blindspot-mcp --tool-prefix my_               # prefix all tool names
blindspot-mcp --indexer-path /custom/index    # store indexes outside /tmp
```

- Large tool responses are compacted; the full payload is written under `<project>/.blindspot/output/` and the response points to it (and can be read back with `get_context(target="<detail_file>")`).
- Stale indexes are detected via file mtimes (including `focus_files`) and reported through `confidence`, `confidence_details`, and `missing_context` (e.g. `stale_index`, `deep_index`, `ambiguous_symbol:<name>`).
- Multi-project clients can send a `Mcp-Project-Path` header to scope a request to a different project without rebinding the server.
- Set `BLINDSPOT_DEBUG=1` for debug logging.

## Main Workflow

1. Call `set_project_path(...)`
2. Call `get_project_snapshot()` once at the start of a session
3. Before any important edit, call `get_context(target=..., intent="before_edit", symbol=...)`
4. If exact source is needed, call `get_symbol_body(...)` or `get_edit_region(...)`
5. If the returned context is still insufficient, use `search_code(...)`

## Tool Selection Rule

Agents should default to `get_context`.

- Use `get_project_snapshot` for orientation
- use `get_context` for understanding and edit planning
- use `get_symbol_body` for one symbol
- use `get_edit_region` for a tight excerpt
- use `find_files` to locate candidates
- use `search_code` only as fallback
- use index rebuild tools only when index data is missing or stale

## The Main Idea

The agent should not decide between 40 different analysis tools.

Instead, it should call one entrypoint and receive a normalized context envelope:

- `project`
- `target`
- `overview`
- `file_context`
- `symbol_context`
- `relationship_context`
- `relationship_buckets` (`certain` / `probable` / `inferred`)
- `impact_context`
- `direct_callers`
- `indirect_dependents`
- `blast_radius`
- `risk_reasons`
- `safe_edit_hints`
- `related_files`
- `related_file_reasons`
- `missing_context`
- `confidence`
- `confidence_details`
- `edit_plan`
- `suggested_next_steps`
- `query_resolution` (only when `query=` was used)

That is what `get_context(...)` returns.

## Supported Intents

`get_context(...)` supports these intents:

- `project`
- `file`
- `symbol`
- `before_edit`
- `impact`

This keeps the public API small while still covering the main agent workflows.

`get_context(...)` also accepts `change_type`:

- `modify`
- `rename`
- `delete`
- `signature_change`
- `contract_change`

Use a stronger `change_type` when you want Blindspot to plan a coordinated refactor instead of a local edit.

`get_context(...)` also accepts:

- `owner`: enclosing class/struct name to disambiguate same-named methods
- `query`: free-text description (e.g. `"pricing quote total"`) when you do not know the file or symbol; BM25 resolves it to a target/symbol/owner and echoes the inference under `query_resolution`
- `max_related`: cap on related files/callers returned (1–50)
- `include_source`: include or omit a bounded symbol source excerpt

## Configuration

Optional project config in `.blindspot.yaml` / `.blindspot.json` (see `.blindspot.yaml.example`):

- `language`, `framework` (laravel, django, rails, nextjs, express, none)
- `scan_dirs` per category (models, controllers, views, services, routes, ...)
- `exclude_dirs` from indexing
- `anti_patterns` custom rules and `syntax_check` commands

## Install

```bash
pip install blindspot-mcp
```

## Claude Code

Add this to `~/.claude/settings.json`:

```json
{
  "mcpServers": {
    "blindspot": {
      "command": "blindspot-mcp",
      "args": ["--project-path", "/path/to/your/project"]
    }
  }
}
```

## Cursor / VS Code

Add this to `.cursor/mcp.json`:

```json
{
  "mcpServers": {
    "blindspot": {
      "command": "blindspot-mcp",
      "args": ["--project-path", "."]
    }
  }
}
```

## Example

```text
Developer: Change the User status behavior

Agent:
1. get_project_snapshot()
2. get_context(target="app/models/user.py", intent="before_edit", symbol="is_active")
3. get_symbol_body("app/models/user.py", "is_active")
4. edit with full awareness of related files and likely impact
```

When the file is unknown, describe the code instead:

```text
Agent: get_context(query="order total", intent="before_edit")
-> query_resolution picks app/orders.py::OrderService.total_for and returns
   direct_callers, indirect_dependents, related_files and edit_plan
```

## What Blindspot Does Not Try To Be

- a code editor
- a release gate system
- a deployment orchestrator
- a policy approval workflow
- a giant framework tool catalog

Those concerns make the product noisier and make agents choose tools instead of understanding code.

## Local-First

Blindspot runs locally and analyzes the codebase on your machine.

## Current Product Direction

Blindspot should become:

- a stable context layer any AI agent can use
- easy to plug into different editors and agent runtimes
- reliable across Python, PHP, TypeScript, JavaScript, Go, Java, Ruby, Rust, C#, C / C++, Objective-C, Dart, Zig, and mixed repos
- reliable across Dart / Flutter, React Native, Node.js, and mixed monorepos
- useful even in plain projects with no heavy framework detection

The standard for success is simple:

- fewer blind edits
- better relationship awareness
- better change impact awareness
- better code written by the agent

## Development

Run the full unit test suite (1300+ tests):

```bash
.venv/bin/python -m unittest discover -s tests
```

Run the lightweight context evaluation harness (30 fixtures across Python, JS/TS, Go, PHP, Java, Kotlin, C#, Ruby, Rust, C++, Objective-C, Dart, Zig, Swift, Scala, Lua, Haskell, shell, plus a 500-file synthetic repo):

```bash
.venv/bin/python evals/run_context_eval.py
```
