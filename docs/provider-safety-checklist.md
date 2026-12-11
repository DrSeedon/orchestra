# Subscription OAuth Provider Safety Checklist

Every subscription OAuth provider (`claude`, `codex`, `grok`, `antigravity`, and any future
consumer/subscription CLI) MUST satisfy all six runtime invariants enforced by
`app/provider_safety.py` and verified by `tests/test_provider_safety_contract.py`.

## 1. Fail-Closed Residential Proxy Egress
- Register the runtime in `SUBSCRIPTION_OAUTH_RUNTIMES` and `PROVIDER_PROXY_ENV_KEYS` in `app/provider_safety.py`.
- Call `await verify_provider_egress("<provider>")` at **every** outbound launch/turn/probe boundary (`connect`, `send`, `reconnect`, review jobs, manual usage probes).
- Never allow fallback to raw datacenter egress (`Contabo AS51167`, `Hetzner AS24940`, `OVH`, `DigitalOcean`, `AWS`, `GCP`, `Azure`) or blocked geographies (`RU`, `BY`). If `ORCHESTRA_RESIDENTIAL_PROXY_URL` / `<PROVIDER>_PROXY_URL` is missing, unreachable, or resolves to a datacenter ASN, fail closed immediately (`EgressSafetyError`).

## 2. Sanitized Transport & Billing Environment
- Build CLI environments exclusively through `build_provider_env("<provider>", base_env, extra_env=...)` (or `build_claude_sdk_env_overlay` for `claude-agent-sdk`).
- Strip untrusted `.mcp.json` / repo-local overrides (`*_PROXY`, `NO_PROXY`, `*_BASE_URL`, `*_API_KEY`, `SSL_CERT_*`, `NODE_EXTRA_CA_CERTS`, `NODE_OPTIONS`, `LD_PRELOAD`) **before** pinning proxy vars.
- Keep loopback (`localhost,127.0.0.1,::1,[::1]`) in `NO_PROXY`/`no_proxy` and strip wildcard `*`, `/0` CIDRs, and vendor domains. Local Orchestra HTTP clients (`app/mcp_stdio.py`) must set `trust_env=False` so `INTERNAL_TOKEN` never traverses any proxy.
- Never mix paid API keys (`GEMINI_API_KEY`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`) into subscription OAuth sessions.

## 3. Zero Worker-Tool Bandwidth Leakage on Residential Proxy
- Worker shell/Bash tools (`git`, `uv`, `pip`, `npm`, `curl`, `playwright`) must **never** inherit `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY`/`GRPC_PROXY`:
  - Codex (`app/backend_codex.py` & `codex_review` in `app/mcp_stdio.py`): enforce `shell_environment_policy.exclude`, `analytics.enabled=false`, `feedback.enabled=false`, `check_for_update_on_startup=false`.
  - Claude (`app/provider_safety.py`): set `CLAUDE_ENV_FILE` to unset proxy vars inside Bash subshells and set `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`, `DISABLE_AUTOUPDATER=1`, `DISABLE_TELEMETRY=1`, `DISABLE_ERROR_REPORTING=1`.

## 4. Zero Idle / Night Quota Polling & Piggyback First
- Background loops (`_usage_snapshot_loop`) must run with `respect_idle=True`: **0** external HTTP/CLI requests while a provider has no running sessions or recent turn activity.
- Prefer zero-network piggyback (`RateLimitEvent` in `ClaudeBackend`, rollout `token_count.rate_limits` in `CodexBackend`) over active polling.
- Never read or exchange single-use OAuth `refresh_token`s in Python (`V-958`). Keep `_USAGE_CACHE_TTL >= 1800`s and `_USAGE_FAILURE_TTL >= 900`s.

## 5. Atomic Ban Circuit-Breaker Latch
- Route terminal/probe errors through `classify_and_trip_if_banned("<provider>", ...)`.
- Unambiguous ToS/account-disabled responses (`violation of terms of service`, `has been disabled in this account`, `account has been disabled`, `account_deactivated`) must atomically persist `set_provider_disabled(provider, True)` (`flock` + `fsync` + `os.replace` + SQLite KV), record a deduplicated critical incident, and never be masked by partial stream output or retried via `resume || fresh`.
- Never trip permanent provider disablement on `401` token expiry or `429` rate limits.

## 6. Verification Before Deploy
- Run `pytest tests/test_provider_safety_contract.py tests/test_claude_isolated_profiles.py` plus the provider's focused backend/usage tests and `scripts/check_instruction_contract.py`.

## 7. Isolated Claude Subscription Profiles (config-driven)
An isolated profile is a second Claude subscription login with its own `CLAUDE_CONFIG_DIR`,
its own residential proxy and its own ban latch. Implementation: `app/claude_profiles.py`;
contract tests: `tests/test_claude_isolated_profiles.py`.
- **Config lives only in untracked operator state**: `data/claude_profiles.json`
  (override `ORCHESTRA_CLAUDE_PROFILES_FILE`). Tracked code, tests, docs and commit
  messages never carry real profile ids, organization names, domains, e-mails, org UUIDs
  or proxy credentials. A missing or empty file means zero profiles and zero behavior change.
- **Schema** (`{"profiles": {"<id>": {...}}}`, unknown keys rejected): `display_name`,
  `config_dir` (absolute), `proxy_url` *or* `proxy_env` (an `*_PROXY_URL` variable of the
  trusted service environment), `require_residential_proxy` (default `true`),
  `expected_country` (ISO-2), `expected_org_id` (UUID), `allow_dashboard`, `allow_agents`,
  `allowed_scopes`, `default_model`, `models[]` (`underlying`, `suffix`, `name`),
  `env_overrides` (locale/`TZ` keys only), `disabled`.
- **Fail-closed validation**: an invalid profile is skipped and its models are never
  registered. `config_dir` is resolved through symlinks and must not be `~/.claude` (or
  inside/containing it), the ambient `CLAUDE_CONFIG_DIR`, the relay Claude home, `$HOME`
  or an ancestor of it, or overlap another profile. It is created `0700`; an existing
  `.credentials.json` is tightened to `0600` and must not be a symlink.
- **Registry**: models register as `<id>/<underlying>` with aliases `<id>` and
  `<id>-<suffix>`, outside `SELECTABLE_MODEL_SPECS`; generic aliases (`opus`, `sonnet`)
  never resolve to a profile. Reload with `refresh_models()` / `reload_claude_profile_models()`.
- **Independent latch**: each profile answers to `claude-profile:<id>` only
  (`data/disabled_claude_profiles.json`, same lock/atomic-write discipline, SQLite KV mirror,
  env `ORCHESTRA_DISABLED_CLAUDE_PROFILES`). Personal `claude` may stay disabled while a
  profile works; a ban on one profile never disables personal Claude or another profile. An
  unreadable latch store or a failed latch write keeps the profile closed.
- **Egress**: every connect/send/reconnect calls `verify_provider_egress("claude",
  profile_id=..., proxy_url=..., expected_country=..., require_residential_proxy=...)`.
  A required proxy is enforced even with `ALLOW_DATACENTER_OAUTH_EGRESS=1`. The identity
  cache is keyed by proxy URL; the country pin is checked on every call and never cached.
- **Process environment**: `build_isolated_claude_process_env()` starts from a minimal base
  (`PATH`, `HOME`, user/locale basics) and launches with `replace_env=True` on both the runner
  and the legacy transport. No Orchestra `.env` secret, ambient API key, OAuth token, base URL
  or foreign proxy reaches the CLI. Bash subshells drop all proxy variables (including
  `CLAUDE_CODE_HTTP(S)_PROXY`) via `CLAUDE_ENV_FILE`, chained after an operator hook if set.
- **Sessions & quota**: switching across a profile boundary (personal ↔ profile, profile A ↔ B)
  always starts a fresh runtime; in-place `set_model()` stays inside one profile. Profiles have
  no personal `anthropic` quota bucket and never read `~/.claude` credentials or feed the
  personal rate-limit cache.
- **Operator login** (manual, never by agents):
  `scripts/claude_profile_login.py preflight|status|login --profile <id>`. `login` runs the
  fail-closed preflight first (latch, `0700` dir, verified residential egress, country pin),
  then `claude auth login --claudeai` in the isolated environment, then `status` verifies
  `loggedIn`, the reported config directory and `expected_org_id`. Output is sanitized.
- **Network routing audit**: when the residential proxy chains through a split-routing tunnel,
  confirm that the Claude API, OAuth and console domains and their IP ranges route to the
  residential outbound (not direct), before the first login.
