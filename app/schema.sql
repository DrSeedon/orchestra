-- Runtime schema version 3. Historical conversion belongs to task_migration.

CREATE TABLE artifacts (
                id TEXT PRIMARY KEY,
                capability_verifier BLOB NOT NULL
                    CHECK(length(capability_verifier) = 32),
                stored_name TEXT NOT NULL UNIQUE,
                content_sha256 BLOB NOT NULL CHECK(length(content_sha256) = 32),
                display_name TEXT NOT NULL,
                publisher_session_id TEXT NOT NULL,
                publisher_name TEXT NOT NULL,
                scope TEXT NOT NULL,
                size_bytes INTEGER NOT NULL
                    CHECK(size_bytes > 0 AND size_bytes <= 10485760),
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL CHECK(expires_at > created_at),
                state TEXT NOT NULL CHECK(state IN ('pending', 'active', 'revoked')),
                activated_at INTEGER,
                revoked_at INTEGER,
                last_opened_at INTEGER,
                open_count INTEGER NOT NULL DEFAULT 0 CHECK(open_count >= 0),
                CHECK((state = 'pending' AND activated_at IS NULL AND revoked_at IS NULL)
                   OR (state = 'active' AND activated_at IS NOT NULL AND revoked_at IS NULL)
                   OR (state = 'revoked' AND revoked_at IS NOT NULL))
            );

CREATE TABLE bg_jobs (
                id TEXT PRIMARY KEY,
                type TEXT NOT NULL,
                config TEXT NOT NULL DEFAULT '{}',
                message TEXT NOT NULL DEFAULT '',
                target_session_id TEXT NOT NULL,
                target_name TEXT NOT NULL,
                target_scope TEXT NOT NULL,
                created_by_name TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active','triggering','triggered','expired','cancelled','failed')),
                error TEXT,
                expires_at TEXT NOT NULL,
                trigger_at TEXT,
                created_at TEXT NOT NULL,
                triggered_at TEXT,
                last_output TEXT NOT NULL DEFAULT ''
            );

CREATE TABLE dashboard_voice_transcriptions (
                voice_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                session_name TEXT NOT NULL,
                scope TEXT NOT NULL,
                path TEXT NOT NULL,
                content_type TEXT NOT NULL,
                state TEXT NOT NULL,
                error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

CREATE TABLE fan_barriers (
                fan_id TEXT PRIMARY KEY,
                parent_name TEXT NOT NULL,
                scope TEXT NOT NULL,
                created_at REAL NOT NULL,
                deadline_at REAL NOT NULL,
                reducer TEXT NOT NULL DEFAULT '',
                summarised INTEGER NOT NULL DEFAULT 0,
                released INTEGER NOT NULL DEFAULT 0,
                complete INTEGER,
                partial_reason TEXT
            );

CREATE TABLE fan_members (
                fan_id TEXT NOT NULL REFERENCES fan_barriers(fan_id) ON DELETE CASCADE,
                child TEXT NOT NULL,
                state TEXT,
                report_path TEXT,
                PRIMARY KEY (fan_id, child)
            );

CREATE TABLE initial_deliveries (
                delivery_id TEXT PRIMARY KEY,
                schema_version INTEGER NOT NULL,
                session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                worker_name TEXT NOT NULL,
                scope TEXT NOT NULL,
                sender TEXT NOT NULL,
                message TEXT NOT NULL,
                origin TEXT NOT NULL DEFAULT 'unknown',
                origin_detail TEXT NOT NULL DEFAULT '{"senders":["unknown"]}',
                payload_hash TEXT NOT NULL,
                state TEXT NOT NULL,
                user_log_id INTEGER UNIQUE REFERENCES logs(id),
                provider_ref TEXT,
                error_json TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

CREATE TABLE kv (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

CREATE TABLE logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                ts TEXT NOT NULL,
                type TEXT NOT NULL,
                content TEXT NOT NULL,
                event_id TEXT NOT NULL DEFAULT '',
                tool_use_id TEXT,
                tool_name TEXT,
                tool_is_error INTEGER,
                tool_raw_input_json TEXT,
                invocation_id TEXT,
                invocation_seq INTEGER,
                origin TEXT NOT NULL DEFAULT 'unknown'
                    CHECK(origin IN ('user','agent','background_task','platform','system','unknown')),
                origin_detail TEXT NOT NULL DEFAULT '{"senders":["unknown"]}'
            );

CREATE TABLE mailbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                recipient TEXT NOT NULL,
                scope TEXT NOT NULL,
                sender TEXT NOT NULL,
                body TEXT NOT NULL,
                origin TEXT NOT NULL
                    CHECK(origin IN ('user','agent','background_task','platform','system','unknown')),
                origin_detail TEXT NOT NULL,
                created_at REAL NOT NULL,
                delivered_at REAL,
                claimed_at REAL,
                idempotency_key TEXT
            );

CREATE TABLE merge_operations (
                operation_id TEXT PRIMARY KEY,
                operation_type TEXT NOT NULL DEFAULT 'merge',
                session_id TEXT NOT NULL,
                scope TEXT NOT NULL,
                worker_name TEXT NOT NULL,
                request_json TEXT NOT NULL,
                request_hash TEXT NOT NULL,
                dedupe_fingerprint TEXT NOT NULL,
                accepted_worker_branch TEXT NOT NULL,
                accepted_worker_head TEXT NOT NULL,
                accepted_base_branch TEXT NOT NULL DEFAULT '',
                accepted_task_id TEXT NOT NULL DEFAULT '',
                accepted_needs_switch INTEGER NOT NULL DEFAULT 0,
                accepted_admission_json TEXT NOT NULL DEFAULT '{}',
                state TEXT NOT NULL,
                commit_point TEXT NOT NULL DEFAULT 'NOT_REACHED',
                result_json TEXT NOT NULL,
                result_hash TEXT NOT NULL,
                terminal_worker_branch TEXT NOT NULL DEFAULT '',
                terminal_worker_head TEXT NOT NULL DEFAULT '',
                terminal_base_branch TEXT NOT NULL DEFAULT '',
                terminal_task_id TEXT NOT NULL DEFAULT '',
                terminal_needs_switch INTEGER NOT NULL DEFAULT 0,
                owner_token TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                resolved_at TEXT,
                resolution_outcome TEXT NOT NULL DEFAULT '',
                resolution_evidence_hash TEXT NOT NULL DEFAULT '',
                resolution_actor TEXT NOT NULL DEFAULT '',
                finalization_stage TEXT NOT NULL DEFAULT 'NOT_REQUIRED',
                finalization_json TEXT NOT NULL DEFAULT '{}'
            );

CREATE TABLE message_deliveries (
                accept_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                delivery_id TEXT NOT NULL UNIQUE,
                schema_version INTEGER NOT NULL,
                source_session_id TEXT,
                source_principal TEXT NOT NULL,
                source_name TEXT NOT NULL,
                source_scope TEXT NOT NULL,
                source_task_id TEXT NOT NULL,
                target_session_id TEXT NOT NULL,
                target_name TEXT NOT NULL,
                target_scope TEXT NOT NULL,
                target_task_id TEXT NOT NULL,
                target_generation TEXT NOT NULL,
                message TEXT NOT NULL,
                rendered_message TEXT NOT NULL,
                message_kind TEXT,
                wake INTEGER NOT NULL,
                origin TEXT NOT NULL DEFAULT 'unknown',
                origin_detail TEXT NOT NULL DEFAULT '{"senders":["unknown"]}',
                payload_hash TEXT NOT NULL,
                state TEXT NOT NULL,
                user_log_id INTEGER UNIQUE REFERENCES logs(id) ON DELETE SET NULL,
                provider_ref TEXT,
                error_json TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

CREATE TABLE IF NOT EXISTS message_delivery_handoffs (
                delivery_id TEXT PRIMARY KEY,
                reply_chat_id INTEGER,
                handoff_notice_claimed_at TEXT,
                handoff_settled_at TEXT,
                handoff_settlement_kind TEXT
            );

CREATE TABLE message_delivery_failure_notices (
                delivery_id TEXT PRIMARY KEY,
                source_session_id TEXT NOT NULL,
                target_name TEXT NOT NULL,
                error_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                delivered_at TEXT
            );

CREATE TABLE openrouter_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                day TEXT NOT NULL,
                status INTEGER
            );

CREATE TABLE attention_events (
                id TEXT PRIMARY KEY,
                kind TEXT NOT NULL
                    CHECK(kind IN ('legacy','incident','reversal','plan_change','waiting')),
                reason TEXT NOT NULL,
                source_session_id TEXT NOT NULL REFERENCES sessions(id),
                created_at TEXT NOT NULL
            );

CREATE TABLE profiles (
                name TEXT PRIMARY KEY,
                config_dir TEXT NOT NULL DEFAULT '',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

CREATE TABLE restart_inbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                body TEXT NOT NULL,
                chat_id INTEGER NOT NULL DEFAULT 0,
                thread_id INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                delivered_at REAL,
                failed_at REAL
            );

CREATE TABLE review_receipts (
                receipt_id TEXT PRIMARY KEY,
                schema_version INTEGER NOT NULL DEFAULT 1,
                runtime TEXT NOT NULL,
                reviewer_model TEXT NOT NULL,
                model_source TEXT NOT NULL CHECK(model_source IN ('direct','derived','unknown')),
                session_id TEXT NOT NULL,
                worker_name TEXT NOT NULL,
                scope TEXT NOT NULL,
                task_id TEXT NOT NULL,
                task_source TEXT NOT NULL,
                artifact_path TEXT NOT NULL,
                mode TEXT NOT NULL,
                round INTEGER,
                job_id TEXT NOT NULL,
                usage_event_id TEXT NOT NULL,
                requested_at TEXT NOT NULL,
                completed_at TEXT,
                status TEXT NOT NULL CHECK(status IN (
                    'requested','completed','failed','timed_out','interrupted'
                )),
                return_code INTEGER,
                failure_code TEXT NOT NULL DEFAULT '',
                artifact_exists INTEGER,
                artifact_bytes INTEGER,
                artifact_sha256 TEXT NOT NULL DEFAULT '',
                verdict_present INTEGER,
                verdict_value TEXT NOT NULL DEFAULT '',
                jsonl_response_present INTEGER,
                recovery_source TEXT NOT NULL DEFAULT '',
                notification_event_id TEXT NOT NULL DEFAULT '',
                subject_kind TEXT NOT NULL DEFAULT 'unknown',
                target_sha TEXT NOT NULL DEFAULT '',
                worker_head TEXT NOT NULL DEFAULT '',
                requested_by_session_id TEXT NOT NULL DEFAULT '',
                requested_by_worker TEXT NOT NULL DEFAULT '',
                policy_ref TEXT NOT NULL DEFAULT '',
                task_stable_id TEXT NOT NULL DEFAULT '',
                task_snapshot_ref TEXT NOT NULL DEFAULT '',
                prompt_template_start TEXT NOT NULL DEFAULT '',
                prompt_template_end TEXT NOT NULL DEFAULT '',
                terminal_operation_id TEXT NOT NULL DEFAULT '',
                failure_signature TEXT NOT NULL DEFAULT '',
                verification_kind TEXT NOT NULL DEFAULT '',
                task_run_id TEXT NOT NULL DEFAULT '',
                task_revision TEXT NOT NULL DEFAULT '',
                contract_revision INTEGER NOT NULL DEFAULT 0,
                contract_digest TEXT NOT NULL DEFAULT '',
                candidate_digest TEXT NOT NULL DEFAULT '',
                verification_retry_of TEXT NOT NULL DEFAULT ''
            );

CREATE TABLE runtime_handoff_attempts (
                handoff_id TEXT NOT NULL REFERENCES runtime_handoffs(handoff_id) ON DELETE CASCADE,
                attempt_no INTEGER NOT NULL CHECK (attempt_no IN (1, 2)),
                mode TEXT NOT NULL,
                status TEXT NOT NULL,
                cleanup_locator TEXT NOT NULL,
                target_session_id TEXT,
                candidate_sha256 TEXT NOT NULL,
                preflight_json TEXT,
                ingress_json TEXT,
                capability_json TEXT,
                error_code TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                retired_at TEXT,
                PRIMARY KEY (handoff_id, attempt_no)
            );

CREATE TABLE runtime_handoffs (
                handoff_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                idempotency_key TEXT NOT NULL,
                status TEXT NOT NULL,
                source_runtime TEXT NOT NULL,
                source_model TEXT NOT NULL,
                source_session_id TEXT,
                target_runtime TEXT NOT NULL,
                target_model TEXT NOT NULL,
                snapshot_log_id INTEGER NOT NULL,
                snapshot_sha256 TEXT NOT NULL,
                packet_json TEXT NOT NULL,
                packet_sha256 TEXT NOT NULL,
                preferred_mode TEXT NOT NULL,
                confirmed_attempt_no INTEGER,
                failure_code TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                confirmed_at TEXT,
                UNIQUE(session_id, idempotency_key)
            );

CREATE TABLE sessions (
                active_turn_id TEXT DEFAULT '',
                leftover TEXT DEFAULT '',
                -- NOT NULL для новых БД; существующие закрывает триггер в _guard_session_id:
                -- ужесточить колонку без перестройки таблицы SQLite не даёт (#54)
                id TEXT PRIMARY KEY NOT NULL,
                name TEXT NOT NULL,
                scope TEXT NOT NULL,
                cwd TEXT NOT NULL,
                model TEXT NOT NULL,
                system_prompt TEXT DEFAULT '',
                prompt_overlay TEXT,
                status TEXT DEFAULT 'starting',
                session_id TEXT,
                provider_cost_baseline_usd REAL DEFAULT 0.0,
                cost_usd REAL DEFAULT 0.0,
                worktree_path TEXT,
                spawn_repo_path TEXT NOT NULL DEFAULT '',
                spawn_git_common_dir TEXT NOT NULL DEFAULT '',
                branch TEXT,
                base_branch TEXT DEFAULT '',
                needs_switch INTEGER DEFAULT 0,
                is_orchestrator INTEGER DEFAULT 0,
                color TEXT DEFAULT '',
                mcp_servers_custom TEXT DEFAULT '',
                profile TEXT DEFAULT '',
                runtime_handoff TEXT DEFAULT '',
                history_import_source TEXT,
                last_summary TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                finished_at TEXT, cli_pid INTEGER DEFAULT 0, cli_started_at INTEGER DEFAULT 0, context_pct INTEGER DEFAULT 0, context_tokens INTEGER DEFAULT 0, progress_pct INTEGER DEFAULT 0, progress_status TEXT DEFAULT '', backend_type TEXT DEFAULT 'claude', task_id TEXT DEFAULT '', description TEXT DEFAULT '', cost_usd_cached REAL DEFAULT 0.0, context_cost REAL DEFAULT 0.0, cost_reset_v1 INTEGER DEFAULT 0, total_turns INTEGER DEFAULT 0, total_input_tokens INTEGER DEFAULT 0, total_output_tokens INTEGER DEFAULT 0, total_cache_read_tokens INTEGER DEFAULT 0, total_cache_create_tokens INTEGER DEFAULT 0, total_tool_calls INTEGER DEFAULT 0, template_hash TEXT DEFAULT '', disabled_tools TEXT DEFAULT '[]', role TEXT DEFAULT 'worker', parent_id TEXT DEFAULT '', parent_name TEXT DEFAULT '', pipeline TEXT DEFAULT '', owned_dirs TEXT DEFAULT '', tg_topic INTEGER DEFAULT 0, session_id_history TEXT DEFAULT '[]', effort TEXT DEFAULT '',
                effort_pinned INTEGER NOT NULL DEFAULT 0,
                persistent_deadline_at REAL,
                codex_speed TEXT NOT NULL DEFAULT 'standard',
                pulse_run_id TEXT,
                UNIQUE(name, scope)
            );

CREATE TABLE session_model_reasons (
                session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
                model TEXT NOT NULL,
                reason TEXT NOT NULL,
                claude_profile_surface TEXT
            );

CREATE TABLE subagents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                task_id TEXT NOT NULL,
                sdk_session_id TEXT DEFAULT '',
                tool_use_id TEXT DEFAULT '',
                description TEXT DEFAULT '',
                task_type TEXT DEFAULT '',
                status TEXT DEFAULT 'running',
                total_tokens INTEGER DEFAULT 0,
                tool_uses INTEGER DEFAULT 0,
                duration_ms INTEGER DEFAULT 0,
                last_tool_name TEXT DEFAULT '',
                output_file TEXT DEFAULT '',
                summary TEXT DEFAULT '',
                raw_json TEXT DEFAULT '',
                started_at TEXT NOT NULL,
                ended_at TEXT,
                UNIQUE(session_id, task_id)
            );

CREATE TABLE session_checklists (
                session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                task_id TEXT NOT NULL DEFAULT '',
                items_json TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(session_id, task_id)
            );

CREATE TABLE checklist_step_metrics (
                session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                task_id TEXT NOT NULL DEFAULT '',
                step_id TEXT NOT NULL,
                step_text TEXT NOT NULL,
                estimate_minutes REAL,
                actual_seconds REAL,
                active_since REAL,
                model TEXT NOT NULL DEFAULT '',
                project TEXT NOT NULL DEFAULT '',
                completed_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                PRIMARY KEY(session_id, task_id, step_id)
            );
CREATE INDEX idx_checklist_step_metrics_completed
                ON checklist_step_metrics(completed_at) WHERE completed_at!='';

CREATE TABLE checklist_turns (
                turn_key TEXT PRIMARY KEY,
                session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                task_id TEXT NOT NULL DEFAULT '',
                turn_gen INTEGER NOT NULL,
                started_at TEXT NOT NULL,
                reminded_at TEXT NOT NULL DEFAULT '',
                updated_after_reminder_at TEXT NOT NULL DEFAULT ''
            );
CREATE INDEX idx_checklist_turns_reminders
                ON checklist_turns(reminded_at) WHERE reminded_at!='';

CREATE TABLE task_projection_meta(singleton INTEGER PRIMARY KEY CHECK(singleton=1), git_head TEXT NOT NULL);

CREATE TABLE test_lock (
                scope TEXT PRIMARY KEY,
                holder TEXT NOT NULL,
                holder_session_id TEXT NOT NULL DEFAULT '',
                reason TEXT DEFAULT '',
                acquired_at TEXT NOT NULL
            );

CREATE TABLE tg_file_chat_leases (
                chat_id INTEGER PRIMARY KEY,
                generation INTEGER NOT NULL CHECK(generation > 0),
                owner_token TEXT NOT NULL,
                lease_expires_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

CREATE TABLE tg_file_deliveries (
                accept_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL UNIQUE,
                schema_version INTEGER NOT NULL,
                source_session_id TEXT,
                source_name TEXT NOT NULL,
                source_scope TEXT NOT NULL,
                source_path TEXT NOT NULL,
                original_name TEXT NOT NULL,
                snapshot_path TEXT NOT NULL,
                size_bytes INTEGER NOT NULL CHECK(size_bytes > 0 AND size_bytes <= 2097152000),
                content_sha256 TEXT NOT NULL CHECK(length(content_sha256) = 64),
                caption TEXT NOT NULL,
                outbound_caption TEXT NOT NULL,
                as_document INTEGER NOT NULL CHECK(as_document IN (0,1)),
                payload_hash TEXT NOT NULL CHECK(length(payload_hash) = 64),
                orch_name TEXT,
                batch_id TEXT,
                batch_index INTEGER,
                batch_group INTEGER,
                batch_kind TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                snapshot_deleted_at TEXT,
                quarantined_at TEXT
            );

CREATE TABLE tg_file_delivery_targets (
                event_id TEXT NOT NULL REFERENCES tg_file_deliveries(event_id) ON DELETE CASCADE,
                target_kind TEXT NOT NULL CHECK(target_kind IN ('primary','mirror')),
                chat_id INTEGER NOT NULL,
                thread_id INTEGER,
                state TEXT NOT NULL CHECK(state IN
                    ('QUEUED','SUBMITTING','SENT','FAILED_BEFORE_SUBMIT','FAILED','UNKNOWN')),
                message_id INTEGER,
                attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count >= 0),
                lease_generation INTEGER NOT NULL DEFAULT 0 CHECK(lease_generation >= 0),
                error_json TEXT,
                submitted_at TEXT,
                sent_at TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(event_id, target_kind)
            );

CREATE TABLE tg_file_delivery_failure_notices (
                event_id TEXT PRIMARY KEY,
                source_session_id TEXT NOT NULL,
                file_name TEXT NOT NULL,
                error_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                delivered_at TEXT
            );

CREATE TABLE tm_projects (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                prefix TEXT NOT NULL DEFAULT 'TASK',
                scope TEXT UNIQUE,
                yougile_project_id TEXT,
                yougile_board_id TEXT,
                yougile_enabled INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL, canonical_id TEXT NOT NULL DEFAULT '',
                UNIQUE(prefix)
            );

CREATE TABLE tm_task_reservations (
                task_id INTEGER PRIMARY KEY REFERENCES tm_tasks(id) ON DELETE CASCADE,
                operation_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                session_id TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

CREATE TABLE tm_tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                par_number INTEGER NOT NULL,
                ref_prefix TEXT NOT NULL DEFAULT '',
                stable_id TEXT NOT NULL DEFAULT '',
                task_revision TEXT NOT NULL DEFAULT '',
                task_commit TEXT NOT NULL DEFAULT '',
                project_id TEXT NOT NULL REFERENCES tm_projects(id),
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                price_rub INTEGER NOT NULL DEFAULT 0 CHECK (price_rub >= 0),
                status TEXT NOT NULL DEFAULT 'backlog',
                assignee TEXT NOT NULL DEFAULT '',
                sync_revision INTEGER NOT NULL DEFAULT 0,
                worker_session_id TEXT,
                git_commits TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT,
                acceptance_command TEXT NOT NULL DEFAULT '',
                acceptance_oracle_json TEXT NOT NULL DEFAULT '{}', priority INTEGER NOT NULL DEFAULT 2,
                tags TEXT NOT NULL DEFAULT '[]',
                CHECK (status IN ('backlog','new','in_progress','done','paid','cancelled'))
            );

CREATE TABLE tool_errors (
                id INTEGER PRIMARY KEY,
                ts TEXT DEFAULT CURRENT_TIMESTAMP,
                session_name TEXT,
                scope TEXT,
                tool_name TEXT,
                error_text TEXT,
                runtime TEXT NOT NULL DEFAULT 'unknown',
                tool_use_id TEXT NOT NULL DEFAULT ''
            );

CREATE TABLE turn_usage (
                id INTEGER PRIMARY KEY,
                event_id TEXT NOT NULL UNIQUE,
                invocation_id TEXT,
                invocation_events INTEGER,
                invocation_exclusion TEXT,
                ts TEXT NOT NULL,
                session_id TEXT NOT NULL,
                scope TEXT NOT NULL DEFAULT '',
                task_id TEXT NOT NULL DEFAULT '',
                runtime TEXT NOT NULL,
                model TEXT NOT NULL,
                ok INTEGER NOT NULL,
                stop_reason TEXT NOT NULL,
                billing_mode TEXT NOT NULL DEFAULT 'subscription',
                cost_usd REAL,
                cost_unaccounted INTEGER NOT NULL DEFAULT 0,
                input_tokens INTEGER NOT NULL,
                output_tokens INTEGER NOT NULL,
                cache_read_tokens INTEGER NOT NULL,
                cache_create_tokens INTEGER NOT NULL,
                quota_five_hour_pct REAL,
                quota_seven_day_pct REAL,
                quota_primary_pct REAL,
                quota_sampled_at TEXT,
                turn_duration_ms INTEGER,
                api_duration_ms INTEGER,
                reasoning_tokens INTEGER,
                duration_basis TEXT,
                provider_api_duration_ms INTEGER,
                model_estimate_duration_ms INTEGER,
                tool_duration_sum_ms INTEGER,
                tool_union_duration_ms INTEGER,
                tool_intervals_count INTEGER,
                tool_intervals_missing INTEGER,
                source_records_json TEXT NOT NULL DEFAULT '[]',
                codex_speed TEXT,
                runtime_turn_ref TEXT,
                pulse_run_id TEXT
            );

CREATE TABLE claude_history_usage_messages (
                message_id TEXT PRIMARY KEY,
                day TEXT NOT NULL,
                project TEXT NOT NULL,
                model TEXT NOT NULL,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                cache_write_tokens INTEGER NOT NULL DEFAULT 0
            );

CREATE INDEX idx_claude_history_usage_day_project
                ON claude_history_usage_messages(day, project, model);

CREATE TABLE undelivered_facts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                dedupe_key TEXT NOT NULL,
                text TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(session_id, dedupe_key)
            );

CREATE TABLE usage_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                five_hour_pct REAL DEFAULT 0,
                seven_day_pct REAL DEFAULT 0,
                five_hour_resets_at TEXT,
                seven_day_resets_at TEXT,
                total_cost_usd REAL DEFAULT 0,
                active_agents INTEGER DEFAULT 0,
                provider_usage TEXT NOT NULL DEFAULT '{}'
            );

CREATE TABLE voice_costs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                session_name TEXT NOT NULL,
                scope TEXT NOT NULL,
                duration_sec REAL NOT NULL,
                cost_usd REAL NOT NULL,
                model TEXT NOT NULL DEFAULT 'nova-3',
                file_id TEXT NOT NULL
            );

CREATE TABLE owner_activity_events (
                event_id TEXT PRIMARY KEY,
                kind TEXT NOT NULL CHECK(kind IN ('message', 'presence')),
                event_type TEXT NOT NULL DEFAULT '',
                ts TEXT NOT NULL,
                start_ts TEXT NOT NULL,
                end_ts TEXT NOT NULL,
                session_id TEXT NOT NULL DEFAULT '',
                scope TEXT NOT NULL DEFAULT '',
                tab_token TEXT NOT NULL DEFAULT '',
                visible INTEGER,
                focused INTEGER,
                last_input_at TEXT,
                content_length INTEGER NOT NULL DEFAULT 0 CHECK(content_length >= 0),
                voice_duration_sec REAL NOT NULL DEFAULT 0 CHECK(voice_duration_sec >= 0),
                source TEXT NOT NULL CHECK(source IN ('message', 'presence', 'estimated')),
                estimated INTEGER NOT NULL DEFAULT 0 CHECK(estimated IN (0, 1)),
                created_at TEXT NOT NULL
            );

CREATE INDEX idx_artifacts_expiry
                ON artifacts(state, expires_at);

CREATE INDEX idx_bg_jobs_scope ON bg_jobs(target_scope, status);

CREATE INDEX idx_bg_jobs_session ON bg_jobs(target_session_id, status);

CREATE INDEX idx_dashboard_voice_state
                ON dashboard_voice_transcriptions(state, created_at);

CREATE INDEX idx_fan_members_child
                ON fan_members(child, fan_id);

CREATE INDEX idx_initial_deliveries_scope_state_created
                ON initial_deliveries(scope, state, created_at);

CREATE INDEX idx_logs_event_id
           ON logs(event_id)
           WHERE event_id <> '';

CREATE INDEX idx_logs_session ON logs(session_id, id DESC);

CREATE INDEX idx_logs_status ON logs(session_id, ts) WHERE type='status';

CREATE INDEX idx_mailbox_pending
                ON mailbox(recipient, scope) WHERE delivered_at IS NULL;

CREATE UNIQUE INDEX idx_merge_operations_active_session
                ON merge_operations(session_id)
                WHERE resolved_at IS NULL
                  AND state IN ('PENDING','RUNNING','PARTIAL','UNKNOWN');

CREATE INDEX idx_merge_operations_recovery
                ON merge_operations(state, operation_id)
                WHERE state IN ('PENDING','RUNNING');

CREATE INDEX idx_merge_operations_fingerprint
                ON merge_operations(dedupe_fingerprint);

CREATE INDEX idx_merge_operations_request
                ON merge_operations(session_id, request_hash, finished_at);

CREATE INDEX idx_message_deliveries_source_seq
                ON message_deliveries(source_session_id, accept_seq);

CREATE INDEX idx_message_deliveries_target_seq
                ON message_deliveries(target_session_id, accept_seq);

CREATE INDEX idx_tg_file_delivery_failure_notices_pending
                ON tg_file_delivery_failure_notices(created_at)
                WHERE delivered_at IS NULL;

CREATE INDEX idx_or_attempts_day ON openrouter_attempts(day);

CREATE INDEX idx_or_attempts_ts ON openrouter_attempts(ts);

CREATE INDEX idx_restart_inbox_pending
                ON restart_inbox(id) WHERE delivered_at IS NULL AND failed_at IS NULL;

CREATE INDEX idx_review_receipts_artifact
                ON review_receipts(artifact_path, round);

CREATE INDEX idx_review_verification_budget
                ON review_receipts(scope, task_stable_id, contract_revision, contract_digest)
                WHERE verification_kind<>'';



CREATE INDEX idx_runtime_handoff_attempts_handoff
                ON runtime_handoff_attempts(handoff_id, attempt_no);

CREATE UNIQUE INDEX idx_runtime_handoffs_live_session
                ON runtime_handoffs(session_id)
                WHERE status IN (
                    'prepared', 'target_staged', 'ingress_validated',
                    'capability_validated', 'source_released'
                );

CREATE INDEX idx_sessions_scope ON sessions(scope, is_orchestrator, status);

CREATE INDEX idx_subagents_session ON subagents(session_id);

CREATE INDEX idx_tg_file_deliveries_batch ON tg_file_deliveries(batch_id, batch_group, batch_index);

CREATE INDEX idx_tg_file_deliveries_source_seq
                ON tg_file_deliveries(source_session_id, accept_seq);

CREATE INDEX idx_tg_file_targets_chat_state
                ON tg_file_delivery_targets(chat_id, state, event_id);

CREATE INDEX idx_tm_tasks_project ON tm_tasks(project_id, status);

CREATE UNIQUE INDEX idx_tm_tasks_ref ON tm_tasks(project_id, ref_prefix, par_number);

CREATE UNIQUE INDEX idx_tm_tasks_stable_id ON tm_tasks(stable_id) WHERE stable_id<>'';

CREATE INDEX idx_tm_tasks_status ON tm_tasks(status);

CREATE UNIQUE INDEX idx_tool_errors_identity
           ON tool_errors(runtime, tool_use_id)
           WHERE tool_use_id <> '';

CREATE INDEX idx_turn_usage_session ON turn_usage(session_id, ts);

CREATE INDEX idx_turn_usage_ts ON turn_usage(ts);

CREATE INDEX idx_usage_ts ON usage_snapshots(ts);

CREATE INDEX idx_owner_activity_ts ON owner_activity_events(ts, kind);

CREATE INDEX idx_owner_activity_range ON owner_activity_events(start_ts, end_ts, scope);

CREATE INDEX idx_owner_activity_tab ON owner_activity_events(tab_token, ts);

CREATE UNIQUE INDEX uq_review_receipts_artifact_round
                ON review_receipts(artifact_path, round)
                WHERE round IS NOT NULL;

CREATE UNIQUE INDEX uq_review_receipts_open_task_run_session ON review_receipts(session_id) WHERE subject_kind='task_run' AND status='requested';

CREATE UNIQUE INDEX uq_review_receipts_open_task_run_task ON review_receipts(scope, task_stable_id) WHERE subject_kind='task_run' AND status='requested' AND task_stable_id<>'';

CREATE TRIGGER sessions_id_required_insert
        BEFORE INSERT ON sessions
        WHEN NEW.id IS NULL OR TRIM(NEW.id) = ''
        BEGIN SELECT RAISE(ABORT, 'sessions.id must be non-empty'); END;

CREATE TRIGGER sessions_id_required_update
        BEFORE UPDATE OF id ON sessions
        WHEN NEW.id IS NULL OR TRIM(NEW.id) = ''
        BEGIN SELECT RAISE(ABORT, 'sessions.id must be non-empty'); END;

-- Always-on additive schema (also applied to existing version-3 databases).
CREATE INDEX IF NOT EXISTS idx_merge_operations_finished
 ON merge_operations(finished_at) WHERE state = 'SUCCEEDED';
CREATE INDEX IF NOT EXISTS idx_review_receipts_completed ON review_receipts(completed_at);

CREATE TABLE IF NOT EXISTS timers (
 id TEXT PRIMARY KEY, recipient TEXT NOT NULL, scope TEXT NOT NULL, kind TEXT NOT NULL,
 body TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'active', next_due_at REAL NOT NULL,
 interval_seconds REAL, cron_expr TEXT NOT NULL DEFAULT '', timezone_name TEXT NOT NULL DEFAULT 'UTC',
 max_fires INTEGER, fire_count INTEGER NOT NULL DEFAULT 0,
 cancel_on_sender TEXT NOT NULL DEFAULT '', cancel_on_scope TEXT NOT NULL DEFAULT '',
 cancel_on_owner_reply INTEGER NOT NULL DEFAULT 0,
 cancelled_reason TEXT NOT NULL DEFAULT '', idempotency_key TEXT,
 created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_timers_due ON timers(state, next_due_at);
CREATE INDEX IF NOT EXISTS idx_timers_active_session ON timers(recipient, scope, kind)
 WHERE state='active';
CREATE UNIQUE INDEX IF NOT EXISTS idx_timers_idempotency ON timers(recipient, scope, idempotency_key)
 WHERE idempotency_key IS NOT NULL AND idempotency_key != '';
CREATE UNIQUE INDEX IF NOT EXISTS idx_mailbox_idempotency ON mailbox(recipient, scope, idempotency_key)
 WHERE idempotency_key IS NOT NULL AND idempotency_key != '';
CREATE TABLE IF NOT EXISTS outbox_messages (
 id TEXT PRIMARY KEY, recipient TEXT NOT NULL, scope TEXT NOT NULL,
 channel TEXT NOT NULL, target TEXT NOT NULL, body TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'pending', urgent INTEGER NOT NULL DEFAULT 0,
 min_interval_seconds REAL NOT NULL DEFAULT 2, quiet_start_hour INTEGER, quiet_end_hour INTEGER,
 timezone_name TEXT NOT NULL DEFAULT 'UTC', dedupe_key TEXT NOT NULL DEFAULT '',
 content_fingerprint TEXT NOT NULL, dedupe_window_seconds REAL NOT NULL DEFAULT 86400,
 attempts INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL DEFAULT 5,
 next_attempt_at REAL NOT NULL, lease_until REAL, last_error TEXT NOT NULL DEFAULT '',
 created_at REAL NOT NULL, sent_at REAL
);
CREATE INDEX IF NOT EXISTS idx_outbox_due ON outbox_messages(state, next_attempt_at);
CREATE TABLE IF NOT EXISTS outbox_said_ledger (
 id TEXT PRIMARY KEY, channel TEXT NOT NULL, target TEXT NOT NULL, dedupe_key TEXT NOT NULL,
 content_fingerprint TEXT NOT NULL, said_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_outbox_said ON outbox_said_ledger(channel, target, said_at);
CREATE TABLE IF NOT EXISTS deferred_approvals (
 id TEXT PRIMARY KEY, recipient TEXT NOT NULL, scope TEXT NOT NULL, action TEXT NOT NULL,
 summary TEXT NOT NULL, payload TEXT NOT NULL, risk_level TEXT NOT NULL, context_note TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'pending', expires_at REAL NOT NULL, created_at REAL NOT NULL,
 decided_at REAL, decision_note TEXT NOT NULL DEFAULT '', decided_by TEXT NOT NULL DEFAULT '',
 idempotency_key TEXT
);
CREATE INDEX IF NOT EXISTS idx_approvals_pending ON deferred_approvals(state, expires_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_approvals_idempotency ON deferred_approvals(recipient, scope, idempotency_key)
 WHERE idempotency_key IS NOT NULL AND idempotency_key != '';
CREATE TABLE IF NOT EXISTS dreaming_runs (
 id INTEGER PRIMARY KEY AUTOINCREMENT, target_kind TEXT NOT NULL, target_ref TEXT NOT NULL,
 source_hash TEXT NOT NULL, output_ref TEXT NOT NULL, created_at REAL NOT NULL,
 UNIQUE(target_kind, target_ref, source_hash)
);

CREATE TRIGGER IF NOT EXISTS always_on_cancel_mailbox AFTER INSERT ON mailbox
 WHEN COALESCE(json_extract(NEW.origin_detail, '$.subtype'), '') != 'timer'
 BEGIN
 UPDATE timers SET state='cancelled', cancelled_reason='auto_cancelled_by_inbound:' || NEW.sender,
 updated_at=CAST(strftime('%s','now') AS REAL)
 WHERE state='active' AND kind='follow_up' AND recipient=NEW.recipient AND scope=NEW.scope
 AND (cancel_on_sender != '' OR cancel_on_scope != '')
 AND (cancel_on_sender IN ('', '*', 'any') OR
      instr(',' || replace(cancel_on_sender, ' ', '') || ',', ',' || NEW.sender || ',') > 0)
 AND (cancel_on_scope IN ('', '*', 'any') OR cancel_on_scope=NEW.scope);
 END;

CREATE TRIGGER IF NOT EXISTS always_on_cancel_message_deliveries AFTER INSERT ON message_deliveries
 WHEN COALESCE(json_extract(NEW.origin_detail, '$.subtype'), '') != 'timer'
 BEGIN
 UPDATE timers SET state='cancelled', cancelled_reason='auto_cancelled_by_inbound:' || NEW.source_name,
 updated_at=CAST(strftime('%s','now') AS REAL)
 WHERE state='active' AND kind='follow_up' AND recipient=NEW.target_name AND scope=NEW.target_scope
 AND (cancel_on_sender != '' OR cancel_on_scope != '')
 AND (cancel_on_sender IN ('', '*', 'any') OR
      instr(',' || replace(cancel_on_sender, ' ', '') || ',', ',' || NEW.source_name || ',') > 0)
 AND (cancel_on_scope IN ('', '*', 'any') OR cancel_on_scope=NEW.target_scope);
 END;

CREATE TABLE IF NOT EXISTS runtime_attachments (
 session_id TEXT PRIMARY KEY,
 runtime_kind TEXT NOT NULL,
 turn_ref TEXT NOT NULL,
 phase TEXT NOT NULL,
 payload_json TEXT NOT NULL DEFAULT '{}',
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runtime_attachments_kind_phase
 ON runtime_attachments(runtime_kind, phase);

CREATE UNIQUE INDEX IF NOT EXISTS idx_logs_runtime_event
 ON logs(session_id, event_id) WHERE event_id LIKE 'rt:%';

CREATE UNIQUE INDEX IF NOT EXISTS idx_turn_usage_runtime_ref
 ON turn_usage(runtime_turn_ref) WHERE runtime_turn_ref IS NOT NULL AND runtime_turn_ref != '';

CREATE TABLE IF NOT EXISTS runtime_event_receipts (
 turn_ref TEXT NOT NULL,
 seq INTEGER NOT NULL,
 event_id TEXT NOT NULL,
 payload_hash TEXT NOT NULL,
 committed_at TEXT NOT NULL,
 PRIMARY KEY (turn_ref, seq)
);

-- Web read synchronization. Included in the online additive migration above.
CREATE TABLE IF NOT EXISTS tg_read_state (
 chat_id INTEGER NOT NULL, topic_id INTEGER NOT NULL,
 last_marked_msg_id INTEGER NOT NULL DEFAULT 0,
 retry_not_before REAL NOT NULL DEFAULT 0,
 PRIMARY KEY(chat_id, topic_id)
);

CREATE TABLE IF NOT EXISTS tg_read_streams (
 session_id TEXT NOT NULL, chat_id INTEGER NOT NULL, topic_id INTEGER NOT NULL,
 through_id INTEGER NOT NULL,
 PRIMARY KEY(session_id, chat_id, topic_id)
);

-- A log or one durable file target. Zero log_id denotes an unbound file.
CREATE TABLE IF NOT EXISTS tg_read_deliveries (
 id INTEGER PRIMARY KEY,
 session_id TEXT NOT NULL, chat_id INTEGER NOT NULL, topic_id INTEGER NOT NULL,
 source TEXT NOT NULL, log_id INTEGER NOT NULL, ack_id INTEGER NOT NULL,
 attention_id INTEGER NOT NULL DEFAULT 0,
 generation INTEGER NOT NULL DEFAULT 1,
 before_msg_id INTEGER NOT NULL,
 first_msg_id INTEGER NOT NULL DEFAULT 0, last_msg_id INTEGER NOT NULL DEFAULT 0,
 complete INTEGER NOT NULL DEFAULT 0, covered INTEGER NOT NULL DEFAULT 0,
 owner_epoch TEXT NOT NULL DEFAULT '',
 attempt_state TEXT NOT NULL DEFAULT 'legacy',
 UNIQUE(session_id, chat_id, topic_id, source)
);
CREATE INDEX IF NOT EXISTS idx_tg_read_range
 ON tg_read_deliveries(chat_id, topic_id, last_msg_id);
CREATE INDEX IF NOT EXISTS idx_tg_read_pending
 ON tg_read_deliveries(chat_id, topic_id, before_msg_id) WHERE complete=0;
CREATE INDEX IF NOT EXISTS idx_tg_read_open_log
 ON tg_read_deliveries(session_id, chat_id, topic_id, ack_id) WHERE covered=0;
CREATE INDEX IF NOT EXISTS idx_tg_read_open_message
 ON tg_read_deliveries(chat_id, topic_id, first_msg_id) WHERE covered=0;
CREATE INDEX IF NOT EXISTS idx_tg_read_open_end
 ON tg_read_deliveries(chat_id, topic_id, last_msg_id) WHERE covered=0;

CREATE TABLE IF NOT EXISTS tg_read_parts (
 delivery_id INTEGER NOT NULL REFERENCES tg_read_deliveries(id),
 message_id INTEGER NOT NULL, kind TEXT NOT NULL,
 PRIMARY KEY(delivery_id, message_id)
);

-- Cosmetic bubbles have no independent read frontier.
CREATE TABLE IF NOT EXISTS tg_read_progress (
 session_id TEXT NOT NULL, chat_id INTEGER NOT NULL, topic_id INTEGER NOT NULL,
 first_log_id INTEGER NOT NULL, through_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
 PRIMARY KEY(session_id, chat_id, topic_id, message_id)
);

-- Inbox evidence is independent of outbound marks and their covered flag.
CREATE TABLE IF NOT EXISTS tg_read_inbox (
 session_id TEXT NOT NULL, chat_id INTEGER NOT NULL, topic_id INTEGER NOT NULL,
 checked_id INTEGER NOT NULL, tg_read_log_id INTEGER NOT NULL DEFAULT 0,
 read_inbox_max_id INTEGER NOT NULL DEFAULT 0, top_message INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(session_id, chat_id, topic_id)
);
CREATE INDEX IF NOT EXISTS idx_tg_read_inbox_log
 ON tg_read_deliveries(session_id, chat_id, topic_id, ack_id);
CREATE INDEX IF NOT EXISTS idx_tg_read_unbound
 ON tg_read_deliveries(chat_id, topic_id) WHERE ack_id=0;
CREATE INDEX IF NOT EXISTS idx_tg_read_retry ON tg_read_state(retry_not_before);
CREATE TABLE IF NOT EXISTS tg_read_poll_clock (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), next_at REAL NOT NULL
);

-- Late groups, replays and old futures invalidate proof for the next advance.
-- A previously published dashboard cursor never moves backwards.
CREATE TRIGGER IF NOT EXISTS tg_read_inbox_late_insert AFTER INSERT ON tg_read_deliveries
 WHEN NEW.ack_id>0
 BEGIN
 UPDATE tg_read_inbox SET checked_id=NEW.ack_id-1
 WHERE session_id=NEW.session_id AND chat_id=NEW.chat_id AND topic_id=NEW.topic_id
 AND checked_id>=NEW.ack_id;
 END;
CREATE TRIGGER IF NOT EXISTS tg_read_inbox_late_update
 AFTER UPDATE OF ack_id, complete, last_msg_id ON tg_read_deliveries
 WHEN NEW.ack_id>0
 BEGIN
 UPDATE tg_read_inbox SET checked_id=NEW.ack_id-1
 WHERE session_id=NEW.session_id AND chat_id=NEW.chat_id AND topic_id=NEW.topic_id
 AND checked_id>=NEW.ack_id;
 END;

CREATE INDEX IF NOT EXISTS idx_tg_read_answer
 ON tg_read_deliveries(session_id, chat_id, topic_id, ack_id)
 WHERE log_id=ack_id AND source='log:'||log_id AND complete=1 AND first_msg_id>0;

CREATE TABLE IF NOT EXISTS pulse_policy (
 project_id TEXT PRIMARY KEY, approved_scope TEXT NOT NULL, binding_rev INTEGER NOT NULL DEFAULT 1,
 target_session_id TEXT NOT NULL, mode TEXT NOT NULL DEFAULT 'watch' CHECK(mode IN ('watch','drive')),
 state TEXT NOT NULL DEFAULT 'disabled' CHECK(state IN ('disabled','shadow','paused')),
 paused_by TEXT CHECK(paused_by IN ('owner','stop','breaker')), pause_reason TEXT NOT NULL DEFAULT '',
 generation INTEGER NOT NULL DEFAULT 1, config_json TEXT NOT NULL DEFAULT '{}',
 next_probe_at TEXT, wake_not_before TEXT, backoff_level INTEGER NOT NULL DEFAULT 0, lease_until TEXT,
 cursor_json TEXT NOT NULL DEFAULT '{}', pending_json TEXT NOT NULL DEFAULT '[]',
 no_progress_streak INTEGER NOT NULL DEFAULT 0, source_errors_json TEXT NOT NULL DEFAULT '{}',
 stale_projection_streak INTEGER NOT NULL DEFAULT 0, last_credited_at TEXT, updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pulse_due ON pulse_policy(state,next_probe_at);
CREATE TABLE IF NOT EXISTS pulse_runs (
 id TEXT PRIMARY KEY, project_id TEXT NOT NULL, generation INTEGER NOT NULL, decision_seq INTEGER NOT NULL,
 state TEXT NOT NULL, signal_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, started_at TEXT,
 settle_by TEXT, settled_at TEXT, outcome TEXT NOT NULL DEFAULT '', meta_json TEXT NOT NULL DEFAULT '{}',
 UNIQUE(project_id,generation,decision_seq)
);
CREATE TABLE IF NOT EXISTS pulse_evidence (
 id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL, objective_id TEXT NOT NULL,
 milestone_id TEXT NOT NULL, source TEXT NOT NULL, evidence_id TEXT NOT NULL, run_id TEXT NOT NULL,
 observed_at TEXT NOT NULL, UNIQUE(project_id,objective_id,milestone_id), UNIQUE(project_id,source,evidence_id)
);
