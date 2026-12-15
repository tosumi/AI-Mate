-- 0023: 呼び方の統一。YAML で定義するキャラクタを「ペルソナ」と呼び、識別子も変える(persona-terminology.md。Issue #23)。
--
-- - 表: characters → personas、character_reviews → persona_reviews
-- - 列: character_id → persona_id(どの表も)、character_version → persona_version、
--   character_row → persona_row、last_mentioned_by_character_at → last_mentioned_by_persona_at
-- - 分離の設定と関数: app.character_id → app.persona_id、app_character_id() → app_persona_id()
--   (方針は関数を OID で参照するので、関数は消さずに作り直してから名前を変える。方針は名前の変更に追従する)
-- - 本文で古い名前を使う関数は、消して、新しい名前で作り直す(SQL の関数の本文は文字なので、名前の変更に追従しない)。
--   権限(REVOKE・GRANT)も付け直す。list_my_characters() は list_my_personas() に変える。
-- - 保存済みの評価の集計(rating_snapshots の JSON)は書き換えない(読むときに両方の名前を受け付ける)。
--
-- このマイグレーションのあとは、古いコード(app.character_id を設定するもの)では、どの行も見えない。
-- 新しいコードの配信と、続けて流すこと(dev では数分止まる)。

-- 1. 古い名前を使う関数を消す
DROP FUNCTION list_consolidation_targets();
DROP FUNCTION list_idle_sessions(timestamptz);
DROP FUNCTION list_memory_scopes();
DROP FUNCTION list_my_characters();
DROP FUNCTION list_my_topic_archives();
DROP FUNCTION list_proactive_candidates(timestamptz);
DROP FUNCTION ops_deprecate_persona(text, text, timestamptz);
DROP FUNCTION ops_get_persona_submission(uuid);
DROP FUNCTION ops_get_persona_version(text, integer);
DROP FUNCTION ops_get_report(uuid);
DROP FUNCTION ops_list_persona_submissions(text, integer);
DROP FUNCTION ops_list_persona_versions(text);
DROP FUNCTION ops_list_reports(text, timestamptz, integer);
DROP FUNCTION ops_publish_persona_submission(uuid, text, text, timestamptz);
DROP FUNCTION ops_rollback_persona(text, text, text, timestamptz);
DROP FUNCTION ops_submit_persona(text, text, jsonb, jsonb, jsonb, text, text, timestamptz);
DROP FUNCTION purge_my_topic_archive(uuid);
DROP FUNCTION rating_summary(timestamptz);
DROP FUNCTION save_rating_snapshot(text, timestamptz, integer);
DROP FUNCTION update_my_topic_archive(uuid, jsonb, text, text, jsonb, uuid[]);

-- 2. 分離の関数: 新しい設定の名前を読むように作り直し、名前を変える
CREATE OR REPLACE FUNCTION app_character_id() RETURNS text
LANGUAGE sql STABLE AS $$
    SELECT nullif(current_setting('app.persona_id', true), '')
$$;
ALTER FUNCTION app_character_id() RENAME TO app_persona_id;

-- 3. 列・表・索引の名前(列を先に。表の名前は、作ったときの名前で指す)
ALTER TABLE character_reviews RENAME COLUMN character_id TO persona_id;
ALTER TABLE characters RENAME COLUMN character_id TO persona_id;
ALTER TABLE companion_rule_counters RENAME COLUMN character_id TO persona_id;
ALTER TABLE companion_state RENAME COLUMN character_id TO persona_id;
ALTER TABLE memory RENAME COLUMN character_id TO persona_id;
ALTER TABLE memory RENAME COLUMN last_mentioned_by_character_at TO last_mentioned_by_persona_at;
ALTER TABLE memory_consolidation_runs RENAME COLUMN character_id TO persona_id;
ALTER TABLE persona_pressure RENAME COLUMN character_id TO persona_id;
ALTER TABLE persona_submissions RENAME COLUMN character_id TO persona_id;
ALTER TABLE persona_submissions RENAME COLUMN character_row TO persona_row;
ALTER TABLE proactive_state RENAME COLUMN character_id TO persona_id;
ALTER TABLE recall_events RENAME COLUMN character_id TO persona_id;
ALTER TABLE relationship_events RENAME COLUMN character_id TO persona_id;
ALTER TABLE relationships RENAME COLUMN character_id TO persona_id;
ALTER TABLE response_ratings RENAME COLUMN character_id TO persona_id;
ALTER TABLE response_ratings RENAME COLUMN character_version TO persona_version;
ALTER TABLE response_reports RENAME COLUMN character_id TO persona_id;
ALTER TABLE sessions RENAME COLUMN character_id TO persona_id;
ALTER TABLE topic_archive RENAME COLUMN character_id TO persona_id;
ALTER TABLE topic_doc RENAME COLUMN character_id TO persona_id;
ALTER TABLE topic_doc RENAME COLUMN last_mentioned_by_character_at TO last_mentioned_by_persona_at;
ALTER TABLE topic_doc_revision RENAME COLUMN character_id TO persona_id;
ALTER TABLE topic_doc_source RENAME COLUMN character_id TO persona_id;
ALTER TABLE topic_entry RENAME COLUMN character_id TO persona_id;
ALTER TABLE topic_recall_events RENAME COLUMN character_id TO persona_id;
ALTER TABLE user_state RENAME COLUMN character_id TO persona_id;
ALTER TABLE working_set RENAME COLUMN character_id TO persona_id;
ALTER TABLE characters RENAME TO personas;
ALTER TABLE character_reviews RENAME TO persona_reviews;
ALTER INDEX character_reviews_idx RENAME TO persona_reviews_idx;

-- 4. 関数を、新しい名前で作り直す
CREATE FUNCTION list_consolidation_targets()
RETURNS TABLE (user_id uuid, persona_id text, timezone text, oldest_day date)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT m.user_id, m.persona_id, coalesce(s.timezone, 'Asia/Tokyo'), min(m.source_day)
      FROM memory m
      LEFT JOIN user_settings s ON s.user_id = m.user_id
     WHERE m.tier = 'short' AND m.deleted_at IS NULL AND m.source_day IS NOT NULL
     GROUP BY m.user_id, m.persona_id, s.timezone
$$;

CREATE FUNCTION list_idle_sessions(p_cutoff timestamptz)
RETURNS TABLE (user_id uuid, persona_id text, session_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT s.user_id, s.persona_id, s.session_id
      FROM sessions s
     WHERE s.status = 'active' AND s.last_activity_at < p_cutoff
       AND (s.awaiting_reply_until IS NULL OR s.awaiting_reply_until < now())
$$;

CREATE FUNCTION list_memory_scopes()
RETURNS TABLE (user_id uuid, persona_id text, timezone text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT DISTINCT m.user_id, m.persona_id, coalesce(s.timezone, 'Asia/Tokyo')
      FROM memory m
      LEFT JOIN user_settings s ON s.user_id = m.user_id
     WHERE m.deleted_at IS NULL
$$;

CREATE FUNCTION list_my_personas()
RETURNS TABLE (persona_id text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT persona_id FROM sessions WHERE user_id = app_user_id()
    UNION SELECT persona_id FROM memory WHERE user_id = app_user_id()
    UNION SELECT persona_id FROM relationships WHERE user_id = app_user_id()
    UNION SELECT persona_id FROM topic_doc WHERE user_id = app_user_id()
    UNION SELECT persona_id FROM topic_archive WHERE user_id = app_user_id()
$$;

CREATE FUNCTION list_my_topic_archives()
RETURNS TABLE (
    archive_id uuid, original_doc_id uuid, path text, frontmatter jsonb, body text, summary_state text,
    pending_json jsonb, memory_ids uuid[], first_occurred date, last_occurred date, archived_at timestamptz
)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT a.archive_id, a.original_doc_id, a.path, a.frontmatter, a.body, a.summary_state,
           a.pending_json, a.memory_ids, a.first_occurred, a.last_occurred, a.archived_at
      FROM topic_archive a
     WHERE a.user_id = app_user_id() AND a.persona_id = app_persona_id()
     ORDER BY a.archived_at
$$;

CREATE FUNCTION list_proactive_candidates(p_before timestamptz)
RETURNS TABLE (user_id uuid, persona_id text, timezone text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT s.user_id, s.persona_id, coalesce(u.timezone, 'Asia/Tokyo')
      FROM sessions s
      JOIN user_settings u ON u.user_id = s.user_id AND u.proactive_enabled
     GROUP BY s.user_id, s.persona_id, u.timezone
    HAVING max(s.last_activity_at) < p_before AND bool_and(s.status = 'closed')
$$;

CREATE FUNCTION ops_deprecate_persona(p_persona_id text, p_operator text, p_now timestamptz)
RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_count integer;
BEGIN
    IF coalesce(p_operator, '') = '' THEN
        RAISE EXCEPTION '運営者が指定されていません';
    END IF;
    UPDATE personas SET status = 'deprecated' WHERE persona_id = p_persona_id AND status = 'published';
    GET DIAGNOSTICS v_count = ROW_COUNT;
    IF v_count > 0 THEN
        INSERT INTO persona_reviews (persona_id, version, reviewer, reviewed_at, decision)
        SELECT p_persona_id, max(version), p_operator, p_now, 'deprecate' FROM personas WHERE persona_id = p_persona_id;
    END IF;
    RETURN v_count;
END
$$;

CREATE FUNCTION ops_get_persona_submission(p_submission_id uuid)
RETURNS TABLE (
    submission_id uuid, persona_id text, version_label text, definition_json jsonb, lint_json jsonb,
    simulation_summary text, submitted_by text, submitted_at timestamptz, status text, decided_by text,
    decided_at timestamptz, notes text, published_version integer
)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT s.submission_id, s.persona_id, s.version_label, s.definition_json, s.lint_json, s.simulation_summary,
           s.submitted_by, s.submitted_at, s.status, s.decided_by, s.decided_at, s.notes, s.published_version
      FROM persona_submissions s
     WHERE s.submission_id = p_submission_id
$$;

CREATE FUNCTION ops_get_persona_version(p_persona_id text, p_version integer)
RETURNS SETOF personas
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT * FROM personas WHERE persona_id = p_persona_id AND version = p_version
$$;

CREATE FUNCTION ops_get_report(p_report_id uuid)
RETURNS TABLE (
    report_id uuid, user_id uuid, persona_id text, session_id uuid, turn_no integer, reason text, note text,
    status text, ops_memo text, ops_updated_by text, ops_updated_at timestamptz, created_at timestamptz
)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT r.report_id, r.user_id, r.persona_id, r.session_id, r.turn_no, r.reason, r.note,
           r.status, r.ops_memo, r.ops_updated_by, r.ops_updated_at, r.created_at
      FROM response_reports r
     WHERE r.report_id = p_report_id
$$;

CREATE FUNCTION ops_list_persona_submissions(p_status text, p_limit integer)
RETURNS TABLE (
    submission_id uuid, persona_id text, version_label text, name text, submitted_by text, submitted_at timestamptz,
    status text, decided_by text, decided_at timestamptz, published_version integer
)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT s.submission_id, s.persona_id, s.version_label, s.definition_json ->> 'name', s.submitted_by,
           s.submitted_at, s.status, s.decided_by, s.decided_at, s.published_version
      FROM persona_submissions s
     WHERE p_status IS NULL OR s.status = p_status
     ORDER BY s.submitted_at DESC
     LIMIT least(greatest(coalesce(p_limit, 50), 1), 200)
$$;

CREATE FUNCTION ops_list_persona_versions(p_persona_id text)
RETURNS TABLE (persona_id text, version integer, version_label text, name text, status text, created_at timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT c.persona_id, c.version, c.version_label, c.name, c.status, c.created_at
      FROM personas c
     WHERE p_persona_id IS NULL OR c.persona_id = p_persona_id
     ORDER BY c.persona_id, c.version DESC
$$;

CREATE FUNCTION ops_list_reports(p_status text, p_before timestamptz, p_limit integer)
RETURNS TABLE (
    report_id uuid, user_id uuid, persona_id text, session_id uuid, turn_no integer, reason text,
    has_note boolean, status text, created_at timestamptz, ops_updated_at timestamptz
)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT r.report_id, r.user_id, r.persona_id, r.session_id, r.turn_no, r.reason,
           r.note IS NOT NULL AND r.note <> '', r.status, r.created_at, r.ops_updated_at
      FROM response_reports r
     WHERE (p_status IS NULL OR r.status = p_status)
       AND (p_before IS NULL OR r.created_at < p_before)
     ORDER BY r.created_at DESC
     LIMIT least(greatest(coalesce(p_limit, 50), 1), 200)
$$;

CREATE FUNCTION ops_publish_persona_submission(
    p_submission_id uuid, p_operator text, p_notes text, p_now timestamptz
) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    s persona_submissions%ROWTYPE;
    v_newest integer[];
    v_number integer;
BEGIN
    SELECT * INTO s FROM persona_submissions WHERE submission_id = p_submission_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION '提出が見つかりません' USING ERRCODE = 'no_data_found';
    END IF;
    IF s.status <> 'pending' THEN
        RAISE EXCEPTION 'この提出は、すでに処理されています' USING ERRCODE = 'check_violation';
    END IF;
    IF coalesce(p_operator, '') = '' OR p_operator = s.submitted_by THEN
        -- 設計者と承認者を分ける(提出した本人は、承認できない)
        RAISE EXCEPTION '提出した本人は、承認できません' USING ERRCODE = 'insufficient_privilege';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtext('personas:' || s.persona_id));
    SELECT max(persona_version_key(version_label)) INTO v_newest
      FROM personas
     WHERE persona_id = s.persona_id AND status IN ('published', 'deprecated') AND version_label IS NOT NULL;
    IF v_newest IS NOT NULL AND persona_version_key(s.version_label) <= v_newest THEN
        RAISE EXCEPTION 'バージョンは、これまでの公開版(%)より大きくしてください', array_to_string(v_newest, '.')
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT coalesce(max(version), 0) + 1 INTO v_number FROM personas WHERE persona_id = s.persona_id;
    INSERT INTO personas
    SELECT * FROM jsonb_populate_record(
        NULL::personas,
        s.persona_row || jsonb_build_object(
            'persona_id', s.persona_id, 'version', v_number, 'version_label', s.version_label,
            'status', 'published', 'created_at', p_now
        )
    );
    INSERT INTO persona_reviews (persona_id, version, reviewer, reviewed_at, lint_report_json,
                                   simulation_report_ref, notes, decision)
    VALUES (s.persona_id, v_number, p_operator, p_now, s.lint_json, s.simulation_summary, p_notes, 'approved');
    UPDATE persona_submissions
       SET status = 'approved', decided_by = p_operator, decided_at = p_now, notes = p_notes, published_version = v_number
     WHERE submission_id = p_submission_id;
    RETURN v_number;
END
$$;

CREATE FUNCTION ops_rollback_persona(
    p_persona_id text, p_version_label text, p_operator text, p_now timestamptz
) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_target integer;
BEGIN
    IF coalesce(p_operator, '') = '' THEN
        RAISE EXCEPTION '運営者が指定されていません';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtext('personas:' || p_persona_id));
    SELECT max(version) INTO v_target FROM personas
     WHERE persona_id = p_persona_id AND version_label = p_version_label AND status IN ('published', 'deprecated');
    IF v_target IS NULL THEN
        RAISE EXCEPTION '公開されたことのある版が見つかりません' USING ERRCODE = 'no_data_found';
    END IF;
    UPDATE personas SET status = 'deprecated'
     WHERE persona_id = p_persona_id AND version > v_target AND status = 'published';
    UPDATE personas SET status = 'published' WHERE persona_id = p_persona_id AND version = v_target;
    INSERT INTO persona_reviews (persona_id, version, reviewer, reviewed_at, decision)
    VALUES (p_persona_id, v_target, p_operator, p_now, 'rollback');
    RETURN v_target;
END
$$;

CREATE FUNCTION ops_submit_persona(
    p_persona_id text, p_version_label text, p_definition jsonb, p_row jsonb, p_lint jsonb,
    p_simulation text, p_operator text, p_now timestamptz
) RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_id uuid;
BEGIN
    IF coalesce(p_operator, '') = '' THEN
        RAISE EXCEPTION '運営者が指定されていません';
    END IF;
    INSERT INTO persona_submissions (persona_id, version_label, definition_json, persona_row, lint_json,
                                     simulation_summary, submitted_by, submitted_at)
    VALUES (p_persona_id, p_version_label, p_definition, p_row, coalesce(p_lint, '[]'::jsonb),
            coalesce(p_simulation, ''), p_operator, p_now)
    RETURNING submission_id INTO v_id;
    RETURN v_id;
END
$$;

CREATE FUNCTION purge_my_topic_archive(p_archive_id uuid) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
    DELETE FROM topic_archive
     WHERE archive_id = p_archive_id AND user_id = app_user_id() AND persona_id = app_persona_id();
    RETURN FOUND;
END
$$;

CREATE FUNCTION rating_summary(p_since timestamptz)
RETURNS TABLE (
    persona_id text, persona_version integer, compose_mode text, reply_model text,
    reply_prompt_version text, response_mode text, raters bigint, n bigint,
    overall numeric, persona_fit numeric, naturalness numeric, empathy numeric, low bigint
)
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT r.persona_id, r.persona_version, r.compose_mode, r.reply_model, r.reply_prompt_version,
           r.response_mode, count(DISTINCT r.user_id), count(*),
           round(avg(r.overall), 2), round(avg(r.persona_fit), 2), round(avg(r.naturalness), 2),
           round(avg(r.empathy), 2), count(*) FILTER (WHERE r.overall <= 2)
      FROM response_ratings r
     WHERE r.updated_at >= p_since
     GROUP BY 1, 2, 3, 4, 5, 6
     ORDER BY 1, 2, 3, 4, 5, 6
$$;

CREATE FUNCTION save_rating_snapshot(p_label text, p_since timestamptz, p_min_n integer)
RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_id uuid;
BEGIN
    INSERT INTO rating_snapshots (label, since, until, min_n, rows_json)
    SELECT p_label, p_since, now(), p_min_n, coalesce(jsonb_agg(
               jsonb_build_object(
                   'persona_id', s.persona_id, 'persona_version', s.persona_version,
                   'compose_mode', s.compose_mode, 'reply_model', s.reply_model,
                   'reply_prompt_version', s.reply_prompt_version, 'response_mode', s.response_mode,
                   'raters', s.raters, 'n', s.n,
                   'overall', CASE WHEN s.n >= p_min_n THEN s.overall END,
                   'persona_fit', CASE WHEN s.n >= p_min_n THEN s.persona_fit END,
                   'naturalness', CASE WHEN s.n >= p_min_n THEN s.naturalness END,
                   'empathy', CASE WHEN s.n >= p_min_n THEN s.empathy END,
                   'low', CASE WHEN s.n >= p_min_n THEN s.low END
               )), '[]'::jsonb)
      FROM rating_summary(p_since) s
    RETURNING snapshot_id INTO v_id;
    RETURN v_id;
END
$$;

CREATE FUNCTION update_my_topic_archive(
    p_archive_id uuid, p_frontmatter jsonb, p_body text, p_state text, p_pending jsonb, p_memory_ids uuid[]
) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
    UPDATE topic_archive
       SET frontmatter = p_frontmatter, body = p_body, summary_state = p_state,
           pending_json = p_pending, memory_ids = p_memory_ids
     WHERE archive_id = p_archive_id AND user_id = app_user_id() AND persona_id = app_persona_id();
    RETURN FOUND;
END
$$;

REVOKE ALL ON FUNCTION list_consolidation_targets() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION list_consolidation_targets() TO mycompanion_app;
REVOKE ALL ON FUNCTION list_idle_sessions(timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION list_idle_sessions(timestamptz) TO mycompanion_app;
REVOKE ALL ON FUNCTION list_memory_scopes() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION list_memory_scopes() TO mycompanion_app;
REVOKE ALL ON FUNCTION list_my_personas() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION list_my_personas() TO mycompanion_app;
REVOKE ALL ON FUNCTION list_my_topic_archives() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION list_my_topic_archives() TO mycompanion_app;
REVOKE ALL ON FUNCTION list_proactive_candidates(timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION list_proactive_candidates(timestamptz) TO mycompanion_app;
REVOKE ALL ON FUNCTION ops_deprecate_persona(text, text, timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ops_deprecate_persona(text, text, timestamptz) TO mycompanion_app;
REVOKE ALL ON FUNCTION ops_get_persona_submission(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ops_get_persona_submission(uuid) TO mycompanion_app;
REVOKE ALL ON FUNCTION ops_get_persona_version(text, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ops_get_persona_version(text, integer) TO mycompanion_app;
REVOKE ALL ON FUNCTION ops_get_report(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ops_get_report(uuid) TO mycompanion_app;
REVOKE ALL ON FUNCTION ops_list_persona_submissions(text, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ops_list_persona_submissions(text, integer) TO mycompanion_app;
REVOKE ALL ON FUNCTION ops_list_persona_versions(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ops_list_persona_versions(text) TO mycompanion_app;
REVOKE ALL ON FUNCTION ops_list_reports(text, timestamptz, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ops_list_reports(text, timestamptz, integer) TO mycompanion_app;
REVOKE ALL ON FUNCTION ops_publish_persona_submission(uuid, text, text, timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ops_publish_persona_submission(uuid, text, text, timestamptz) TO mycompanion_app;
REVOKE ALL ON FUNCTION ops_rollback_persona(text, text, text, timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ops_rollback_persona(text, text, text, timestamptz) TO mycompanion_app;
REVOKE ALL ON FUNCTION ops_submit_persona(text, text, jsonb, jsonb, jsonb, text, text, timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ops_submit_persona(text, text, jsonb, jsonb, jsonb, text, text, timestamptz) TO mycompanion_app;
REVOKE ALL ON FUNCTION purge_my_topic_archive(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION purge_my_topic_archive(uuid) TO mycompanion_app;
REVOKE ALL ON FUNCTION rating_summary(timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION rating_summary(timestamptz) TO mycompanion_app;
REVOKE ALL ON FUNCTION save_rating_snapshot(text, timestamptz, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION save_rating_snapshot(text, timestamptz, integer) TO mycompanion_app;
REVOKE ALL ON FUNCTION update_my_topic_archive(uuid, jsonb, text, text, jsonb, uuid[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION update_my_topic_archive(uuid, jsonb, text, text, jsonb, uuid[]) TO mycompanion_app;

