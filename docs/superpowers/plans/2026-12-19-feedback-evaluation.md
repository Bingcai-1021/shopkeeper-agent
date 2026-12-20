# Feedback and evaluation loop implementation

## Delivered

- [x] `agent_feedback` owner-scoped table and immutable execution snapshot (query, plan, SQL, traces, result digest, versions).
- [x] Feedback API (`POST/GET /api/conversations/{id}/turns/{turn_id}/feedback`) with browser-owner validation and idempotent submission.
- [x] Typed verdicts, user error reasons, expected context/result, suggested SQL and review evidence.
- [x] Eight-stage error taxonomy plus `other` and `user_expectation`; separate user-selected reasons from reviewer root cause.
- [x] Reviewer workflow: triage, verified, rejected, duplicate, fixed; evidence and links to regression/SQL cases.
- [x] Internal review CLI, not an unauthenticated admin API.
- [x] Frontend feedback controls for correct/incorrect, multi-select reasons, comment, and submission state.
- [x] SQL case fixture isolation guard in both directions and in the evaluation runner.
- [x] Versioned evaluation manifest (fixture, prompt, SQL-case fingerprint, model, git, data snapshot).
- [x] Additional metrics for route/tool accuracy, SQL execution success, self-repair, conditions, task completion, feedback-derived cases, token P95.
- [x] Report comparison script with per-case regressions, improvements, metric delta and manifest mismatch warnings.

## Deliberate limits

- User feedback never automatically enters the SQL knowledge base or an evaluation fixture; it must pass evidence-backed review and be committed/verified explicitly.
- The feedback comment is untrusted; it is stored for review and is not injected into model prompts.
- A problem family cannot be both a SQL `train` example and a held-out evaluation case.
- The review CLI is internal. There is no unauthenticated admin HTTP endpoint.

## Verification

- Full Python suite: 146 tests discovered, 140 passed, 4 live-service tests skipped, 2 pre-existing dataset import tests blocked by Windows sandbox temporary ZIP writes.
- `ruff check` passed for all changed Python files.
- Frontend `pnpm lint` (`tsc --noEmit`) passed. `pnpm build` reached Vite/esbuild but the sandbox denied `spawn EPERM`; this is an environment restriction, not a TypeScript failure.
- No live DeepSeek/MySQL evaluation was run in this session.
