// LINE との連携(本体仕様書 §13.4.3、§15.1 の M12 の手順2)。コードの発行、連携の結果の表示、解除。
// コードは画面の状態にだけ持ち、ブラウザの保存領域には置かない。

import { useEffect, useState } from "react";
import type { Api, LineLink, LineLinkCode } from "./api";
import { useRefreshOnOpen } from "./useRefreshOnOpen";

const POLL_MS = 4000; // コードを表示しているあいだ、連携できたかを確かめる間隔

export function LineLinkSection({ api, active }: { api: Api; active: boolean }) {
  const [link, setLink] = useState<LineLink | null>(null);
  const [code, setCode] = useState<LineLinkCode | null>(null);
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);

  // 状況を読めないとき(古いサーバーなど)は、この欄を出さない
  useEffect(() => {
    api.lineLink().then(setLink, () => undefined);
  }, [api]);
  useRefreshOnOpen(active, () => api.lineLink().then(setLink, () => undefined));

  // コードを表示しているあいだだけ: LINE 側で連携が済んだか、期限が切れたかを確かめる
  useEffect(() => {
    if (!code || !active) return;
    let stopped = false;
    const timer = window.setInterval(async () => {
      const expired = Date.now() >= Date.parse(code.expires_at);
      try {
        const next = await api.lineLink();
        if (stopped) return;
        setLink(next);
        if (next.linked) {
          setCode(null);
          setMessage("LINE と連携しました。");
          return;
        }
      } catch {
        // つながらないときは、次の回に確かめ直す
      }
      if (expired && !stopped) {
        setCode(null);
        setMessage("コードの期限が切れました。もう一度発行してください。");
      }
    }, POLL_MS);
    return () => {
      stopped = true;
      window.clearInterval(timer);
    };
  }, [api, active, code]);

  async function run(action: () => Promise<void>) {
    setBusy(true);
    setMessage("");
    try {
      await action();
    } catch (e) {
      setMessage((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  const issue = (version: string) => run(async () => setCode(await api.issueLineCode(version)));

  const setPush = (enabled: boolean) =>
    run(async () => {
      const { push_enabled } = await api.setLinePush(enabled);
      setLink((current) => current && { ...current, push_enabled });
    });

  const setAutoSignin = (enabled: boolean) =>
    run(async () => {
      const { auto_signin } = await api.setLineAutoSignin(enabled, link!.notice.version);
      setLink((current) => current && { ...current, auto_signin });
    });

  async function unlink() {
    if (!window.confirm("LINE との連携を解除しますか。会話と記憶は残ります。")) return;
    await run(async () => {
      await api.unlinkLine();
      setLink(await api.lineLink());
      setMessage("連携を解除しました。");
    });
  }

  if (!link || (!link.enabled && !link.linked)) return null;
  return (
    <>
      <h2>LINE との連携</h2>
      {link.linked ? (
        <>
          <p className="hint">
            LINE と連携しています{link.linked_at && `(${new Date(link.linked_at).toLocaleDateString("ja-JP")} から)`}。
            覚えのない連携のときは、すぐに解除してください。
          </p>
          {link.push_enabled !== undefined && (
            <>
              <label>
                <input
                  type="checkbox"
                  checked={link.push_enabled}
                  onChange={(e) => setPush(e.target.checked)}
                  disabled={busy}
                />{" "}
                ペルソナからの話しかけを、LINE で受け取る
              </label>
              <p className="hint">
                LINE の通知やロック画面に、メッセージの本文が表示されます。1日1通までで、届くのは 9〜10時、11〜14時、18〜21時のあいだです。
                「設定」の「ペルソナから話しかけること」も、オンにしてください。LINE で話しかけたペルソナが、LINE で話す相手になります。
              </p>
            </>
          )}
          {link.auto_signin !== undefined && (
            <>
              <label>
                <input
                  type="checkbox"
                  checked={link.auto_signin}
                  onChange={(e) => setAutoSignin(e.target.checked)}
                  disabled={busy}
                />{" "}
                LINE から自動でサインインする
              </label>
              <p className="hint">
                LINE のメニューの「Web を開く」から、メールの確認なしで入れます。あなたの LINE を開ける人は、Web の会話と記憶も見られます。
                アカウントの削除、データの書き出し、同意の変更には、メールでのサインインが必要です。
              </p>
            </>
          )}
          <button onClick={unlink} disabled={busy}>連携を解除する</button>
        </>
      ) : code ? (
        <>
          <p className="link-code" aria-label="連携のコード">{code.code}</p>
          <p className="hint">
            {new Date(code.expires_at).toLocaleTimeString("ja-JP", { hour: "2-digit", minute: "2-digit" })} まで、1回だけ使えます。
          </p>
          <ol>
            <li>
              <a href={code.add_friend_url} target="_blank" rel="noreferrer">公式アカウント</a>を、LINE の友だちに追加する
            </li>
            <li>トークに、このコードを送る</li>
            <li>LINE に出る確認のボタンを押す</li>
          </ol>
        </>
      ) : (
        <>
          <p className="hint">LINE の公式アカウントから、ペルソナと話せるようにします。次のことを確認してください。</p>
          <ul>
            {link.notice.items.map((item) => <li key={item}>{item}</li>)}
          </ul>
          <button onClick={() => issue(link.notice.version)} disabled={busy}>連携のコードを発行する</button>
        </>
      )}
      {message && <p role="status">{message}</p>}
    </>
  );
}
