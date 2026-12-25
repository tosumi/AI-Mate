// @vitest-environment jsdom
// LINE のメニューから開いたときのサインインのテスト(本体仕様書 §13.4.8)。

import { beforeEach, describe, expect, it, vi } from "vitest";
import type { AuthLike } from "./auth";
import { LineAuth } from "./lineAuth";

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
const session = { token: "line_abc", idle_seconds: 1800, max_seconds: 43200 };

function setup(url: string, replies: Record<string, () => Response> = {}) {
  window.history.replaceState(null, "", url);
  const calls: { method: string; body?: string; auth?: string }[] = [];
  const fetcher = vi.fn(async (_url: unknown, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    calls.push({ method, body: init?.body as string, auth: (init?.headers as Record<string, string>)?.Authorization });
    return (replies[method] ?? (() => json(method === "GET" ? { channel_id: "123" } : session)))();
  });
  const inner = { start: vi.fn(async () => false), signIn: vi.fn(async () => false), signOut: vi.fn(async () => undefined), token: vi.fn(async () => "entra"), method: () => "email" as const, notice: "" };
  const gone: string[] = [];
  const auth = new LineAuth(inner as AuthLike, "https://api.example", fetcher as unknown as typeof fetch, (to) => gone.push(to));
  return { auth, inner, gone, calls };
}

async function leaveToLine() {
  const first = setup("/chat?from=line");
  void first.auth.start();
  await vi.waitFor(() => expect(first.gone).toHaveLength(1));
  return new URL(first.gone[0]);
}

beforeEach(() => {
  sessionStorage.clear();
  vi.useRealTimers();
});

describe("LineAuth", () => {
  it("印がなければ、いつものサインインのまま(LINE にも API にも行かない)", async () => {
    const { auth, inner, gone, calls } = setup("/chat");
    expect(await auth.start()).toBe(false);
    expect(await auth.token()).toBe("entra");
    expect([inner.start.mock.calls.length, gone.length, calls.length, auth.method()]).toEqual([1, 0, 0, "email"]);
  });

  it("メニューから開くと、ID だけを求めて LINE へ移り、戻るとサインインが終わる", async () => {
    const to = await leaveToLine();
    expect(to.origin + to.pathname).toBe("https://access.line.me/oauth2/v2.1/authorize");
    expect(to.searchParams.get("scope")).toBe("openid");
    expect(to.searchParams.get("code_challenge_method")).toBe("S256");
    expect(window.location.search).toBe("");

    const back = setup(`/chat?code=c1&state=${to.searchParams.get("state")}`);
    expect(await back.auth.start()).toBe(true);
    const sent = JSON.parse(back.calls[0].body!);
    expect(sent).toMatchObject({ code: "c1", nonce: to.searchParams.get("nonce"), redirect_uri: `${window.location.origin}/chat` });
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(sent.code_verifier));
    const encoded = btoa(String.fromCharCode(...new Uint8Array(digest))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
    expect(encoded).toBe(to.searchParams.get("code_challenge"));
    expect(window.location.search).toBe("");
    expect([await back.auth.token(), back.auth.method(), back.inner.start.mock.calls.length]).toEqual(["line_abc", "line", 0]);
    expect(localStorage.length).toBe(0);
    expect(document.cookie).toBe("");

    const reload = setup("/chat"); // 再表示しても、続きから使える
    expect(await reload.auth.start()).toBe(true);
    expect(reload.auth.method()).toBe("line");
  });

  it("state が違う・取り消した・API が断ったときは、メールのサインインに戻り、自動でやり直さない", async () => {
    await leaveToLine();
    const forged = setup("/chat?code=c1&state=forged");
    expect(await forged.auth.start()).toBe(false);
    expect([forged.calls.length, forged.inner.start.mock.calls.length]).toEqual([0, 1]);
    expect(forged.auth.notice).toContain("メールで");

    const denied = await leaveToLine();
    const cancelled = setup(`/chat?error=access_denied&state=${denied.searchParams.get("state")}`);
    expect(await cancelled.auth.start()).toBe(false);
    expect(cancelled.calls).toHaveLength(0);

    const again = await leaveToLine();
    const refused = setup(`/chat?code=c1&state=${again.searchParams.get("state")}`, { POST: () => json({ message: "連携していません" }, 403) });
    expect(await refused.auth.start()).toBe(false);
    expect([refused.auth.notice, refused.gone.length]).toEqual(["連携していません", 0]);
  });

  it("LINE ログインを設定していない、または API に届かないときは、いつものサインインにする", async () => {
    for (const reply of [() => json({ channel_id: null }), () => json({}, 503), () => { throw new Error("offline"); }]) {
      const { auth, inner, gone } = setup("/chat?from=line", { GET: reply });
      expect(await auth.start()).toBe(false);
      expect([inner.start.mock.calls.length, gone.length]).toEqual([1, 0]);
    }
  });

  it("期限が切れたら断り、読み込み直すと LINE で入り直す", async () => {
    const to = await leaveToLine();
    const back = setup(`/chat?code=c1&state=${to.searchParams.get("state")}`);
    await back.auth.start();
    const later = Date.now() + 31 * 60_000;
    vi.spyOn(Date, "now").mockReturnValue(later);
    await expect(back.auth.token()).rejects.toThrow("読み込み直して");
    const reload = setup("/chat");
    void reload.auth.start();
    await vi.waitFor(() => expect(reload.gone).toHaveLength(1));
    vi.restoreAllMocks();
  });

  it("サインアウトと、メールでのサインインは、LINE のセッションを消す", async () => {
    for (const action of ["signOut", "signIn"] as const) {
      const to = await leaveToLine();
      const back = setup(`/chat?code=c1&state=${to.searchParams.get("state")}`);
      await back.auth.start();
      await back.auth[action]();
      expect(back.calls[back.calls.length - 1]).toMatchObject({ method: "DELETE", auth: "Bearer line_abc" });
      expect(back.inner[action].mock.calls.length).toBe(action === "signIn" ? 1 : 0);
      expect([sessionStorage.length, back.auth.method()]).toEqual([0, "email"]);
    }
  });
});
