# Screener (S5)

The Finn Server's end-of-day decision, deterministic screening, shared ideas, grading and drop detection (port 8705). Design: `Blueprints/docs/server/screener.md`, bound by `design.md` v2.0 section 4.6 S5. **Status: scaffold, 2026-12-04. Built so far: event contracts, the profile validator and hash, the snapshot functions (pure, offline). Not built: PostgreSQL layer, `run`, `grade`, `drop`, REST, tokens, outbox, installers.** Nothing here has run against real data.

Siblings (own repos, same conventions): DataFeeder (8703), NewsFeeder (8701), EventHub (8704), Registrar-Hub (8707), Desk (8706), under `~/FinnancialDaemon/`.
