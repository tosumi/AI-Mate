-- =====================================================================
-- 0025_line_events: LINE の発話の受信箱と、選んでいる相手(本体仕様書 §15.1 の M12 の手順3)
--
-- - line_state(ユーザー単位): いま選んでいる相手と、ブロックの状態。会話の内容は持たない。
-- - line_events((user, persona) で分離): LINE から届いた発話。キューには ID だけを積み、本文はここに置く。
--   本文と返信トークンは、処理を終えたら消す。行は24時間残す(再送の重複と、送信取消の対象を見分けるため)。
-- - 連携の解除で、どちらも消す。アカウントの削除でも消える(users の外部キー)。
-- =====================================================================

CREATE TABLE line_state (
    user_id             uuid PRIMARY KEY REFERENCES users ON DELETE CASCADE,
    selected_persona_id text,           -- いま選んでいる相手(まだなら NULL)
    blocked_at          timestamptz,    -- 公式アカウントをブロックした時刻(解いたら NULL)
    updated_at          timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE line_state ENABLE ROW LEVEL SECURITY;
CREATE POLICY line_state_isolation ON line_state FOR ALL TO mycompanion_app
    USING (user_id = app_user_id()) WITH CHECK (user_id = app_user_id());
GRANT SELECT, INSERT, UPDATE ON line_state TO mycompanion_app;

CREATE TABLE line_events (
    user_id          uuid NOT NULL REFERENCES users ON DELETE CASCADE,
    webhook_event_id text NOT NULL,
    persona_id       text NOT NULL,          -- 受け取ったときに選ばれていた相手
    message_id       text NOT NULL,          -- 送信取消のイベントと照らす
    event_ts         timestamptz NOT NULL,   -- LINE での発生の時刻(届く順序は入れ替わりうる)
    text             text,                   -- 発話の本文(処理のあとに消す)
    reply_token      text,                   -- 同上
    received_at      timestamptz NOT NULL,
    status           text NOT NULL DEFAULT 'received' CHECK (status IN ('received', 'processing', 'done')),
    session_id       uuid,                   -- 応答したターン(送信取消で消すため)
    turn_no          integer,
    processed_at     timestamptz,
    PRIMARY KEY (user_id, webhook_event_id)
);
CREATE INDEX line_events_message_idx ON line_events (user_id, message_id);
CREATE INDEX line_events_received_idx ON line_events (received_at);
ALTER TABLE line_events ENABLE ROW LEVEL SECURITY;
CREATE POLICY line_events_isolation ON line_events FOR ALL TO mycompanion_app
    USING (user_id = app_user_id() AND persona_id = app_persona_id())
    WITH CHECK (user_id = app_user_id() AND persona_id = app_persona_id());
GRANT SELECT, INSERT, UPDATE, DELETE ON line_events TO mycompanion_app;

-- 自分の発話を受け取ったときの相手(再送と送信取消で、どのペルソナの行かを引く。本文は返さない)
CREATE OR REPLACE FUNCTION my_line_event_persona(p_webhook_event_id text, p_message_id text) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT persona_id FROM line_events
     WHERE user_id = app_user_id() AND (webhook_event_id = p_webhook_event_id OR message_id = p_message_id)
     ORDER BY received_at DESC LIMIT 1
$$;

-- 自分が最後に話したペルソナ(LINE で、まだ相手を選んでいないときの既定)
CREATE OR REPLACE FUNCTION my_latest_persona() RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT persona_id FROM sessions WHERE user_id = app_user_id() ORDER BY last_activity_at DESC LIMIT 1
$$;

-- 0024 の置き換え: 解除のときに、選んでいる相手と受信箱も消す
CREATE OR REPLACE FUNCTION unlink_my_line(p_now timestamptz) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_user_id uuid := app_user_id();
    v_linked  boolean;
BEGIN
    IF v_user_id IS NULL THEN
        RAISE EXCEPTION 'ユーザーが設定されていません';
    END IF;
    UPDATE link_codes SET expires_at = p_now
     WHERE user_id = v_user_id AND channel = 'line' AND used_at IS NULL AND expires_at > p_now;
    DELETE FROM line_events WHERE user_id = v_user_id;
    DELETE FROM line_state WHERE user_id = v_user_id;
    DELETE FROM channel_identities WHERE channel = 'line' AND user_id = v_user_id;
    v_linked := FOUND;
    IF v_linked THEN
        INSERT INTO audit_logs (ts, actor_type, actor_id, action, target_user_id)
        VALUES (p_now, 'user', v_user_id::text, 'line_unlinked', v_user_id);
    END IF;
    RETURN v_linked;
END
$$;

-- 0024 の置き換え: 24時間を過ぎた受信箱の行も消す(処理できなかったものも含む)
CREATE OR REPLACE FUNCTION purge_line_link_records(p_before timestamptz) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_attempts integer;
    v_codes    integer;
    v_events   integer;
BEGIN
    DELETE FROM line_link_attempts WHERE attempted_at < p_before;
    GET DIAGNOSTICS v_attempts = ROW_COUNT;
    DELETE FROM link_codes WHERE channel = 'line' AND created_at < p_before AND expires_at < p_before;
    GET DIAGNOSTICS v_codes = ROW_COUNT;
    DELETE FROM line_events WHERE received_at < p_before;
    GET DIAGNOSTICS v_events = ROW_COUNT;
    RETURN v_attempts + v_codes + v_events;
END
$$;

REVOKE ALL ON FUNCTION my_line_event_persona(text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION my_latest_persona() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION my_line_event_persona(text, text) TO mycompanion_app;
GRANT EXECUTE ON FUNCTION my_latest_persona() TO mycompanion_app;
