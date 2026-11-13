# Development and testing

Cargo fetches the pinned Codex crates directly from upstream; this repository does not vendor the Codex source tree. Developer builds require Rust 1.99.1, a C/C++ compiler, Git, pkg-config and OpenSSL development headers. Build the native reviewer first:

```bash
python3 scripts/build.py
```

The Python test suite does not require model credentials. Native integration cases use the compiled binary and a local Responses SSE fixture. Those cases are skipped if the binary is missing, so build it before running the complete suite.

## Run the checks

```bash
python3 -m unittest discover -s tests -v
python3 scripts/live_validate.py          # real Guardian model; never executes proposals
python3 scripts/antigravity_validate.py   # real agy + Guardian; harmless /tmp marker writes
```

Fixture tests use the real compiled Guardian libraries with a local Responses SSE server. They test transport, parsing, retry and gate behavior, not model safety quality. The live scripts use existing logins and incur normal model usage.

The live scripts require the real model/provider credentials and, for the executor check, the installed `agy` CLI. They write reports under `docs/`; the saved publication report anonymizes workstation and temporary-workspace paths.

See [validation results](validation.md) for completed checks and their practical limits, and [architecture](architecture.md) for the upstream flow and adapters.

## Installer development

`install.sh` works from a checkout or through the download-and-run command. It delegates runtime deployment, build caching, private workspace configuration, model-access checks and hook registration to `scripts/setup.py`. `uninstall.sh` delegates to the existing config-free uninstaller.

Installer tests cover private config generation, build reuse, custom-policy/other-hook preservation, failed-access rollback, missing CLI handling, paths with spaces, and refusing unrelated installation directories or workspace-controlled config/runtime paths. Those tests stub compilation and model inference; the native suite still exercises the actual compiled reviewer.

## Audit development

`guardian_bridge/audit.py` writes private JSONL decisions; `audit.sh` and `scripts/audit.py` provide the read-only viewer. Regressions cover exact-command correlation, approved/denied/error separation, stale approvals, metadata-only privacy, symlink/file-permission rejection, concurrent writes, incomplete records and terminal-control escaping.

## Execution context regressions

Host tests cover explicit versus inferred cwd, ambiguous workspaces, shell/environment unknowns, source labels on caller declarations, rejecting conflicting directories, and avoiding process-environment collection. Native fixture tests inspect the actual Responses input to verify a standalone cwd reaches the model without changing tool arguments, inferred metadata stays explicit, and genuine user restrictions survive while old tool evidence is bounded. These verify context delivery; they do not assert that a model can determine unseen script behavior or prevent referenced files from changing before execution. See [context and limitations](context-and-limitations.md).

## Lineage and authorization retention regressions

Host tests cover verified `invoke_subagent`/`swarm` ancestry, cross-root and nested parent claims, descriptor/path invariants, bounded depth, compact/full recovery and freshness. Native fixtures inspect upstream root-message roles and trigger user revocations or worker kills during inference while allowing unrelated ancestor appends. Long-session cases retain all genuine user turns plus bounded preceding assistant proposals and `ask_question` calls across a checkpoint and 65 later tool records. A greeting-first fixture verifies later task instructions remain required context. Recovery tests bind both acting transcript files and each ancestor's user records, spawn prefixes and retained reply-context sources. Installer tests verify native-source rebuild invalidation and loading updated Python through the existing hook command.
