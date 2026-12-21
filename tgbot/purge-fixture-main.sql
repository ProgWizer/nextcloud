CREATE TABLE drafts (
                id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                source_name TEXT NOT NULL,
                approved_text TEXT NOT NULL,
                created_at INTEGER NOT NULL
            , source_recording_name TEXT NOT NULL DEFAULT '', source_kind TEXT NOT NULL DEFAULT 'meeting');
CREATE TABLE items (
                id TEXT PRIMARY KEY,
                draft_id TEXT NOT NULL REFERENCES drafts(id),
                kind TEXT NOT NULL CHECK(kind IN ('task', 'wiki', 'event')),
                position INTEGER NOT NULL,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK(status IN ('pending', 'publishing', 'done', 'rejected', 'attention')),
                resource_url TEXT,
                error_hint TEXT,
                updated_at INTEGER NOT NULL
            , deleted_at INTEGER);
CREATE INDEX items_by_draft ON items(draft_id, position);
CREATE TABLE edit_requests (
                user_id INTEGER PRIMARY KEY,
                item_id TEXT NOT NULL REFERENCES items(id),
                field TEXT NOT NULL,
                created_at INTEGER NOT NULL
            , value_json TEXT, confirmation_token TEXT);
CREATE TABLE api_approvals (
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                source_name TEXT NOT NULL,
                approved_text TEXT NOT NULL,
                mode TEXT NOT NULL CHECK(mode IN ('meeting', 'task')),
                created_at INTEGER NOT NULL,
                consumed_at INTEGER
            , source_recording_name TEXT NOT NULL DEFAULT '');
CREATE INDEX approvals_by_user ON api_approvals(user_id, created_at);
CREATE TABLE processing_metrics (
                audio_seconds REAL NOT NULL,
                wall_seconds REAL NOT NULL,
                created_at INTEGER NOT NULL
            );
CREATE TABLE materials (
                id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                source_name TEXT NOT NULL,
                kind TEXT NOT NULL CHECK(kind IN ('meeting','voice_card','text_card')),
                status TEXT NOT NULL DEFAULT 'received',
                raw_text TEXT NOT NULL DEFAULT '',
                checked_text TEXT NOT NULL DEFAULT '',
                policy_hash TEXT,
                duration REAL,
                failure_stage TEXT,
                cloud_saved INTEGER NOT NULL DEFAULT 0,
                generation_state TEXT NOT NULL DEFAULT 'ready'
                    CHECK(generation_state IN ('ready','generating','done','attention')),
                draft_id TEXT REFERENCES drafts(id),
                protocol_text TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            , recording_name TEXT NOT NULL DEFAULT '', transcript_name TEXT NOT NULL DEFAULT '', cloud_access INTEGER NOT NULL DEFAULT 0, checked_name TEXT NOT NULL DEFAULT '', text_intent TEXT NOT NULL DEFAULT 'task', generation_nonce TEXT, capture_partial INTEGER NOT NULL DEFAULT 0, capture_reason TEXT, storage_folder TEXT NOT NULL DEFAULT '');
CREATE INDEX materials_by_owner ON materials(user_id,created_at);
CREATE TABLE input_modes (
                user_id INTEGER PRIMARY KEY,
                mode TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
CREATE TABLE pending_uploads (
                id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                file_id TEXT NOT NULL,
                filename TEXT NOT NULL,
                file_size INTEGER,
                claimed INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL
            , submission_key TEXT, source_sent_at INTEGER);
CREATE TABLE object_choices (
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                item_id TEXT NOT NULL REFERENCES items(id),
                kind TEXT NOT NULL,
                value_json TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
CREATE TABLE object_actions (
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                resource_json TEXT NOT NULL,
                value_json TEXT NOT NULL,
                phase TEXT NOT NULL DEFAULT 'ready',
                created_at INTEGER NOT NULL
            );
CREATE TABLE media_jobs (
                material_id TEXT PRIMARY KEY REFERENCES materials(id),
                user_id INTEGER NOT NULL,
                submission_key TEXT NOT NULL UNIQUE,
                chat_id INTEGER NOT NULL,
                status_message_id INTEGER,
                file_id TEXT NOT NULL,
                file_size INTEGER,
                source_recording_name TEXT NOT NULL DEFAULT '',
                original_filename TEXT NOT NULL,
                stamp TEXT NOT NULL,
                recording_target TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'queued'
                    CHECK(state IN ('queued','running','done','failed','paused')),
                phase TEXT NOT NULL DEFAULT 'download',
                attempts INTEGER NOT NULL DEFAULT 0,
                claim_token TEXT,
                transcript_json TEXT,
                checked_status TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
CREATE INDEX media_jobs_pending ON media_jobs(state,created_at);
CREATE UNIQUE INDEX pending_upload_receipt ON pending_uploads(submission_key) WHERE submission_key IS NOT NULL;
CREATE TABLE text_receipts (
                submission_key TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                material_id TEXT NOT NULL UNIQUE REFERENCES materials(id)
            );
CREATE TABLE telegram_receipts (
                receipt_key TEXT PRIMARY KEY,
                bot_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                payload_json TEXT,
                phase TEXT NOT NULL DEFAULT 'pending',
                replay_safe INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
CREATE INDEX telegram_receipts_pending ON telegram_receipts(bot_id,phase);
CREATE INDEX telegram_receipts_owner ON telegram_receipts(user_id,phase,created_at);
CREATE TABLE material_checks (
                id TEXT PRIMARY KEY, material_id TEXT NOT NULL REFERENCES materials(id),
                user_id INTEGER NOT NULL, base_version TEXT NOT NULL,
                origin TEXT NOT NULL, candidate TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'preview', chat_id INTEGER,
                created_at INTEGER NOT NULL, result_text TEXT, policy_hash TEXT,
                result_status TEXT, error_code TEXT, receipt TEXT UNIQUE
            , previous_text TEXT, previous_policy_hash TEXT);
CREATE UNIQUE INDEX one_active_material_check
                ON material_checks(material_id) WHERE state IN ('queued','running');
CREATE TABLE material_check_inputs (
                user_id INTEGER PRIMARY KEY, material_id TEXT NOT NULL REFERENCES materials(id),
                base_version TEXT NOT NULL, created_at INTEGER NOT NULL
            );
CREATE TABLE task_snapshots (
                board_id INTEGER NOT NULL,card_id INTEGER NOT NULL,stack_id INTEGER NOT NULL,
                payload_json TEXT NOT NULL,role_state TEXT NOT NULL,observed_at INTEGER NOT NULL,
                PRIMARY KEY(board_id,card_id)
            );
CREATE TABLE task_roles (
                board_id INTEGER NOT NULL,card_id INTEGER NOT NULL,uid TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('assignee','controller')),
                PRIMARY KEY(board_id,card_id,uid,role),
                FOREIGN KEY(board_id,card_id) REFERENCES task_snapshots(board_id,card_id)
            );
CREATE INDEX task_roles_by_person ON task_roles(uid,role,board_id);
CREATE TABLE task_role_sessions (
                id TEXT PRIMARY KEY,user_id INTEGER NOT NULL,target_json TEXT NOT NULL,
                base_version TEXT NOT NULL,users_json TEXT NOT NULL,selected_json TEXT NOT NULL,
                revision INTEGER NOT NULL DEFAULT 0,state TEXT NOT NULL DEFAULT 'open',created_at INTEGER NOT NULL
            );
CREATE TABLE identity_flows (
                id TEXT PRIMARY KEY,telegram_id INTEGER NOT NULL,chat_id INTEGER NOT NULL,
                server TEXT NOT NULL,poll_endpoint TEXT NOT NULL,poll_secret TEXT,
                login_url TEXT NOT NULL,credential_secret TEXT,uid TEXT,display_name TEXT,
                state TEXT NOT NULL DEFAULT 'pending',created_at INTEGER NOT NULL,
                next_poll INTEGER NOT NULL DEFAULT 0
            );
CREATE TABLE personal_task_views(
                user_id INTEGER PRIMARY KEY,filters_json TEXT NOT NULL);
CREATE TABLE personal_task_inputs(
                user_id INTEGER PRIMARY KEY,kind TEXT NOT NULL,value_json TEXT NOT NULL,created_at INTEGER NOT NULL);
CREATE TABLE task_control_history(
                token TEXT PRIMARY KEY,board_id INTEGER NOT NULL,card_id INTEGER NOT NULL,
                actor_uid TEXT NOT NULL,action TEXT NOT NULL,control_json TEXT NOT NULL,confirmed_at INTEGER NOT NULL);
CREATE TABLE calendar_preferences(user_id INTEGER PRIMARY KEY,value_json TEXT NOT NULL);
CREATE TABLE calendar_inputs(user_id INTEGER PRIMARY KEY,kind TEXT NOT NULL,created_at INTEGER NOT NULL);
CREATE TABLE wiki_preferences(user_id INTEGER PRIMARY KEY,scope_id INTEGER);
CREATE TABLE wiki_inputs(user_id INTEGER PRIMARY KEY,created_at INTEGER NOT NULL);
CREATE TABLE project_history_events(
                user_id INTEGER NOT NULL,server TEXT NOT NULL,uid TEXT NOT NULL,
                activity_id INTEGER NOT NULL,kind TEXT NOT NULL,object_id INTEGER NOT NULL,
                occurred_at INTEGER NOT NULL,actor_uid TEXT NOT NULL,subject TEXT NOT NULL,
                observed_at INTEGER NOT NULL, event_board_id INTEGER, subject_display TEXT NOT NULL DEFAULT '',PRIMARY KEY(user_id,server,uid,activity_id,kind,object_id));
CREATE INDEX project_history_period
                ON project_history_events(user_id,server,uid,occurred_at);
CREATE TABLE project_history_scans(
                id INTEGER PRIMARY KEY,user_id INTEGER NOT NULL,server TEXT NOT NULL,uid TEXT NOT NULL,
                observed_at INTEGER NOT NULL,start_at INTEGER NOT NULL,end_at INTEGER NOT NULL,
                oldest_at INTEGER,status TEXT NOT NULL);
CREATE TABLE history_views(user_id INTEGER PRIMARY KEY,value_json TEXT NOT NULL);
CREATE TABLE report_directions(
                user_id INTEGER NOT NULL,server TEXT NOT NULL,uid TEXT NOT NULL,
                board_id INTEGER NOT NULL,label TEXT NOT NULL,
                PRIMARY KEY(user_id,server,uid,board_id));
CREATE TABLE report_views(
                user_id INTEGER NOT NULL,server TEXT NOT NULL,uid TEXT NOT NULL,value_json TEXT NOT NULL,
                PRIMARY KEY(user_id,server,uid));
CREATE TABLE project_summaries(
                server TEXT NOT NULL,board_id INTEGER NOT NULL,collective_id INTEGER NOT NULL,
                stack_id INTEGER NOT NULL,page_id INTEGER,card_id INTEGER,
                revision INTEGER NOT NULL DEFAULT 0,phase TEXT NOT NULL DEFAULT 'ready',token TEXT,
                PRIMARY KEY(server,board_id));
CREATE TABLE project_summary_steps(
                token TEXT NOT NULL,step TEXT NOT NULL,state TEXT NOT NULL,value_json TEXT NOT NULL,
                PRIMARY KEY(token,step));
CREATE TABLE conference_sessions(
            id TEXT PRIMARY KEY,user_id INTEGER NOT NULL,server TEXT NOT NULL,
            actor_uid TEXT NOT NULL,provider TEXT NOT NULL,room_token TEXT NOT NULL,
            room_id INTEGER NOT NULL,call_start INTEGER NOT NULL,board_id INTEGER NOT NULL,
            mode TEXT NOT NULL,phase TEXT NOT NULL,start_token TEXT NOT NULL UNIQUE,
            stop_token TEXT,started_at INTEGER NOT NULL,stopped_at INTEGER,
            ended_observed_at INTEGER,created_at INTEGER NOT NULL,updated_at INTEGER NOT NULL);
CREATE TABLE conference_views(
            token TEXT PRIMARY KEY,user_id INTEGER NOT NULL,server TEXT NOT NULL,
            actor_uid TEXT NOT NULL,value_json TEXT NOT NULL,created_at INTEGER NOT NULL);
CREATE TABLE conference_watches(
            id TEXT PRIMARY KEY,user_id INTEGER NOT NULL,server TEXT NOT NULL,actor_uid TEXT NOT NULL,
            room_token TEXT NOT NULL,room_id INTEGER NOT NULL,call_start INTEGER NOT NULL,
            board_id INTEGER NOT NULL,status TEXT NOT NULL,created_at INTEGER NOT NULL,
            enabled_at INTEGER NOT NULL,stopped_at INTEGER,last_attempt INTEGER,last_success INTEGER,
            last_outcome TEXT,start_token TEXT NOT NULL,
            UNIQUE(user_id,server,actor_uid,room_token,room_id,call_start,board_id));
CREATE UNIQUE INDEX attendance_one_active_project
            ON conference_watches(user_id,server,actor_uid,room_token,room_id,call_start)
            WHERE status='active';
CREATE INDEX attendance_pending ON conference_watches(status,last_attempt);
CREATE TABLE conference_samples(
            id TEXT PRIMARY KEY,watch_id TEXT NOT NULL,started_at INTEGER NOT NULL,
            observed_at INTEGER NOT NULL,source_at INTEGER,outcome TEXT NOT NULL,
            UNIQUE(watch_id,source_at));
CREATE TABLE conference_presence(
            sample_id TEXT NOT NULL,person_uid TEXT NOT NULL,last_ping INTEGER NOT NULL,in_call INTEGER NOT NULL,
            PRIMARY KEY(sample_id,person_uid));
CREATE TABLE conference_imports(
            material_id TEXT PRIMARY KEY REFERENCES materials(id),
            session_id TEXT NOT NULL UNIQUE REFERENCES conference_sessions(id),
            server TEXT NOT NULL, actor_uid TEXT NOT NULL, file_id INTEGER NOT NULL,
            etag TEXT NOT NULL, size INTEGER NOT NULL, project_name TEXT NOT NULL DEFAULT '',
            UNIQUE(server,actor_uid,file_id));
CREATE TABLE telemost_jobs(
                id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, server TEXT NOT NULL,
                actor_uid TEXT NOT NULL, board_id INTEGER NOT NULL, project TEXT NOT NULL,
                room TEXT NOT NULL, state TEXT NOT NULL, created INTEGER NOT NULL,
                material_id TEXT UNIQUE REFERENCES materials(id), failure TEXT,
                cleaned INTEGER NOT NULL DEFAULT 0
            , auto INTEGER NOT NULL DEFAULT 0, partial INTEGER NOT NULL DEFAULT 0, capture_reason TEXT, status_message_id INTEGER, last_notice TEXT);
CREATE UNIQUE INDEX telemost_one_room ON telemost_jobs(room)
                WHERE state IN ('queued', 'submitted');
CREATE TABLE identity_revisions (
                telegram_id INTEGER PRIMARY KEY,revision INTEGER NOT NULL
            );
CREATE TABLE identity_archives (
                id INTEGER PRIMARY KEY AUTOINCREMENT,server TEXT NOT NULL,uid TEXT NOT NULL,
                released_at INTEGER NOT NULL,UNIQUE(server,uid)
            );
CREATE TABLE telemost_inputs(
                receipt_key TEXT PRIMARY KEY,user_id INTEGER NOT NULL,
                run_id TEXT NOT NULL REFERENCES telemost_jobs(id)
            );
CREATE TABLE telegram_keyboards(
            telegram_id INTEGER PRIMARY KEY, revision INTEGER NOT NULL);
CREATE TABLE project_recording_pages(
            server TEXT NOT NULL, actor_uid TEXT NOT NULL, user_id INTEGER NOT NULL,
            board_id INTEGER NOT NULL, collective_id INTEGER NOT NULL, page_id INTEGER NOT NULL,
            PRIMARY KEY(server, actor_uid, board_id, page_id));
CREATE TABLE deck_task_metadata (
            server TEXT NOT NULL, card_id INTEGER NOT NULL, description_hash TEXT NOT NULL,
            managed TEXT NOT NULL, PRIMARY KEY(server, card_id, description_hash)
        );
CREATE TABLE project_recording_blocks(
            server TEXT NOT NULL, actor_uid TEXT NOT NULL, board_id INTEGER NOT NULL, page_id INTEGER NOT NULL,
            body TEXT, pending_body TEXT, before_hash TEXT, after_hash TEXT,
            PRIMARY KEY(server, actor_uid, board_id, page_id));
CREATE TABLE project_wiki_nodes(
            server TEXT NOT NULL, uid TEXT NOT NULL, role TEXT NOT NULL,
            name TEXT NOT NULL, remote_id INTEGER,
            PRIMARY KEY(server, uid, role));
CREATE UNIQUE INDEX project_wiki_page_ids
            ON project_wiki_nodes(server,uid,remote_id) WHERE role<>'section' AND remote_id IS NOT NULL;
CREATE TABLE bookstack_project_books (
            server TEXT NOT NULL, board_id INTEGER NOT NULL, book_id INTEGER NOT NULL,
            updated_at INTEGER NOT NULL, PRIMARY KEY(server, board_id));
CREATE TABLE bookstack_meetings (
            material_id TEXT PRIMARY KEY REFERENCES materials(id),
            server TEXT NOT NULL, board_id INTEGER NOT NULL, book_id INTEGER,
            manual INTEGER NOT NULL DEFAULT 0,
            state TEXT NOT NULL DEFAULT 'awaiting_destination'
                CHECK(state IN ('awaiting_destination','ready','publishing','published','attention')),
            page_id INTEGER, updated_at INTEGER NOT NULL);
CREATE TABLE meeting_project_access (
            server TEXT NOT NULL, board_id INTEGER NOT NULL, folder TEXT NOT NULL,
            actor_user_id INTEGER NOT NULL, checked_at INTEGER NOT NULL,
            PRIMARY KEY(server,board_id));
CREATE TABLE meeting_project_shares (
            server TEXT NOT NULL, board_id INTEGER NOT NULL, folder TEXT NOT NULL,
            uid TEXT NOT NULL, share_id INTEGER NOT NULL, actor_user_id INTEGER NOT NULL,
            checked_at INTEGER NOT NULL,
            PRIMARY KEY(server,board_id,uid));
CREATE TABLE meeting_project_folders (
            server TEXT NOT NULL, board_id INTEGER NOT NULL, folder_name TEXT NOT NULL,
            title TEXT NOT NULL, created_at INTEGER NOT NULL,
            PRIMARY KEY(server,board_id));
CREATE TABLE meeting_protocol_files (
            material_id TEXT PRIMARY KEY REFERENCES materials(id),
            user_id INTEGER NOT NULL,
            folder TEXT NOT NULL,
            file_name TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('pending','saved')),
            updated_at INTEGER NOT NULL
        );
CREATE TABLE meeting_storage_names (
            material_id TEXT PRIMARY KEY, folder_name TEXT NOT NULL, created_at INTEGER NOT NULL);
CREATE TABLE project_wiki_shared_sections(
            server TEXT NOT NULL, service_uid TEXT NOT NULL, board_id INTEGER NOT NULL,
            collective_id INTEGER NOT NULL, page_id INTEGER NOT NULL, title TEXT NOT NULL,
            PRIMARY KEY(server,service_uid,board_id));
CREATE TABLE project_wiki_managed_members(
            server TEXT NOT NULL, service_uid TEXT NOT NULL, board_id INTEGER NOT NULL,
            collective_id INTEGER NOT NULL, uid TEXT NOT NULL, member_id TEXT NOT NULL,
            PRIMARY KEY(server,service_uid,board_id,uid));
CREATE TABLE nextcloud_access_requests (
        telegram_id INTEGER PRIMARY KEY, uid TEXT NOT NULL, requested INTEGER NOT NULL);
CREATE TABLE nextcloud_login_requests (
        token TEXT PRIMARY KEY, telegram_id INTEGER UNIQUE NOT NULL,
        uid TEXT NOT NULL, created INTEGER NOT NULL, telegram_label TEXT);
CREATE TABLE nextcloud_login_keys (
        server TEXT NOT NULL, uid TEXT NOT NULL, secret TEXT NOT NULL, PRIMARY KEY(server,uid));
CREATE TABLE "identities" (
        telegram_id INTEGER PRIMARY KEY, server TEXT NOT NULL, uid TEXT NOT NULL,
        display_name TEXT NOT NULL, secret TEXT, revision INTEGER NOT NULL DEFAULT 1,
        status TEXT NOT NULL, updated_at INTEGER NOT NULL,
        shared INTEGER NOT NULL DEFAULT 0 CHECK(shared IN (0,1)));
CREATE UNIQUE INDEX identities_personal_uid ON identities(server,uid) WHERE shared=0;
CREATE TABLE telegram_managed_access (telegram_id INTEGER PRIMARY KEY);
CREATE TABLE meeting_inbox_owners (
            server TEXT NOT NULL, uid TEXT NOT NULL, folder_name TEXT NOT NULL,
            PRIMARY KEY(server,uid));
CREATE TABLE telemost_schedule (
            user_id INTEGER PRIMARY KEY, server TEXT NOT NULL, uid TEXT NOT NULL);
CREATE TABLE bitrix_recording_preferences (
            telegram_id INTEGER NOT NULL, server TEXT NOT NULL, uid TEXT NOT NULL,
            PRIMARY KEY (telegram_id, server, uid));
CREATE TABLE bitrix_recording_events (
            material_id TEXT PRIMARY KEY REFERENCES materials(id),
            event_id TEXT NOT NULL, occurrence TEXT NOT NULL, project_hint TEXT NOT NULL, backup_room TEXT NOT NULL DEFAULT '', attendees_json TEXT, notify_state TEXT NOT NULL DEFAULT 'legacy', creator_id TEXT NOT NULL DEFAULT '');
CREATE TABLE bitrix_review_editors (
            material_id TEXT PRIMARY KEY, uid TEXT NOT NULL, share_id INTEGER NOT NULL);
CREATE TABLE bitrix_self_cursor (id INTEGER PRIMARY KEY, offset INTEGER NOT NULL);
CREATE TABLE bitrix_self_drafts (
            token TEXT PRIMARY KEY, event_id INTEGER NOT NULL UNIQUE, title TEXT NOT NULL,
            url TEXT NOT NULL, backup TEXT NOT NULL, created INTEGER NOT NULL,
            last_status TEXT NOT NULL DEFAULT '', status_message_id INTEGER, dialog_id TEXT NOT NULL DEFAULT '103', material_id TEXT);
CREATE TABLE bitrix_self_messages (message_id INTEGER PRIMARY KEY, created INTEGER NOT NULL);
CREATE TABLE bitrix_meeting_shares (
            material_id TEXT NOT NULL, uid TEXT NOT NULL, share_id INTEGER NOT NULL,
            PRIMARY KEY(material_id,uid));
CREATE TABLE bitrix_review_dispatch (
            material_id TEXT NOT NULL, action TEXT NOT NULL, recipient TEXT NOT NULL, state TEXT NOT NULL,
            PRIMARY KEY (material_id, action, recipient));
CREATE TABLE private_meeting_wikis(
            server TEXT NOT NULL, material_id TEXT NOT NULL, name TEXT NOT NULL, collective_id INTEGER,
            PRIMARY KEY(server,material_id));
CREATE TABLE meeting_folder_wikis (
            material_id TEXT PRIMARY KEY, folder TEXT NOT NULL, content_hash TEXT NOT NULL
        );
CREATE TABLE bookstack_connection (
            id INTEGER PRIMARY KEY CHECK(id=1), secret TEXT NOT NULL);
CREATE TABLE bookstack_publications (
            material_id TEXT PRIMARY KEY, digest TEXT NOT NULL, state TEXT NOT NULL,
            page_id INTEGER, url TEXT, updated INTEGER NOT NULL);
CREATE TABLE bookstack_chapters (
            book_id INTEGER NOT NULL, name TEXT NOT NULL, state TEXT NOT NULL,
            chapter_id INTEGER, PRIMARY KEY(book_id,name));
CREATE TABLE folder_meeting_wiki (
            server TEXT NOT NULL, material_id TEXT NOT NULL, project TEXT NOT NULL,
            collective_id INTEGER NOT NULL, page_id INTEGER NOT NULL, title TEXT NOT NULL,
            url TEXT NOT NULL, edited INTEGER NOT NULL DEFAULT 0, source_version TEXT NOT NULL DEFAULT '', PRIMARY KEY(server,material_id));
CREATE TABLE bitrix_meeting_edits(
            author TEXT PRIMARY KEY, token TEXT NOT NULL, field TEXT NOT NULL);
CREATE TABLE bitrix_file_inbox(
            event_id INTEGER PRIMARY KEY, author TEXT NOT NULL,event_json TEXT NOT NULL,state TEXT NOT NULL);
CREATE TABLE automatic_summary_materials(material_id TEXT PRIMARY KEY);
CREATE TABLE bitrix_meeting_buttons(
            author TEXT NOT NULL, text TEXT NOT NULL, token TEXT NOT NULL, field TEXT NOT NULL,
            PRIMARY KEY(author,text));
CREATE TABLE bitrix_meeting_projects(
            material_id TEXT PRIMARY KEY, board_id INTEGER NOT NULL, project_name TEXT NOT NULL,server TEXT NOT NULL);
CREATE TABLE access_group_policy (
                server TEXT PRIMARY KEY, payload TEXT NOT NULL, digest TEXT NOT NULL,
                checked_at INTEGER NOT NULL, last_error TEXT NOT NULL DEFAULT '');
CREATE TABLE access_group_shares (
                server TEXT NOT NULL, path TEXT NOT NULL, uid TEXT NOT NULL,
                share_id INTEGER NOT NULL, original_permissions INTEGER,
                granted_permissions INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY(server,path,uid));
CREATE TABLE access_group_wiki (
                server TEXT NOT NULL, collective_id INTEGER NOT NULL, uid TEXT NOT NULL,
                PRIMARY KEY(server,collective_id,uid));
CREATE TABLE access_group_retry (
                server TEXT PRIMARY KEY, retry_at INTEGER NOT NULL);
CREATE TABLE web_bookstack_links(
            material_id TEXT NOT NULL,book_id INTEGER NOT NULL,chapter_id INTEGER NOT NULL,
            state TEXT NOT NULL,page_id INTEGER,url TEXT,digest TEXT,updated INTEGER NOT NULL,
            PRIMARY KEY(material_id,book_id,chapter_id));
CREATE TABLE bitrix_simple_notices(
            token TEXT NOT NULL,milestone TEXT NOT NULL,state TEXT NOT NULL,created INTEGER NOT NULL,
            PRIMARY KEY(token,milestone));
CREATE TABLE bitrix_simple_settings(id INTEGER PRIMARY KEY,value TEXT NOT NULL);