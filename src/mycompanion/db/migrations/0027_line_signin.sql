-- =====================================================================
-- 0027_line_signin: LINE から Web を開いたときのサインイン(本体仕様書 §13.4.8)
--
-- - line_sessions: LINE ログインで入ったセッション。値そのものではなく、ハッシュだけを置く。
--   連携の行(channel_identities)にぶら下げるので、連携の解除とアカウントの削除で、必ず一緒に消える。
-- - アプリのロールは直接は読み書きできない(関数だけ)。
-- - 自動のサインイン(auto_signin)は、版 2 以降の説明を見て連携した人だけ、はじめからオン。
-- =====================================================================

ALTER TABLE channel_identities
    ADD COLUMN auto_signin boolean NOT NULL DEFAULT false;

CREATE TABLE line_sessions (
    token_hash   text PRIMARY KEY,
    channel      text NOT NULL DEFAULT 'line' CHECK (channel = 'line'),
    user_id      uuid NOT NULL,
    created_at   timestamptz NOT NULL,
    last_used_at timestamptz NOT NULL,
    FOREIGN KEY (channel, user_id) REFERENCES channel_identities (channel, user_id) ON DELETE CASCADE
);
CREATE INDEX line_sessions_user_idx ON line_sessions (user_id);
CREATE INDEX line_sessions_created_idx ON line_sessions (created_at);
ALTER TABLE line_sessions ENABLE ROW LEVEL SECURITY;
CREATE POLICY line_sessions_isolation ON line_sessions FOR ALL TO mycompanion_app
    USING (user_id = app_user_id()) WITH CHECK (user_id = app_user_id());

-- 0024 の置き換え: 版 2 以降の説明で連携した人は、自動のサインインをオンにする
CREATE OR REPLACE FUNCTION confirm_line_link(p_line_user_id text, p_now timestamptz) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_hash    text := line_user_hash(p_line_user_id);
    v_code    text;
    v_user_id uuid;
    v_notice  text;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('line_link:' || v_hash, 0));
    IF EXISTS (SELECT 1 FROM channel_identities WHERE channel = 'line' AND channel_user_id = p_line_user_id) THEN
        RETURN 'already_linked';
    END IF;
    SELECT c.code_hash, c.user_id, c.notice_version INTO v_code, v_user_id, v_notice
      FROM link_codes c JOIN users u ON u.user_id = c.user_id
     WHERE c.claimed_by = v_hash AND c.channel = 'line' AND c.used_at IS NULL AND c.expires_at > p_now
       AND u.status = 'active'
     ORDER BY c.claimed_at DESC LIMIT 1
       FOR UPDATE OF c;
    IF NOT FOUND THEN
        RETURN 'expired';
    END IF;
    BEGIN
        INSERT INTO channel_identities (channel, channel_user_id, user_id, linked_at, notice_version, auto_signin)
        VALUES ('line', p_line_user_id, v_user_id, p_now, v_notice, coalesce(v_notice, '1') <> '1');
    EXCEPTION WHEN unique_violation THEN
        -- そのユーザーは、すでに別の LINE アカウントと連携している
        RETURN 'already_linked';
    END;
    UPDATE link_codes SET used_at = p_now WHERE code_hash = v_code;
    INSERT INTO audit_logs (ts, actor_type, actor_id, action, target_user_id)
    VALUES (p_now, 'user', v_user_id::text, 'line_linked', v_user_id);
    RETURN 'linked';
END
$$;

-- 自分の、自動のサインインの設定。連携していなければ NULL
CREATE OR REPLACE FUNCTION my_line_auto_signin() RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT auto_signin FROM channel_identities WHERE channel = 'line' AND user_id = app_user_id()
$$;

-- 自分の、自動のサインインを変える。オンにするときは、見た説明の版も残す。オフにすると、入っているセッションも消す
CREATE OR REPLACE FUNCTION set_my_line_auto_signin(p_enabled boolean, p_notice_version text, p_now timestamptz)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_user_id uuid := app_user_id();
BEGIN
    UPDATE channel_identities
       SET auto_signin = p_enabled,
           notice_version = CASE WHEN p_enabled THEN p_notice_version ELSE notice_version END
     WHERE channel = 'line' AND user_id = v_user_id;
    IF NOT FOUND THEN
        RETURN false;
    END IF;
    IF NOT p_enabled THEN
        DELETE FROM line_sessions WHERE user_id = v_user_id;
    END IF;
    INSERT INTO audit_logs (ts, actor_type, actor_id, action, target_user_id)
    VALUES (p_now, 'user', v_user_id::text,
            CASE WHEN p_enabled THEN 'line_signin_enabled' ELSE 'line_signin_disabled' END, v_user_id);
    RETURN true;
END
$$;

-- LINE ログインで確かめた LINE のアカウントに、セッションを作る(user_id が分かる前の処理)。
-- 返り値: created / not_linked / off
CREATE OR REPLACE FUNCTION create_line_session(p_line_user_id text, p_token_hash text, p_now timestamptz) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_user_id uuid;
    v_auto    boolean;
BEGIN
    SELECT i.user_id, i.auto_signin INTO v_user_id, v_auto
      FROM channel_identities i JOIN users u ON u.user_id = i.user_id
     WHERE i.channel = 'line' AND i.channel_user_id = p_line_user_id AND u.status = 'active'
       FOR SHARE OF i;  -- 同時に解除されたとき、消えた連携のセッションを作らない
    IF NOT FOUND THEN
        RETURN 'not_linked';
    END IF;
    IF NOT v_auto THEN
        RETURN 'off';
    END IF;
    INSERT INTO line_sessions (token_hash, user_id, created_at, last_used_at)
    VALUES (p_token_hash, v_user_id, p_now, p_now);
    INSERT INTO audit_logs (ts, actor_type, actor_id, action, target_user_id)
    VALUES (p_now, 'user', v_user_id::text, 'line_signin', v_user_id);
    RETURN 'created';
END
$$;

-- セッションから user_id を引き、使った時刻を残す(1分に1回まで)。切れているか、利用できないユーザーなら NULL
CREATE OR REPLACE FUNCTION resolve_line_session(
    p_token_hash text, p_now timestamptz, p_idle_seconds integer, p_max_seconds integer
) RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_user_id uuid;
    v_used    timestamptz;
BEGIN
    SELECT s.user_id, s.last_used_at INTO v_user_id, v_used
      FROM line_sessions s
      JOIN channel_identities i ON i.channel = s.channel AND i.user_id = s.user_id AND i.auto_signin
      JOIN users u ON u.user_id = s.user_id AND u.status = 'active'
     WHERE s.token_hash = p_token_hash
       AND s.last_used_at > p_now - make_interval(secs => p_idle_seconds)
       AND s.created_at > p_now - make_interval(secs => p_max_seconds);
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    IF v_used < p_now - interval '1 minute' THEN
        UPDATE line_sessions SET last_used_at = p_now WHERE token_hash = p_token_hash;
    END IF;
    RETURN v_user_id;
END
$$;

-- サインアウト
CREATE OR REPLACE FUNCTION delete_line_session(p_token_hash text) RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp AS $$
    DELETE FROM line_sessions WHERE token_hash = p_token_hash
$$;

-- 0026 の置き換え: 24時間を過ぎたセッションも消す(長くても12時間で切れる)
CREATE OR REPLACE FUNCTION purge_line_link_records(p_before timestamptz) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_attempts integer;
    v_codes    integer;
    v_events   integer;
    v_pushes   integer;
    v_sessions integer;
BEGIN
    DELETE FROM line_link_attempts WHERE attempted_at < p_before;
    GET DIAGNOSTICS v_attempts = ROW_COUNT;
    DELETE FROM link_codes WHERE channel = 'line' AND created_at < p_before AND expires_at < p_before;
    GET DIAGNOSTICS v_codes = ROW_COUNT;
    DELETE FROM line_events WHERE received_at < p_before;
    GET DIAGNOSTICS v_events = ROW_COUNT;
    DELETE FROM line_push_log WHERE created_at < p_before - interval '62 days';
    GET DIAGNOSTICS v_pushes = ROW_COUNT;
    DELETE FROM line_sessions WHERE created_at < p_before;
    GET DIAGNOSTICS v_sessions = ROW_COUNT;
    RETURN v_attempts + v_codes + v_events + v_pushes + v_sessions;
END
$$;

REVOKE ALL ON FUNCTION my_line_auto_signin() FROM PUBLIC;
REVOKE ALL ON FUNCTION set_my_line_auto_signin(boolean, text, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION create_line_session(text, text, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION resolve_line_session(text, timestamptz, integer, integer) FROM PUBLIC;
REVOKE ALL ON FUNCTION delete_line_session(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION my_line_auto_signin() TO mycompanion_app;
GRANT EXECUTE ON FUNCTION set_my_line_auto_signin(boolean, text, timestamptz) TO mycompanion_app;
GRANT EXECUTE ON FUNCTION create_line_session(text, text, timestamptz) TO mycompanion_app;
GRANT EXECUTE ON FUNCTION resolve_line_session(text, timestamptz, integer, integer) TO mycompanion_app;
GRANT EXECUTE ON FUNCTION delete_line_session(text) TO mycompanion_app;
