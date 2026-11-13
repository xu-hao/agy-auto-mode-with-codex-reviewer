# Implementation and upstream trace

Source: [openai/codex at the pinned revision](https://github.com/openai/codex/tree/970111f6cb62cc02fe36a82ea7d71b37a2889c97). Product behavior was checked against [Auto-review documentation](https://developers.openai.com/codex/sandboxing/auto-review); hook integration against [Antigravity hooks](https://antigravity.google/docs/hooks/).

## Source borrowing

The separate `native` Cargo workspace uses Codex crates directly as Git dependencies pinned to that commit. The Guardian reviewer and context crates are not published on crates.io (both registry API lookups returned 404 when checked on 2026-10-25), so Cargo fetches the upstream repository into its normal cache and builds the selected libraries from source. There is no copied Codex source tree in this repository and no Codex fork or reviewer patch.

`native/Cargo.lock` pins the complete dependency graph. `upstream.lock.json` records the Codex revision, and `scripts/build.py` checks every direct Codex crate against that pin before invoking a locked Cargo build. A first build needs network access to fetch dependencies; subsequent builds can reuse Cargo's cache. The adapter does not build Codex's CLI or terminal UI.

Codex's normal third-party dependencies are still resolved by Cargo. The adapter retains the two pinned OpenAI websocket fork overrides used by upstream, which supply its websocket features; these are Cargo dependencies, not copied source files. All other third-party registry versions were retained when moving from the original source snapshot to Git dependencies.

### Why the upstream notice mentions Ratatui

Codex itself contains a terminal implementation derived from Ratatui in `codex-rs/tui/src/custom_terminal.rs`. Its source header and the upstream NOTICE carry that attribution. `UPSTREAM_NOTICE` preserves Codex's notice, including that entry. The adapter's resolved dependency graph contains neither `ratatui` nor `codex-tui`.

The initial implementation copied the entire Codex snapshot, which unnecessarily brought in terminal UI source. That snapshot has been replaced by the pinned crate dependencies. The original 146 inspected Guardian/prompt files were byte-for-byte identical to the corresponding files fetched by Cargo at the same commit.

All four requested paths exist at the pin:

| Upstream component | Shipping responsibility | Bridge reuse |
| --- | --- | --- |
| `codex-rs/ext/guardian-reviewer` | Review orchestration, model selection, result contract/parser, retry/deadline, completion/reporting, reviewer session lifecycle | Calls `select_review_model`, `guardian_output_schema`, `guardian_output_contract_prompt`, `parse_guardian_assessment`, `run_with_retry`, `ReviewDeadline`, `MAX_REVIEW_ATTEMPTS` directly |
| `codex-rs/guardian-context` | Evidence sections, source attribution, transcript selection/rendering, budget admission, exact action framing | Calls synchronous `ContextProfile`, `default_registry().prepare`, `compose`, `enforce_budget`, `effective_input_token_limit`, and `into_messages`; supplies `PlannedAction` and `PermissionContext` |
| `codex-rs/core/src/guardian` | Codex session/runtime adapter, action validation, capture/freshness, configuration, model client, inherited environment and reviewer lifecycle | Inspected as reference; no dependency on core or simulated main agent |
| `codex-rs/prompts/templates/guardian` | Default tenant policy, policy template, async classifier and REPL policy | Uses upstream model-message resolution and `GuardianPolicyInstructions`; does not use the async classifier as the blocking verdict |
| `codex-rs/model-provider`, `models-manager`, `login`, `codex-api`, `http-client` | Supported provider routing/catalog/authentication and Responses streaming | Reused directly for inference; no token-scraping transport |

## Shipping review flow

1. `core/src/guardian/runtime.rs` captures the immutable action and its issuing environment. `ReviewAction::validate` rejects missing/unavailable action environments. Approval routing selects the synchronous reviewer when required; routine sandbox-permitted actions normally do not invoke it.
2. `core/src/guardian/reviewer_config.rs::resolve_review_model` obtains the provider’s preferred review model and current available model presets. `ext/guardian-reviewer/src/model.rs::select_review_model` honors parent model metadata’s `auto_review_model_override`, prefers low reasoning effort when supported, and has an upstream parent fallback. `model-provider/src/provider.rs` selects `codex-auto-review` normally and `gpt-5.6-luna` for API-key auth at this pin; specialized providers can use different model IDs.
3. `build_guardian_review_session_config` resolves model-owned auto-review text plus runtime policy configuration. `prompts/src/guardian_instructions.rs::GuardianPolicyInstructions` combines the template, effective tenant policy, optional extra policy, transcript-format instructions and output contract. Configuration can override tenant policy; managed requirements have precedence in the full product.
4. `core/src/guardian/prompt.rs` collects parent history, verified user answers/root instructions, the exact approval request, permission denials and optional REPL evidence. `guardian-context` keeps roles and provenance, applies synchronous retention and framing, and bounds the full request without truncating the proposed action. Input-budget recovery in core can compact/restart the runtime context.
5. `core/src/guardian/review_session_setup.rs` and `review_session.rs` capture/reuse a reviewer session with the parent’s relevant state. The reviewer receives read-only permissions, no approval escalation, and a limited tool policy from `ext/guardian-reviewer/src/settings.rs`. It may gather read-only evidence before its structured final answer.
6. `ext/guardian-reviewer/src/execution.rs`, core’s reviewer runtime and model client run the selected model. The inference response is parsed through `assessment.rs`; the output schema accepts `allow` or `deny`. Upstream deliberately tolerates surrounding prose and supplies defaults for omitted risk/authorization/rationale fields. This bridge calls that same parser unchanged.
7. `retry.rs` applies up to three attempts within the shared deadline. Parse failures and selected transient service errors are retryable. Explicit model denials, auth/model-not-found errors, cancellations and deadline expiry are not converted to approvals. `completion.rs` distinguishes an assessment from a review failure, maps outcomes to decisions, and generates reporting/feedback. Full Codex also tracks repeated denials and offers narrow user overrides.

## Review-only host

The bridge supplies evidence the upstream libraries need without creating a main Codex thread or submitting the proposal to an execution API:

```mermaid
sequenceDiagram
    participant A as Antigravity
    participant H as Python hook adapter
    participant G as Native Guardian host
    participant M as Selected model provider
    A->>H: PreToolUse: exact toolCall + host metadata
    H->>H: Verify transcript, subagent lineage and policy; bind request
    H->>G: JSON request + operator backend configuration
    G->>G: Upstream policy/context/schema/model/retry
    G->>M: Responses inference, tools=[], tool_choice=none
    M-->>G: Structured assessment
    G-->>H: Bound verdict, executed=false
    H->>H: Recheck acting transcript, ancestor authorization, descriptors and policy
    H-->>A: auto_approve or deny
    A->>A: Execute only if permitted
```

`native/src/main.rs` is the new host entry point. It supplies upstream `ResponseItem` evidence, original authorization, immutable planned action, synchronous JSON transcript profile, permission context and request budget. It uses the selected model’s catalog policy messages with bundled fallbacks, keeping the original policy template and output contract. Operator permissions and execution metadata are included explicitly; optional caller evidence is explicitly untrusted and retained as complete input.

The fixed developer context always renders the request's separate `cwd` alongside environment metadata and its source labels. A hook-provided `Cwd` is labelled explicit; a fallback workspace is labelled inferred. The hook's shell/options/variables remain unknown instead of assuming Bash or copying the bridge's process environment. Public CLI metadata is labelled caller-supplied and unverified; conflicting cwd declarations are rejected. These fields are budgeted outside transcript retention, and observations explicitly state that the bridge did not inspect or freeze referenced files. See [review context and remaining limitations](context-and-limitations.md) for examples and follow-up work.

The native host uses upstream authentication/provider/client code and receives Responses events directly. No tool dispatcher exists. Proposed commands are data on stdin and in model input, never process arguments or shell code. Model tool calls are not dispatched. The only subprocess in the Python adapter is the fixed native binary. The optional live Antigravity test separately invokes `agy` to prove the executor-side behavior.

The native entry point accepts NDJSON envelopes with `mode` (`doctor`, `prepare`, `review`), `config` and `request`. It can process repeated lines, though the public CLI uses a fresh process per action to avoid cross-session state or verdict reuse. Stdout contains JSON only. The internal native interface trusts its host; use the public Python interface for transcript validation and Antigravity enforcement.

Rerunning `./install.sh` copies the updated bridge into the existing runtime (normally `~/.local/share/antigravity-guardian`). The installer's build fingerprint includes `native/src`, so this change rebuilds `guardian-review`. The existing hook command keeps the same runtime/config paths; the next `PreToolUse` subprocess loads the updated Python and native code without restarting `agy`. A review already in flight continues using the code it loaded. The installer regression verifies rebuild invalidation and starts the same hook command before and after an in-place upgrade; its compiler/model calls are stubbed.

## Authorization and binding

The public request names the Antigravity session and transcript path. The configured app-data root pins the canonical conversation log (`transcript.jsonl` from the docs or `transcript_full.jsonl` observed in CLI 1.4.7); workspace paths in action arguments cannot choose an alternative transcript. The loader rejects symlinks, shared-writable/user-mismatched paths, incomplete JSON records, unresolvable authorization and known-truncated authorization without complete evidence. JSON duplicate fields and non-finite values are rejected.

For the observed Antigravity transcript format, `type=USER_INPUT`, `source=USER_EXPLICIT`, `status=DONE` is a genuine user message. Other sources cannot authorize actions. Planner records remain assistant evidence; generic model/tool results remain tool evidence with their original `type`, `source`, timestamp, step and log position attached. Nested text that says `user:` or contains `userMessage` never becomes a user record. No hidden reasoning is collected.

### Subagent and swarm authorization

An `invoke_subagent` child or `swarm` worker normally has only host-generated system messages and model/tool records. When its own log contains no explicit user input, the bridge searches every configured `<app_data_root>/brain/*/.system_generated/subagents/<child_uuid>.json` for a parent claim. It checks every directory from the app-data root with `lstat()` and reads descriptors through `trusted_file()`: directories and files must be user-owned, non-symlink and protected against group/other writes. Missing app-data roots are skipped. Each hop requires exactly one parent, a matching canonical lowercase `conversationId`, `SUBAGENT_STATE_ALIVE`, and a non-negative integer `spawnStepIndex` identifying exactly one parent log record. Boolean step indexes, duplicate parent claims, cycles and chains beyond eight hops fail closed.

The walk stops at the first ancestor with genuine explicit user input. This handles nested invocations and swarm members registered under their coordinator, including workers added by other workers. Ancestors use their canonical compact log, or the full log when the compact log is absent. Truncated explicit user input in a compact ancestor log requires the sibling `transcript_full.jsonl`; missing, still-truncated or inconsistent user evidence is rejected. Both user projections are bound when full-log recovery is needed.

The initial user input in that verified root supplies `original_user_request`. All genuine ancestor user records, including restrictions and revocations recorded after spawning, enter `request.root_conversation` as user evidence, together with bounded preceding assistant context as described below. At most 16 KiB of the spawning `MODEL`/`PLANNER_RESPONSE` record per hop supplies assistant delegation context. Messages follow recorded order within each ancestor, with ancestor blocks ordered from root to immediate parent; provenance identifies each session and step, and no global delivery order is asserted. The native host maps these entries to upstream `GuardianRootMessage::User` and `Assistant`, preceded by `RetainedContextScope`, and passes them to `SectionInput.root_conversation`. Upstream role labeling prevents embedded `user:` lines in assistant content from becoming user authorization. Model briefs and swarm-board claims cannot supply the original request or user entries. Root authorization is required context: an input that cannot fit it fails before inference.

The child's own records remain in `request.history`, with their existing assistant/tool roles and transcript provenance. `request.environment.lineage` carries a host-descriptor provenance label, root session, ordered session chain, descriptor type/role/spawn step, canonical source paths and freshness digests. Caller claims cannot replace this metadata or root authorization.

### Long sessions, short replies and compaction

The pinned synchronous Guardian profile retains all user messages but only the most recent 40 eligible non-user entries within its token limits. At this revision, marking an assistant message `final_answer` does not protect it from synchronous eviction. The bridge therefore builds a separate retained projection in `root_conversation` for ordinary root sessions as well as verified ancestors. It preserves every genuine user turn and, within each interval between user turns, the last completed `MODEL`/`PLANNER_RESPONSE` with content or tool calls before the next user input. This includes `ask_question` calls. Each preceding assistant context is capped at 16 KiB; truncation adds upstream `IncompleteAssistantContext` and an explicit scope warning. Generic tool results and SYSTEM summaries cannot become preceding assistant context.

These entries are recorded conversational context, not host-verified question/answer pairs. Assistant text stays untrusted. A user saying “approve” does not automatically authorize every part of a model proposal; the reviewer must apply its scope and all later restrictions. The projection stays outside the recent-history window and is required within the whole-request budget. `original_user_request` remains the initial genuine turn for provenance, even if it was “hi”; all later genuine task instructions and replies are reserved in the projection. If required input cannot fit, preparation fails before inference.

`SYSTEM`/`CHECKPOINT` records are explicitly labeled untrusted host compaction summaries and kept as tool evidence. They never replace pre-compaction user records or create authorization. Both the acting session and ancestors recover from the sibling `transcript_full.jsonl` when compact records have `truncated_fields`. Recovery verifies matching genuine user sequences and complete non-truncated user text; stale/inconsistent full logs cannot hide new restrictions. Missing full logs still block truncated user authorization. Non-user evidence may remain explicitly incomplete when no full log exists.

The host constructs:

- unique request ID and session ID;
- exact tool name and arguments, without shell parsing or rewriting;
- cwd and relevant execution metadata;
- original trusted user request and source-attributed history;
- operator-supplied permission/policy context;
- additional untrusted evidence;
- binding hash over the complete normalized request, authorization snapshot and operator config digest.

The response must match both request ID and binding. Approval also requires a completed upstream allow assessment and `executed=false`. The adapter re-resolves lineage and re-reads transcripts and config before returning approval. The acting session retains exact full-file SHA-256 checks on the supplied transcript and every recovery source. Each ancestor hop binds the entire descriptor, every completed explicit user record, the transcript prefix through its spawn step in each source, and the full source records selected for retained user/reply context. Killing a worker, changing retained assistant context or delegation history, or adding/editing/removing a user instruction invalidates the verdict. Unrelated ancestor MODEL/SYSTEM appends after the spawn step do not invalidate it. Host reads retry concurrent growth on the same open file up to three attempts, within the byte limit; rewrites, shrinkage and exhausted retries fail closed. No verdict cache or transferable approval token is used. Request IDs should be unique; repeated submission always incurs a new review and creates no replay grant.

The installer enables a private per-workspace `audit_path`. With `audit_details: true`, records include exact terminal commands, cwd, session/request correlation and reviewer reasons alongside model/outcome/risk metadata. Metadata-only logging remains available; transcripts and complete non-terminal tool arguments are not copied. Writes use a file lock to preserve complete JSONL records across concurrent reviews. Bridge failures are recorded as errors, and an unwritable configured audit destination blocks approval. These are decision records, not execution receipts. See [auditing](auditing.md). Installation merges a named hook into the workspace configuration; `uninstall --workspace` removes only that hook and does not require backend credentials or the operator config. The hook response uses exactly the Antigravity schema. Valid model denials and review failures both gate execution, but reasons distinguish them. Errors always produce valid deny JSON and exit 0 for the hook; other CLI commands return a nonzero status on failure.

This assumes host logs and operator configuration are protected by the actual execution environment. User ownership and a canonical path are not cryptographic proof against an unrestricted process with the same identity. Agent-generated actions must not be allowed to rewrite these files. Antigravity’s own sandbox remains responsible for execution isolation and resource rules.

## Deliberate runtime differences

This implementation does not claim shipping-product equivalence. It has no read-only investigation tools; an action needing absent file contents can be denied conservatively. It does not import a Codex parent checkpoint, retained developer state, managed requirements, plugin descriptions, user override markers or enterprise config automatically. It does not implement async risk scoring, cached approvals, reviewer pooling, product telemetry, history compaction or Codex’s per-turn denial circuit breaker. Each pending Antigravity action is reviewed, including those that Codex would normally run without review inside its sandbox.

Directory provenance, missing execution state, script inspection, bounded evidence and the interval between review and execution are covered in [the context and limitations guide](context-and-limitations.md). The action binding does not lock referenced filesystem contents or executor state.

The adapter requires explicit operator model selection when an unavailable preferred model would otherwise trigger a different parent fallback. It reports the requested reviewer model, preferred model, catalog availability and explicit override. `server_model` is reported when the upstream transport exposes that header; absence does not prove an underlying model snapshot. Live success proves this account can perform review inference at the time tested, not universal model availability or an unchanged product rollout.

Antigravity hook crashes/timeouts outside the adapter are controlled by the host. The adapter’s own deadline precedes the installed hook timeout, and normal failures return deny. The actual CLI validation checks observable gating; no claim is made that all Antigravity versions enforce every abnormal hook failure identically. Inspect other installed hooks: argument-overwriting hooks after this gate can invalidate what was reviewed. Avoid later argument mutation, or move this gate last in the effective hook order.
