# SQL governance and self-repair implementation

## Delivered

- [x] Shared SQL failure taxonomy (`syntax`, `security`, `schema`, `join`, `grain`, `metric`, `plan`, `performance`, `resource`, `permission`, `connection`).
- [x] Shared static AST checks: single read-only statement, table allowlist, function allowlist, explicit output columns, actual schema qualification, JOIN-condition checks and metric-expression contracts.
- [x] Both engines use the same `SqlExecutionService`: the structured compiler and the RAG workflow.
- [x] EXPLAIN row estimates and configurable cost limits; structured queries are checked before execution and both engines are bounded by row/time limits.
- [x] One classified repair attempt with schema/metric refresh quotas, total budget, duplicate-SQL/error guards, and full revalidation after repair.
- [x] Execution-stage failures can enter the same classified repair path; security, permission, connection and resource failures do not.
- [x] One read-only connection retry at execution level.
- [x] SQL trace summaries in RAG results; failure diagnostics and `sql_failure` in conversation outcomes.
- [x] SQL case validation uses the shared static governance and the case fingerprint now includes governance/execution rule sources.

## Deliberate limits

- Standard compiler failures are not sent to the LLM for repair; they are reported and previous conversation state is retained.
- Cross-engine automatic fallback is not enabled. Current RAG plans carry an `exploration` task, so switching to the structured compiler would silently drop requested analysis semantics. A fallback is only acceptable when a future route proves the two engines produce the same contract.
- SQL governance does not introduce a second clarification layer; missing or ambiguous user conditions are still handled by the existing intent/plan resolution before execution.

## Verification

- Full unit suite: 140 tests discovered; 134 passed, 2 pre-existing dataset tests failed because the Windows sandbox denies temporary ZIP creation, 4 live-service tests were skipped.
- Focused SQL/governance tests: `tests.test_sql_governance`, `tests.test_sql_execution_flow`, `tests.test_scoped_olist_query`, `tests.test_sql_cases`.
- Structured compiled queries for every catalog metric were validated against the shared governance layer.
- Real DeepSeek/MySQL evaluation was not run in this session.
