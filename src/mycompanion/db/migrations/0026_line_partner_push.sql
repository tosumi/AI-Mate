-- =====================================================================
-- 0026_line_partner_push: LINE の相手の切り替え、話しかけ、通数(本体仕様書 §15.1 の M12 の手順4)
--
-- - line_state に足す: 前の相手と切り替えの時刻(切り替えより前に届いた発話は、前の相手が処理する)、
--   LINE で話しかけを受け取る設定(既定オフ)、最後の発話と話しかけの時刻、スタンプの案内を出した時刻。
-- - line_push_log: プッシュの通数の枠。上限は公式アカウント全体の数なので、関数からだけ数える。
--   どのペルソナが送ったかと、本文は持たない。アカウントを削除しても件数は残す(user_id は消える)。
-- =====================================================================

ALTER TABLE line_state
    ADD COLUMN previous_persona_id text,
    ADD COLUMN switched_at         timestamptz,
    ADD COLUMN push_enabled        boolean NOT NULL DEFAULT false,  -- LINE で話しかけを受け取る
    ADD COLUMN last_message_at     timestamptz,                     -- ユーザーの最後の発話(LINE)
    ADD COLUMN last_proactive_at   timestamptz,                     -- 最後の話しかけ(LINE)
    ADD COLUMN sticker_notified_at timestamptz;

CREATE TABLE line_push_log (
    retry_key  uuid PRIMARY KEY,                                    -- LINE の再試行キー(ターンから作る)
    user_id    uuid REFERENCES users ON DELETE SET NULL,
    month      text NOT NULL,                                       -- YYYY-MM(日本時間)
    kind       text NOT NULL CHECK (kind IN ('reply', 'proactive')),
    status     text NOT NULL DEFAULT 'reserved' CHECK (status IN ('reserved', 'sent', 'failed')),
    created_at timestamptz NOT NULL
);
CREATE INDEX line_push_log_month_idx ON line_push_log (month);
CREATE INDEX line_push_log_user_idx ON line_push_log (user_id, created_at);
ALTER TABLE line_push_log ENABLE ROW LEVEL SECURITY;

-- プッシュの枠を取る。返り値: ok / quota(月の上限)/ daily(話しかけの1日の上限)/ duplicate
-- p_known: LINE の API が返した当月の利用数(分からなければ 0)。自前の記録と、大きいほうを使う
CREATE OR REPLACE FUNCTION reserve_my_line_push(
    p_retry_key uuid, p_kind text, p_now timestamptz, p_month text, p_limit integer, p_known integer,
    p_day_start timestamptz, p_daily_limit integer
) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_user_id uuid := app_user_id();
    v_used    integer;
BEGIN
    IF v_user_id IS NULL THEN
        RAISE EXCEPTION 'ユーザーが設定されていません';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('line_push', 0));  -- 同時に送っても、上限を超えない
    IF EXISTS (SELECT 1 FROM line_push_log WHERE retry_key = p_retry_key) THEN
        RETURN 'duplicate';
    END IF;
    IF p_kind = 'proactive' AND (
        SELECT count(*) FROM line_push_log
         WHERE user_id = v_user_id AND kind = 'proactive' AND status <> 'failed' AND created_at >= p_day_start
    ) >= p_daily_limit THEN
        RETURN 'daily';
    END IF;
    SELECT count(*) INTO v_used FROM line_push_log WHERE month = p_month AND status <> 'failed';
    IF greatest(v_used, p_known) >= p_limit THEN
        RETURN 'quota';
    END IF;
    INSERT INTO line_push_log (retry_key, user_id, month, kind, created_at)
    VALUES (p_retry_key, v_user_id, p_month, p_kind, p_now);
    RETURN 'ok';
END
$$;

-- 送信の結果を残す(failed なら、枠を戻す)。自分の分だけ
CREATE OR REPLACE FUNCTION finish_my_line_push(p_retry_key uuid, p_sent boolean) RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp AS $$
    UPDATE line_push_log SET status = CASE WHEN p_sent THEN 'sent' ELSE 'failed' END
     WHERE retry_key = p_retry_key AND user_id = app_user_id()
$$;

-- 0025 の置き換え: 2か月を過ぎた通数の記録も消す
CREATE OR REPLACE FUNCTION purge_line_link_records(p_before timestamptz) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_attempts integer;
    v_codes    integer;
    v_events   integer;
    v_pushes   integer;
BEGIN
    DELETE FROM line_link_attempts WHERE attempted_at < p_before;
    GET DIAGNOSTICS v_attempts = ROW_COUNT;
    DELETE FROM link_codes WHERE channel = 'line' AND created_at < p_before AND expires_at < p_before;
    GET DIAGNOSTICS v_codes = ROW_COUNT;
    DELETE FROM line_events WHERE received_at < p_before;
    GET DIAGNOSTICS v_events = ROW_COUNT;
    DELETE FROM line_push_log WHERE created_at < p_before - interval '62 days';
    GET DIAGNOSTICS v_pushes = ROW_COUNT;
    RETURN v_attempts + v_codes + v_events + v_pushes;
END
$$;

REVOKE ALL ON FUNCTION reserve_my_line_push(uuid, text, timestamptz, text, integer, integer, timestamptz, integer) FROM PUBLIC;
REVOKE ALL ON FUNCTION finish_my_line_push(uuid, boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION reserve_my_line_push(uuid, text, timestamptz, text, integer, integer, timestamptz, integer) TO mycompanion_app;
GRANT EXECUTE ON FUNCTION finish_my_line_push(uuid, boolean) TO mycompanion_app;
