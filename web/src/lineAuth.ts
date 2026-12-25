// LINE のメニューから開いたときのサインイン(LINE ログイン。本体仕様書 §13.4.8)。ふだんのサインイン(auth.ts)を包む。
// - URL に from=line があるときだけ、LINE の認可の画面へ移る。印はすぐに消す(再読み込みや、サインアウトのあとに、勝手に入り直さない)。
// - state・nonce・PKCE の検証用の値と、セッションの値は、タブの一時保存領域(sessionStorage)に置く。Cookie と localStorage は使わない。
// - どこで失敗しても、いつものサインイン(メール)に戻す。自動でやり直さない(LINE との間を行き来し続けない)。

import { type AuthLike, SignInRequired } from "./auth";

const PENDING = "line-signin-pending"; // 認可の画面へ移っているあいだの値
const SESSION = "line-signin-session";
const AUTHORIZE = "https://access.line.me/oauth2/v2.1/authorize";
const RETURN_PATH = "/chat";

type Pending = { state: string; nonce: string; verifier: string };
type Session = { token: string; createdAt: number; usedAt: number; idleMs: number; maxMs: number };

/** 画面を移る処理(テストで差し替える)。 */
export type Go = (url: string) => void;

export class LineAuth implements AuthLike {
  private readonly inner: AuthLike;
  private readonly apiUrl: string;
  private readonly fetcher: typeof fetch;
  private readonly go: Go;
  private started: Promise<boolean> | null = null;
  private session: Session | null = null;
  notice = "";

  constructor(
    inner: AuthLike,
    apiUrl: string,
    fetcher: typeof fetch = (...args) => fetch(...args),
    go: Go = (url) => window.location.replace(url),
  ) {
    this.inner = inner;
    this.apiUrl = apiUrl;
    this.fetcher = fetcher;
    this.go = go;
  }

  method(): "email" | "line" {
    return this.session ? "line" : "email";
  }

  start(): Promise<boolean> {
    this.started ??= this.begin();
    return this.started;
  }

  private async begin(): Promise<boolean> {
    const query = new URLSearchParams(window.location.search);
    const pending = read<Pending>(PENDING);
    if (pending && query.has("state") && (query.has("code") || query.has("error"))) {
      // LINE の画面から戻ってきた
      sessionStorage.removeItem(PENDING);
      cleanUrl();
      const code = query.get("code");
      if (code && query.get("state") === pending.state && (await this.finish(code, pending))) return true;
      this.notice ||= "LINE でサインインできませんでした。メールでサインインしてください。";
      return this.inner.start();
    }
    sessionStorage.removeItem(PENDING);
    const saved = read<Session>(SESSION);
    if (saved && alive(saved)) {
      if (query.get("from") === "line") cleanUrl();
      this.session = saved;
      return true;
    }
    sessionStorage.removeItem(SESSION);
    if (query.get("from") === "line" || saved) {
      // メニューから開いたか、LINE で入ったセッションが切れたあとの再表示
      cleanUrl();
      if (await this.leave()) return new Promise(() => undefined); // 画面を移るので、待たせておく
    }
    return this.inner.start();
  }

  /** LINE の認可の画面へ移る。使えない(設定がない、API に届かない)ときは false。 */
  private async leave(): Promise<boolean> {
    try {
      const response = await this.fetcher(`${this.apiUrl}/v1/line/signin`);
      const { channel_id: channelId } = (await response.json()) as { channel_id?: string | null };
      if (!response.ok || !channelId) return false;
      const pending: Pending = { state: random(), nonce: random(), verifier: random() };
      const challenge = base64url(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(pending.verifier)));
      sessionStorage.setItem(PENDING, JSON.stringify(pending));
      const params = new URLSearchParams({
        response_type: "code",
        client_id: channelId,
        redirect_uri: redirectUri(),
        state: pending.state,
        scope: "openid", // 名前・画像・メールアドレスは求めない
        nonce: pending.nonce,
        code_challenge: challenge,
        code_challenge_method: "S256",
      });
      this.go(`${AUTHORIZE}?${params}`);
      return true;
    } catch {
      return false;
    }
  }

  private async finish(code: string, pending: Pending): Promise<boolean> {
    try {
      const response = await this.fetcher(`${this.apiUrl}/v1/line/signin`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ code, code_verifier: pending.verifier, nonce: pending.nonce, redirect_uri: redirectUri() }),
      });
      const body = (await response.json()) as { token: string; idle_seconds: number; max_seconds: number; message?: string };
      if (!response.ok) {
        this.notice = body.message ?? "";
        return false;
      }
      const now = Date.now();
      this.save({ token: body.token, createdAt: now, usedAt: now, idleMs: body.idle_seconds * 1000, maxMs: body.max_seconds * 1000 });
      return true;
    } catch {
      return false;
    }
  }

  private save(session: Session | null) {
    this.session = session;
    if (session) sessionStorage.setItem(SESSION, JSON.stringify(session));
    else sessionStorage.removeItem(SESSION);
  }

  /** メールでのサインイン。LINE で入っているときは、先に出る(削除などの操作に、メールでのサインインが要るとき)。 */
  async signIn(): Promise<boolean> {
    await this.leaveLine();
    return this.inner.signIn();
  }

  async signOut(): Promise<void> {
    if (await this.leaveLine()) return;
    await this.inner.signOut();
  }

  private async leaveLine(): Promise<boolean> {
    const session = this.session;
    if (!session) return false;
    this.save(null);
    // サーバーの側のセッションも消す。届かなくても、期限で切れる
    await this.fetcher(`${this.apiUrl}/v1/line/signin`, {
      method: "DELETE",
      headers: { Authorization: `Bearer ${session.token}` },
    }).catch(() => undefined);
    return true;
  }

  async token(): Promise<string> {
    if (!this.session) return this.inner.token();
    if (!alive(this.session)) {
      // 入力中の文字を失わないよう、勝手に画面を移らない。保存した値は残し、読み込み直したときに LINE で入り直す
      throw new SignInRequired("サインインの有効期限が切れました。画面を読み込み直してください。");
    }
    this.save({ ...this.session, usedAt: Date.now() });
    return this.session.token;
  }
}

function alive(session: Session): boolean {
  const now = Date.now();
  return now < session.usedAt + session.idleMs && now < session.createdAt + session.maxMs;
}

function read<T>(key: string): T | null {
  try {
    return JSON.parse(sessionStorage.getItem(key) ?? "null") as T | null;
  } catch {
    return null;
  }
}

function redirectUri(): string {
  return window.location.origin + RETURN_PATH;
}

/** 認可コードや印を、URL と履歴に残さない。 */
function cleanUrl() {
  window.history.replaceState(null, "", window.location.pathname);
}

function random(): string {
  return base64url(crypto.getRandomValues(new Uint8Array(32)).buffer);
}

function base64url(buffer: ArrayBuffer): string {
  return btoa(String.fromCharCode(...new Uint8Array(buffer))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
