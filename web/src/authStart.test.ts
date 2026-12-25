// メールのサインインの準備の順序(本体仕様書 §13.4.8)。
// LINE で入ったときは start を呼ばないので、signIn の側でも、MSAL の準備を済ませてから始める。
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.stubGlobal("window", { location: { origin: "https://web.example" } });
const calls: string[] = [];
vi.mock("@azure/msal-browser", () => ({
  InteractionRequiredAuthError: class extends Error {},
  PublicClientApplication: class {
    private ready = false;
    async initialize() {
      calls.push("initialize");
      this.ready = true;
    }
    async handleRedirectPromise() {
      calls.push("handleRedirectPromise");
      return null;
    }
    getAllAccounts() {
      return [];
    }
    async ssoSilent() {
      throw new Error("サインインしていない");
    }
    async loginRedirect() {
      if (!this.ready) throw Object.assign(new Error(), { errorCode: "uninitialized_public_client_application" });
      calls.push("loginRedirect");
    }
  },
}));

import { Auth } from "./auth";

const config = { apiUrl: "", authority: "https://x.example/", tenantId: "t", clientId: "c", apiScope: "s" };

describe("メールのサインインの準備", () => {
  beforeEach(() => void calls.splice(0));

  it("start を呼んでいなくても(LINE で入ったあと)、準備をしてから始める", async () => {
    await new Auth(config as ConstructorParameters<typeof Auth>[0]).signIn();
    expect(calls).toEqual(["initialize", "handleRedirectPromise", "loginRedirect"]);
  });

  it("start のあとは、準備をくり返さない", async () => {
    const auth = new Auth(config as ConstructorParameters<typeof Auth>[0]);
    expect(await auth.start()).toBe(false);
    await auth.signIn();
    expect(calls).toEqual(["initialize", "handleRedirectPromise", "loginRedirect"]);
  });
});
