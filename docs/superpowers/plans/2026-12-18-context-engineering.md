# Context Engineering implementation plan

Approved design: layered MySQL memory, two-stage context construction, structured and semantic history lookup, bounded rolling summaries, explicit user preferences, and shared model budgets.

- [x] Preserve baseline source at `logs/context-baseline-cd76033/source` and retain the existing evaluation fixture and oracle.
- [x] Storage: transactional memory projections, stable result ordinals, owner-scoped preferences, summary watermark, and lazy recovery of legacy turns.
- [x] Retrieval: scoped structured and semantic candidates, unique-match confidence, bounded incremental summaries, and old-result recovery.
- [x] Context construction: restore both plan anchors, build intent and task context, respect explicit history references, isolate new topics, apply compatible user defaults only to new plans, atomically commit preference operations.
- [x] Model budgets: required versus optional information, model-stage estimates and actual usage, metadata dependency protection for RAG.
- [x] Regression: unit and HTTP tests for long conversations, preference scope and deletion, stale/duplicate tasks, history ambiguity, token budgets, and both engines.
- [ ] Run comparable baseline and candidate evaluations against the same model/database; report measured coverage, unavailable services, and new capability cases.

Existing HTTP/SSE interfaces, SQL safety, exact results, and original query history remain authoritative. All runtime artifacts are under the E drive. User approval was given to the design in the conversation; no Git commit is necessary.

## Verification status

- Offline unit suite: `python -m unittest discover -s tests -p 'test_*.py' -v` exercised 74 tests. All changes under this plan passed; the two pre-existing dataset tests failed only because the Windows workspace sandbox denied temporary archive writes. Both dataset tests are unrelated to context construction.
- Focused context tests passed with `python -m unittest`: `tests.test_context_budget`, `tests.test_context_manager`, `tests.test_context_memory_store`, `tests.test_history_retrieval`, and `tests.test_context_http`.
- The HTTP test exercises same-owner cross-session time-grain defaults and subsequent deletion through the real FastAPI/SSE endpoints, using a SQLite conversation store and a deterministic resolver.
- Live DeepSeek, MySQL, Embedding, Qdrant, and Elasticsearch evaluation was not run in this session. The final comparison still requires those services and a fresh baseline using the same fixture, model, database snapshot, and concurrency settings.
