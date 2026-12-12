---
name: pragmatic-audit
description: "Audits code/security/prod risks read-only. Use when asked for a repo/service audit: code/security audit, «проведи аудит», «прагматичный аудит», «что чинить / что не трогать». Не для правок, ревью диффа или разбора одного сбоя."
---

# Pragmatic Audit

- **Use when:** asked for an explicit repo, service, security, reliability, release, or risk audit (including an explicit security/risk audit of a small diff).
- **Do not use when:** doing an ordinary PR/diff review (regardless of diff size), debugging one known incident, or doing style/lint cleanup.
- **Authorization:** read-only audit and synthesis only. Audit alone never starts fixes, edits code, rotates secrets, restarts services, deletes data, pushes commits, overrides standing authorizations, or adds an extra approval gate.

## 1. Scale & Threat Passport First (preliminary → refined)

Draft a preliminary passport from `AGENTS.md`, `README`, deploy configs, and context first, then refine against actual code and runtime facts:
1. **User scale:** 1 person / family (2–5) / ~300 paying users / open public prod site or API.
2. **Load, topology & concurrency sources:** host count, processes, ingress vs `127.0.0.1`/VPN-only, plus all concurrent writers even for 1–2 user apps (background jobs, crons/timers, retries, parallel agents, shared DB/worktrees — *1 user ≠ 1 writer*).
3. **Repo visibility & publication boundary:** public vs private — never treat a remote URL alone as proof of visibility; verify or mark `not established`.
4. **Asset & risk map:** locations of money/billing/entitlements, live secrets/tokens, uptime-critical paths, and irreversible data.
5. **Runtime baseline & prior fixes:** separate **pinned `HEAD`**, **dirty/untracked worktree**, and **live running process**; list previously closed critical areas to re-verify.

Anchor every severity to this passport. Mark unverified facts `not established` (`не установлено`); never assume enterprise scale.

## 2. Five Real P0/P1 Hunt Zones & 3-State Coverage

1. **Money, billing, payments & access control:** lost/duplicate payments, broken VIP/plan/entitlement transitions, privilege escalation, auth/scope bypass.
2. **Data loss, downtime, crashes & dangerous flags/defaults:** unguarded irreversible deletion, ignored safety flags (`--dry-run`, `confirm`), repeatable transient failures/timeouts of a critical flow (e.g., 30s event-loop/SQLite lock stalls, `504`s), crash/restart corruption, broken backups/recovery.
3. **Live secrets, privacy & exploitable security holes:** confirmed live credentials/tokens/keys in tracked code, CI, or git history; real XSS, SQLi, RCE, command injection, auth bypass, path traversal, SSRF, or real PII exposure.
4. **Broken live UX & core business logic:** defects materially breaking live core workflows today, silent error swallowing, false success states, state desync. Group minor secondary UX defects below P0/P1.
5. **Explicit 3-state verification of key contours & prior fixes:** label every audited critical area / prior fix as:
   - `clean` — what was checked, exact `source@SHA` (or runtime target), and verification boundary;
   - `regression` — promote to finding;
   - `unchecked / partial` — why it could not be verified and what is needed.
   Never turn missing data/access into `clean` or `No`. An empty `🟢 Проверено и чисто` list is valid; carry coverage gaps through Stage 1 and Stage 2.

## 3. Anti-Enterprise Filter

Never raise to P0/P1 or place on the fix list:
- Mass 40-char commit-SHA pinning of GitHub Actions absent a concrete supply-chain risk for this repo.
- Scaling, sharding, cursor pagination, or cluster caching "for 10,000+ users" on a 2–300 user app.
- Custom internal CA / mTLS / cert rotation for a single-host `127.0.0.1` service with no external perimeter.
- Speculative refactoring of working, readable code, style preferences, or lint nitpicks.

**Filter the proposed remedy, never a proven defect:** reject an over-engineered fix while keeping the proven bug with a minimal fix.

## 4. Unified Evidence, Priority & Anti-Overcorrection Floor

**Hard floor (even on a private repo with 1–2 users and one host):** pragmatism never downgrades or ignores: (1) confirmed live secrets in tracked code/CI/git, (2) real auth bypass / RCE / command injection / SQLi / XSS / path traversal, (3) real money/payment/entitlement loss, or (4) real data loss, silent destructive action (`--dry-run`), or critical outage / repeatable timeout of a critical flow.

**Single admission rule:**
- **Confirmed live secrets in Git (Floor 1):** tracked presence itself is the event (`file:line` or `commit:path:line` — no external-trigger scenario required). Never treat placeholders, examples, or env references as real keys, and never verify a key by logging into a live service.
  - **Confirmed external exposure** (public push, leaked CI log, public artifact): escalate immediately and scrubbed via the orchestrator without waiting for the full report; never rotate unilaterally.
  - **Tracked secret without confirmed publication:** at least **P1** (move to env/secret store); note unknown repo visibility/publication status. Untracked local `.env`/runtime storage is not a leak.
- **Floor 2–4 & live UX:** **both** are required for P0/P1:
  - **(A) Exact code & reachability proof:** `file:line` + concrete reachable sequence on this deployment (no invented scale, no "attacker already has root").
  - **(B) Substantial impact on this contour:** hits the floor or materially breaks a live core workflow.
  - **Both A + B → P0/P1** (small user scale gives zero discount).
  - **Missing either A or B → not P0/P1:** note refuted/speculative items briefly under **«2. Что НЕ надо трогать»** (nothing vanishes silently); record inaccessible checks as **coverage gaps**.

**Severity scale:** use the project's scale; if none exists, **P0** = immediate action (active exploit, confirmed external secret leak, ongoing money/data loss, or live critical outage), **P1** = next-priority fix (proven floor/core defect without confirmed active exploitation).

## 5. Two-Stage Pipeline & Secret/Path Safety

- **Stage 1 — Evidence collection (read-only):** refines the passport; records `HEAD` SHA, dirty files, and live-process check status; makes `0` tracked edits; proves each finding (coordinates + trigger/event + blast radius + minimal fix); records 3-state coverage (`clean` / `regression` / `unchecked-partial`).
  - **Secret hygiene at every step:** never emit raw secret values or raw secret-bearing lines during collection, in tool logs, handoffs, or reports—safe coordinates + key/variable name only.
  - **Private report path:** write Stage 1 output ONLY to an agreed private, gitignored, untracked path (e.g., `.orchestra/private/<audit-slug>/report.md`) after verifying it is ignored and untracked; if unavailable, report a blocker rather than creating a tracked substitute.
- **Stage 2 — Verification & synthesis:** never forwards raw Stage 1 dumps to the owner; applies Passport + Unified Rule + Anti-Enterprise Remedy Filter; reconciles scope, `HEAD` SHA, constraints, and coverage gaps across parallel workers; never drops critical items for brevity.
- **Role boundaries:** an orchestrator running an authorized direct audit performs both stages without self-messaging; any delegated worker (including `full-cycle`) delivers Stage 1 to its parent.

## 6. Owner Report Contract

Short, plain-language report in the owner's language—zero raw stack traces, secret values, or code walls:
1. **Short verdict** (2–3 sentences) + **`🟢 Проверено и чисто`** (only `clean`-verified areas with boundary; may be empty) + explicit **coverage gaps** (`unchecked/partial`, if any).
2. **«1. Что реально стоит починить»** — focused priority items (typically 3–7; keep all critical items even if >7, or `0` if clean—never pad and never hide critical defects for brevity). Each states what breaks for a live user / money / prod + a 1-phrase minimal fix.
3. **«2. Что НЕ надо трогать»** — brief grouped note on parked enterprise over-engineering, future-scale ideas, minor secondary UX nits, and refuted/speculative hypotheses.
4. **Decision question (conditional):** ask one concrete decision question ONLY when there is a real fork/action; if `0` items need fixing, close cleanly without proposing a fake fix pack.

## Gotchas

- **1 user ≠ 1 writer:** background jobs, retries, parallel agents, and shared SQLite/worktrees trigger real races and lock timeouts even on single-user apps.
- **Unchecked ≠ clean:** missing config/access is a coverage gap, never a `🟢` mark and never `No` in reachability.
- **Filter the fix, not the bug:** reject an over-engineered remedy (e.g., Redis for 50 users) without discarding the proven lock/timeout defect behind it.
- **Remote URL ≠ visibility proof, disk ≠ live process:** verify visibility and deployed code before grading exposure or prior fixes.
- **Placeholders ≠ secrets, never test live keys:** ignore example tokens/env refs, never log into live services to verify keys, and never print raw secret lines in logs or `.orchestra/private/`.
- **Quota bias cuts both ways:** close cleanly on `0` fixes (no fake batch), and never trim critical findings when >7 exist.
