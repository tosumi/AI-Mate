-- =====================================================================
-- 0024_line_link: LINE との連携(リンクコード方式。本体仕様書 §13.4.3、§15.1 の M12 の手順2)
--
-- - 流れ: Web・CLI で発行(issue)→ LINE のトークに送る(claim)→ LINE 側の確認のボタン(confirm)→ 連携。
--   claim と confirm は、user_id が分かる前の処理なので、resolve_user と同じく、所有者の権限の関数で行う。
-- - 1つの LINE アカウントと1つの user_id が、1対1で紐づく。
-- - コードの失敗は、**LINE のアカウントごと**に数える(外れたコードは、どの行にも当たらないため)。
--   数えるための表には、LINE の識別子そのものではなく、ハッシュを置く。
-- - アプリのロールは、連携とコードの行を、直接は書けない(関数だけ)。読めるのは、自分の行だけ。
-- =====================================================================

ALTER TABLE link_codes
    ADD COLUMN notice_version text,        -- 発行のときに表示した説明の版
    ADD COLUMN claimed_by text,            -- コードを送った LINE アカウント(識別子のハッシュ)
    ADD COLUMN claimed_at timestamptz;

ALTER TABLE channel_identities
    ADD COLUMN notice_version text;        -- 連携のときに表示した説明の版

-- 1人のユーザーが持てる連携は、チャンネルごとに1つ
CREATE UNIQUE INDEX channel_identities_one_per_user ON channel_identities (channel, user_id);

-- コードの失敗の記録(ユーザーのデータではない。関数からだけ読み書きする。24時間を過ぎたらワーカーが消す)
CREATE TABLE line_link_attempts (
    attempt_id     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    line_user_hash text NOT NULL,
    attempted_at   timestamptz NOT NULL
);
CREATE INDEX line_link_attempts_idx ON line_link_attempts (line_user_hash, attempted_at);
ALTER TABLE line_link_attempts ENABLE ROW LEVEL SECURITY;

-- 書き込みは、下の関数だけで行う(他人の LINE の識別子を、直接は登録できないようにする)
REVOKE INSERT, DELETE ON channel_identities FROM mycompanion_app;
REVOKE INSERT, UPDATE ON link_codes FROM mycompanion_app;

CREATE OR REPLACE FUNCTION line_user_hash(p_line_user_id text) RETURNS text
LANGUAGE sql IMMUTABLE SET search_path = public, pg_temp AS $$
    SELECT encode(sha256(convert_to('line:' || p_line_user_id, 'UTF8')), 'hex')
$$;

-- 自分の連携用のコードを発行する。前の未使用のコードは、使えなくする。
-- 返り値: issued / already_linked / limit
CREATE OR REPLACE FUNCTION issue_my_line_code(
    p_code_hash text, p_notice_version text, p_now timestamptz, p_expires_at timestamptz, p_hourly_limit integer
) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_user_id uuid := app_user_id();
BEGIN
    IF v_user_id IS NULL THEN
        RAISE EXCEPTION 'ユーザーが設定されていません';
    END IF;
    -- 同時に発行しても、回数の上限を超えないようにする
    PERFORM pg_advisory_xact_lock(hashtextextended('line_code:' || v_user_id::text, 0));
    IF EXISTS (SELECT 1 FROM channel_identities WHERE channel = 'line' AND user_id = v_user_id) THEN
        RETURN 'already_linked';
    END IF;
    IF (SELECT count(*) FROM link_codes
         WHERE user_id = v_user_id AND channel = 'line' AND created_at > p_now - interval '1 hour') >= p_hourly_limit THEN
        RETURN 'limit';
    END IF;
    UPDATE link_codes SET expires_at = p_now
     WHERE user_id = v_user_id AND channel = 'line' AND used_at IS NULL AND expires_at > p_now;
    INSERT INTO link_codes (code_hash, user_id, channel, created_at, expires_at, notice_version)
    VALUES (p_code_hash, v_user_id, 'line', p_now, p_expires_at, p_notice_version);
    RETURN 'issued';
END
$$;

-- LINE のトークに送られたコードを確かめ、そのアカウントの確認待ちにする(まだ連携しない)。
-- 返り値: claimed / invalid / locked / already_linked
CREATE OR REPLACE FUNCTION claim_line_code(
    p_line_user_id text, p_code_hash text, p_now timestamptz, p_max_attempts integer
) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_hash text := line_user_hash(p_line_user_id);
BEGIN
    IF p_line_user_id IS NULL OR p_line_user_id = '' THEN
        RAISE EXCEPTION 'LINE の識別子は必須です';
    END IF;
    -- 同時に送っても、失敗の上限を超えて試せないようにする
    PERFORM pg_advisory_xact_lock(hashtextextended('line_link:' || v_hash, 0));
    IF EXISTS (SELECT 1 FROM channel_identities WHERE channel = 'line' AND channel_user_id = p_line_user_id) THEN
        RETURN 'already_linked';
    END IF;
    IF (SELECT count(*) FROM line_link_attempts
         WHERE line_user_hash = v_hash AND attempted_at > p_now - interval '1 hour') >= p_max_attempts THEN
        RETURN 'locked';
    END IF;
    UPDATE link_codes c SET claimed_by = v_hash, claimed_at = p_now
      FROM users u
     WHERE c.code_hash = p_code_hash AND c.channel = 'line' AND c.used_at IS NULL AND c.expires_at > p_now
       AND (c.claimed_by IS NULL OR c.claimed_by = v_hash)
       AND u.user_id = c.user_id AND u.status = 'active';
    IF FOUND THEN
        RETURN 'claimed';
    END IF;
    INSERT INTO line_link_attempts (line_user_hash, attempted_at) VALUES (v_hash, p_now);
    INSERT INTO audit_logs (ts, actor_type, actor_id, action) VALUES (p_now, 'system', 'line_link', 'line_link_failed');
    RETURN 'invalid';
END
$$;

-- 確認のボタンが押されたら、連携する。返り値: linked / expired / already_linked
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
        INSERT INTO channel_identities (channel, channel_user_id, user_id, linked_at, notice_version)
        VALUES ('line', p_line_user_id, v_user_id, p_now, v_notice);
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

-- 連携済みの LINE アカウントから、user_id を引く(利用できるユーザーだけ。なければ NULL)
CREATE OR REPLACE FUNCTION resolve_line_user(p_line_user_id text) RETURNS uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT i.user_id FROM channel_identities i JOIN users u ON u.user_id = i.user_id
     WHERE i.channel = 'line' AND i.channel_user_id = p_line_user_id AND u.status = 'active'
$$;

-- 自分の連携を解除する。未使用のコードも使えなくする。会話と記憶は残す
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
    DELETE FROM channel_identities WHERE channel = 'line' AND user_id = v_user_id;
    v_linked := FOUND;
    IF v_linked THEN
        INSERT INTO audit_logs (ts, actor_type, actor_id, action, target_user_id)
        VALUES (p_now, 'user', v_user_id::text, 'line_unlinked', v_user_id);
    END IF;
    RETURN v_linked;
END
$$;

-- 古い失敗の記録とコードを消す(ワーカーが、毎時呼ぶ)
CREATE OR REPLACE FUNCTION purge_line_link_records(p_before timestamptz) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_attempts integer;
    v_codes    integer;
BEGIN
    DELETE FROM line_link_attempts WHERE attempted_at < p_before;
    GET DIAGNOSTICS v_attempts = ROW_COUNT;
    DELETE FROM link_codes WHERE channel = 'line' AND created_at < p_before AND expires_at < p_before;
    GET DIAGNOSTICS v_codes = ROW_COUNT;
    RETURN v_attempts + v_codes;
END
$$;

REVOKE ALL ON FUNCTION line_user_hash(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION issue_my_line_code(text, text, timestamptz, timestamptz, integer) FROM PUBLIC;
REVOKE ALL ON FUNCTION claim_line_code(text, text, timestamptz, integer) FROM PUBLIC;
REVOKE ALL ON FUNCTION confirm_line_link(text, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION resolve_line_user(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION unlink_my_line(timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION purge_line_link_records(timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION issue_my_line_code(text, text, timestamptz, timestamptz, integer) TO mycompanion_app;
GRANT EXECUTE ON FUNCTION claim_line_code(text, text, timestamptz, integer) TO mycompanion_app;
GRANT EXECUTE ON FUNCTION confirm_line_link(text, timestamptz) TO mycompanion_app;
GRANT EXECUTE ON FUNCTION resolve_line_user(text) TO mycompanion_app;
GRANT EXECUTE ON FUNCTION unlink_my_line(timestamptz) TO mycompanion_app;
GRANT EXECUTE ON FUNCTION purge_line_link_records(timestamptz) TO mycompanion_app;
