CREATE TABLE commands(id TEXT PRIMARY KEY, action TEXT NOT NULL, payload TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'queued', result TEXT, created INTEGER NOT NULL);
CREATE TABLE versions(id INTEGER PRIMARY KEY, material_id TEXT NOT NULL,
            content TEXT NOT NULL, digest TEXT NOT NULL, created INTEGER NOT NULL, actor TEXT NOT NULL);
CREATE TABLE previews(id TEXT PRIMARY KEY, material_id TEXT NOT NULL,
            fingerprint TEXT NOT NULL, payload TEXT NOT NULL, created INTEGER NOT NULL, used INTEGER DEFAULT 0);
CREATE TABLE summary_styles(material_id TEXT PRIMARY KEY,name TEXT NOT NULL);
CREATE TABLE web_task_drafts(id TEXT PRIMARY KEY,material_id TEXT NOT NULL,value TEXT NOT NULL,version INTEGER NOT NULL DEFAULT 1,state TEXT NOT NULL DEFAULT 'draft',remote_id INTEGER,url TEXT,error TEXT,created INTEGER NOT NULL);
CREATE TABLE web_task_previews(token TEXT PRIMARY KEY,payload TEXT NOT NULL,created INTEGER NOT NULL,used INTEGER NOT NULL DEFAULT 0);
CREATE TABLE web_task_meta(id TEXT PRIMARY KEY,deadline_manual INTEGER NOT NULL DEFAULT 0,deadline_checked INTEGER NOT NULL DEFAULT 0,remote TEXT);
CREATE TABLE web_task_edits(token TEXT PRIMARY KEY,task_id TEXT,payload TEXT,created INTEGER,state TEXT);
CREATE TABLE book_management_ops(
            id TEXT PRIMARY KEY, actor TEXT NOT NULL, payload TEXT NOT NULL,
            created INTEGER NOT NULL, state TEXT NOT NULL, result TEXT);
CREATE TABLE book_routing_meta(id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL, imported_from TEXT NOT NULL);
CREATE TABLE book_routing_rules(id TEXT PRIMARY KEY, position INTEGER NOT NULL, name TEXT NOT NULL, enabled INTEGER NOT NULL, match_mode TEXT NOT NULL, shelf_id INTEGER NOT NULL, book_id INTEGER NOT NULL, chapter_id INTEGER NOT NULL, mode TEXT NOT NULL, title_template TEXT NOT NULL, book_name TEXT NOT NULL, chapter_name TEXT NOT NULL);
CREATE TABLE book_routing_phrases(rule_id TEXT NOT NULL, position INTEGER NOT NULL, phrase TEXT NOT NULL, PRIMARY KEY(rule_id,position));
CREATE TABLE book_routing_cloud(id INTEGER PRIMARY KEY CHECK(id=1),digest TEXT NOT NULL);
CREATE TABLE protocol_origins(material_id TEXT NOT NULL,digest TEXT NOT NULL,value TEXT NOT NULL,PRIMARY KEY(material_id,digest));
CREATE TABLE web_users(id TEXT PRIMARY KEY,issuer TEXT NOT NULL,subject TEXT NOT NULL,
          name TEXT NOT NULL,groups_json TEXT NOT NULL,checked INTEGER NOT NULL,disabled INTEGER NOT NULL DEFAULT 0,
          bitrix_id TEXT,nextcloud_uid TEXT,UNIQUE(issuer,subject));
CREATE UNIQUE INDEX web_bitrix_link ON web_users(bitrix_id) WHERE bitrix_id IS NOT NULL;
CREATE UNIQUE INDEX web_nextcloud_link ON web_users(nextcloud_uid) WHERE nextcloud_uid IS NOT NULL;
CREATE TABLE web_sessions(token_hash TEXT PRIMARY KEY,user_id TEXT NOT NULL,
          expires INTEGER NOT NULL,checked INTEGER NOT NULL,access_token TEXT NOT NULL);
CREATE TABLE web_oidc_pending(state_hash TEXT PRIMARY KEY,browser_hash TEXT NOT NULL,
          nonce TEXT NOT NULL,verifier TEXT NOT NULL,created INTEGER NOT NULL);
CREATE TABLE web_grants(subject TEXT NOT NULL,scope TEXT NOT NULL,target TEXT NOT NULL,
          level TEXT NOT NULL,PRIMARY KEY(subject,scope,target));
CREATE TABLE web_project_index(id TEXT PRIMARY KEY,title TEXT NOT NULL);
CREATE TABLE web_command_owners(command_id TEXT PRIMARY KEY,session_hash TEXT NOT NULL,user_id TEXT NOT NULL);
CREATE TABLE web_token_owners(token TEXT PRIMARY KEY,user_id TEXT NOT NULL);
CREATE TABLE web_access_audit(id INTEGER PRIMARY KEY,created INTEGER NOT NULL,
          actor TEXT NOT NULL,target TEXT NOT NULL,kind TEXT NOT NULL,value TEXT NOT NULL);
CREATE TABLE web_oidc_binding(id INTEGER PRIMARY KEY CHECK(id=1),binding TEXT NOT NULL);
CREATE TABLE web_meeting_trash(material_id TEXT PRIMARY KEY,title TEXT NOT NULL,deleted_at INTEGER NOT NULL,actor TEXT NOT NULL);