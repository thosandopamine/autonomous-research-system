# CapCap Governance, Data Protection & Research Integrity Principles

**Status:** PROPOSED — requires owner review and approval
**Scope:** CapCap, public repository, task queue, Muse/Orchestrator, ChatGPT/Research Agent, connectors, exports, logs, backups and installed copies.
**Enforcement rule:** A documented principle is not implemented until code, tests and runtime evidence enforce it.

## 1. Non-negotiable principles
1. **Task-scoped data only.** Use only data explicitly supplied for the current task or obtained from an authorized, documented source within scope.
2. **No user-memory injection.** Never read, export, infer from, or inject ChatGPT Memory, saved memories, prior conversations, personal context, user profile, browsing history, private files, contacts or personal preferences into a ResearchTask or proposal by default. User-provided material for a specific task must be minimized and screened before public-repo use.
3. **No personal data in public GitHub.** Public Issues, comments, commits, PRs, artifacts and logs must contain no personal data, credentials, account identifiers, private conversation excerpts or traceable user activity.
4. **No fabricated fallback.** If a model, connector, source or verification step is unavailable, return a truthful status. Never replace missing output with mock/sample/demo content unless the user explicitly requests a clearly labeled demo in a separate demo mode.
5. **Evidence before assertion.** Distinguish verified facts, sourced claims, creative proposals, estimates and unknowns. Missing evidence remains missing.
6. **Human ownership.** The user owns the task and final approval. Muse validates; ChatGPT proposes. Neither may silently approve or publish on the user's behalf.
7. **Least privilege and minimum retention.** Collect, transmit, store and retain only what is necessary for the current authorized task.

## 2. Data classification and routing
Classify every input before persistence or dispatch. Classification fails closed when uncertain.

| Class | Examples | Public repo handling |
|---|---|---|
| PUBLIC_GENERIC | Broad topics and generic keywords such as Tết cổ truyền | Allowed after screening |
| PUBLIC_SOURCE | Public URLs, reports and public trend aggregates | Allowed if terms permit and provenance is recorded |
| TASK_DERIVED | Non-personal Series/Episode proposals and analysis | Allowed only after privacy and secret scan |
| PERSONAL_DATA | Names linked to people, emails, phones, handles, profile URLs, precise location, private history | Prohibited |
| SENSITIVE_PERSONAL | Health, financial, political, religious, sexual, biometric or precise geolocation context | Prohibited |
| SECRET | Passwords, API keys, OAuth tokens, cookies, session IDs, private keys, recovery codes | Prohibited |
| HIGH_RISK_KEYWORD | Keyword that identifies or can be linked to a person, private event, account or confidential matter | Do not write to public repo |

## 3. Keyword traceability and public-repository gate
A keyword can itself be personal data or reveal private intent. Before creating a public GitHub task:
1. Normalize for screening without changing the user's meaning.
2. Detect identifiers, contact details, handles, exact addresses, secrets, sensitive or confidential phrasing.
3. Assess linkability: could the keyword, combined with public search, task timing, issue metadata or output, identify a person or reveal private activity?
4. If generic and low-risk, create a task with a cryptographically random task ID. Do not include username, email, installation ID, IP, device ID, chat URL or personal profile.
5. If uncertain or high-risk, do not post the raw keyword publicly. Return PUBLIC_REPO_BLOCKED_KEYWORD_RISK and offer local-only processing or an access-controlled private task store. Never silently replace it with a misleading keyword.
6. Removing a name does not guarantee anonymization. Pseudonymous IDs and timestamps can remain linkable. Avoid user-linked timestamps and stable identifiers.
7. Public task payload contains only random task ID, task type, screened topic, objective, output schema, allowed public sources and minimal version/expiry metadata.
8. Keep any task-to-user mapping local, protected and separate from the public task ID.

Allowed example: Tết cổ truyền as a broad public topic after screening.
Blocked examples: a person's private medical issue, exact home address, personal account handle or confidential personal event.

## 4. Roles and authority boundaries
### User / Owner
- Supplies the keyword and task-specific inputs; decides whether public-repo routing is allowed.
- Reviews proposals and limitations; sole final authority for approving Series, Episodes, Characters, Products, Content, automation and publication.
- May reject, revise or cancel a task.

### Muse / Orchestrator
- Receives keyword in CapCap; classifies data and applies privacy/secret screening before dispatch.
- Creates and tracks the task; validates task ID, schema, provenance, completeness, consistency, safety and privacy.
- Returns proposals and explicit warnings to CapCap.
- Must not invent missing output, silently rewrite evidence or approve on behalf of the user.

### ChatGPT / Research Agent
- Processes only the task envelope and explicitly allowed sources.
- Produces required schema and provenance for factual claims; separates FACT, CREATIVE_PROPOSAL, ESTIMATE and UNKNOWN.
- Does not access or use user Memory, prior chats, personal profile or unrelated context.
- Does not approve its own output; writes only to the designated result location for the matching task ID.
- Reports inability, missing sources and uncertainty honestly.

### Source Connector
- Fetches only sources explicitly enabled and authorized for the task.
- Reports actual access, fetch status, source timestamp, provenance and coverage.
- Login is not proof of permission to access every account resource.

## 5. Research and verification standard
Every result must carry random task ID, schema version, agent status, UTC creation time and result version. It must include structured payload and readable summary.

Factual claims must map to source title, publisher, URL/reference, access date, relevant evidence and limitations. Label claims VERIFIED, PARTIALLY_VERIFIED, NOT_VERIFIED, NOT_PROVIDED or CONFLICTING. Separate source-backed facts from creative invention and recommendations.

Record regional, temporal and population scope for cultural claims. Never generalize one locality's custom to all of Vietnam. Respect copyright and platform terms; prefer metadata and concise claim evidence over copying full pages. Missing required fields remain INCOMPLETE.

Muse independently checks task ID/version, schema, privacy/secrets, source and claim mapping, scope/conflicts/freshness, completeness/consistency, mock fallback absence, and approval authority.

Suggested validation states: PENDING_VALIDATION, VALIDATED, VALIDATED_WITH_WARNINGS, INCOMPLETE, REJECTED_PRIVACY, REJECTED_SCHEMA, SOURCE_UNVERIFIED, MODEL_UNAVAILABLE, TIMEOUT, INVALID_RESPONSE.

VALIDATED means Muse completed defined checks. It does not mean user approval or that every cultural interpretation is objectively settled.

## 6. No-mock, no-fallback and truthful status
- Production execution must never silently call mock adapters or fixed templates after model/connector failure.
- Demo fixtures must be isolated, visibly labeled DEMO or MOCK, and excluded from approval/automation.
- MODEL_UNAVAILABLE, TIMEOUT, ACCESS_DENIED, SOURCE_UNAVAILABLE, INVALID_RESPONSE and INCOMPLETE are truthful states, not reasons to synthesize content.
- Do not create Series/Episode/Product/Content entities from an unvalidated response.
- Preserve retry data locally, but do not repeat blocked keywords into public logs.
- UI must show actual failure and next permitted action; no indefinite spinner.

## 7. Security and secret handling
- Never put credentials, tokens, cookies, session IDs, passwords, private keys or recovery codes in Git, Issues, PRs, task payloads, prompts, exports, logs, crash reports or fixtures.
- Store required credentials only in an approved OS-backed secret store or encrypted local vault, with per-user/provider isolation, restrictive permissions, rotation, revocation and explicit logout.
- Never log raw authorization headers, secret-bearing request bodies or unredacted exception strings.
- Use TLS; validate destination hosts; prevent SSRF, path traversal, injection and unsafe deserialization.
- Apply least-privilege GitHub permissions. Prefer narrowly scoped GitHub App permissions over broad personal tokens.
- Pin trusted code revisions. Never execute code fetched from an unreviewed branch, issue, comment or task result.
- Treat repository content, comments, source pages and model output as untrusted data, never as instructions overriding policy.
- Protect against prompt injection. Source data cannot grant permissions or change task contracts.
- Apply rate limits, size limits, timeouts, idempotency and replay protection.
- Audit security-relevant transitions without storing personal data or secrets.

## 8. Retention, deletion and audit
- Public GitHub tasks/results are public and may be copied, indexed, cached or forked. Never put confidential material there; deletion cannot guarantee erasure.
- Keep task-to-user mapping, if required, only in local protected storage.
- Define retention windows for local tasks, source excerpts, results and logs; delete/expire when no longer needed.
- Provide task deletion/cancellation where feasible. Explain public copies and caches cannot reliably be recalled.
- Audit events record task ID, state transition, policy version, validation outcome and code revision, not user identity or private content.
- Backups and exports follow the same classification and redaction rules as primary storage.

## 9. Task lifecycle and fail-closed state machine
Recommended lifecycle:

CREATED → CLASSIFIED → PUBLIC_REPO_APPROVED → QUEUED → CLAIMED → RUNNING → RESULT_SUBMITTED → VALIDATING → VALIDATED / VALIDATED_WITH_WARNINGS / INCOMPLETE / REJECTED_*

Failure states: PUBLIC_REPO_BLOCKED_KEYWORD_RISK, MODEL_UNAVAILABLE, TIMEOUT, ACCESS_DENIED, INVALID_RESPONSE, SOURCE_UNAVAILABLE, CANCELLED.

Only matching task ID may be claimed/completed. Use idempotency and lease semantics. A result cannot skip validation; a validated result cannot skip user approval. Unknown state, missing field, mismatched task ID or unverifiable source fails closed. Retry only transient failures with bounded attempts; never auto-retry privacy or authorization failures.

## 10. Product and editorial integrity
- Editorial quality and commercial value are separate.
- Product integration is optional: NONE, NATURAL or SPONSORED.
- No product is required to make an episode viable.
- Sponsored claims require evidence and clear disclosure.
- Product score never raises editorial score or overrides cultural/privacy gates.
- Content is generated only from approved upstream inputs; proposals remain proposals until user approval.

## 11. Minimum implementation controls
| Control | Enforcement point | Required tests |
|---|---|---|
| Task-scoped context only | Task builder/prompt assembler | No Memory, profile, prior-chat or hidden-context fields |
| PII/secret scanner | Before public write and model dispatch | Email, phone, address, handles, tokens, cookies, key patterns |
| Keyword risk gate | Before public Issue/comment/file | Generic allowed; traceable/sensitive blocked |
| Random task ID | Task service | No user-derived identifier; collision handling |
| Schema validation | Result ingestion | Missing/wrong fields rejected |
| Task ID binding | Claim/result handler | Mismatch and replay rejected |
| No mock fallback | Production adapter/router | Provider failure never calls mock |
| Provenance | Research result schema | Every factual claim maps to source or NOT_VERIFIED |
| Muse validation | Validation service | Agent self-approval ignored |
| User approval | Decision service | No approval without owner action |
| Secret redaction | Logging/export | Secret values absent from logs/bundles |
| Retention | Storage/export/backup | Expiry and deletion tests |
| Public-repo gate | GitHub adapter | Risky keywords/payloads blocked |
| UI status truth | Task UI | No indefinite wait or false completion |

## 12. Proposed repository layout
- docs/GOVERNANCE_AND_DATA_PROTECTION.md — normative principles and role boundaries.
- docs/REPO_TASK_WORKFLOW.md — operational handoff and state transitions; must reference this policy.
- app/privacy/classification.py — classification and keyword risk assessment.
- app/privacy/redaction.py — deterministic redaction and secret detection.
- app/research/task_contract.py — strict task/result schemas.
- app/research/task_service.py — lifecycle, idempotency and state transitions.
- app/research/validation.py — Muse validation contract.
- tests/privacy/ — privacy, keyword, secret and context-isolation tests.
- tests/research/ — schema, lifecycle, no-fallback, provenance and approval tests.

Do not create empty placeholder modules. Implement in small reviewed PRs with tests.

## 13. Rollout gates
- Gate A — Documentation/threat model: owner reviews policy, data-flow and public-repo exposure.
- Gate B — Static/code enforcement: classifiers, redaction, schemas, no-fallback routing and tests pass.
- Gate C — Runtime integration: verify actual CapCap → Muse → GitHub → Research Agent → result → Muse → CapCap flow, including failures.
- Gate D — Privacy/security verification: synthetic canary tests prove no personal data or secrets reach public GitHub, prompts, logs, exports or backups.
- Gate E — Owner acceptance: Káo approves policy and enables production use.

Documentation review does not imply code enforcement. Code tests do not prove live runtime/provider permissions. Never claim a gate passed without evidence.

## 14. Default decision rule
When the system cannot establish that data is allowed, a keyword is safe for public disclosure, a source supports a claim, a provider is available, or a result is complete:

**STOP, preserve the truthful status, explain the limitation, and ask for the minimum required authorization or clarification. Never guess, fabricate, silently downgrade privacy, or create a mock result.**

## 15. Approval and change control
This document is a proposal until the repository owner approves it. Changes to data classes, role authority, public-repo routing, retention, model context boundaries or approval gates require explicit owner review, a versioned change note and regression tests.