// 会話の最後を、入力欄のすぐ上に見せ続ける。
//
// 入力欄は画面の下に固定している(sticky)ので、ページのいちばん下まで送れば、入力欄は会話のあとの本来の位置に収まり、
// 吹き出しが裏に入らない。送る量を部品の高さから計算しない(評価・報告の欄などが増えても、計算に漏れない)。
// 送り直すのは、次のとき。
// - 吹き出しが変わったとき(`changed`)
// - 会話や入力欄の高さが変わったとき(評価・報告の欄、折り返し、ほかのタブから戻ったとき)
// - 画面の高さが変わったとき(スマートフォンのキーボード・ツールバー)
// 上にさかのぼって読んでいるあいだは、新しい吹き出しが出るまで送らない。

import { useEffect, useRef, type RefObject } from "react";

const NEAR = 40; // いちばん下とみなす幅(px)

export function useStickToEnd(logRef: RefObject<HTMLElement | null>, inputRef: RefObject<HTMLElement | null>, changed: unknown) {
  const follow = useRef(true);

  useEffect(() => {
    const log = logRef.current;
    if (!log || log.offsetParent === null) return; // ほかのタブを見ているあいだは、そのタブを動かさない
    follow.current = true;
    toEnd();
  }, [changed, logRef]);

  useEffect(() => {
    const log = logRef.current;
    const input = inputRef.current;
    if (!log || !input) return;
    const hidden = () => log.offsetParent === null;
    let lastY = window.scrollY;
    let known: Element[] = []; // すでに開いている、評価・報告の欄

    const onScroll = () => {
      if (hidden()) return;
      const rest = document.documentElement.scrollHeight - window.scrollY - window.innerHeight;
      if (rest <= NEAR) follow.current = true;
      else if (window.scrollY < lastY) follow.current = false; // 利用者が上に送った
      lastY = window.scrollY;
    };
    const keep = () => {
      if (hidden()) return;
      if (follow.current) toEnd();
      const panels = [...log.querySelectorAll(".feedback-panel")];
      const opened = panels.find((panel) => !known.includes(panel));
      known = panels;
      if (!opened) return;
      // 開いたばかりの欄を見せる(途中の吹き出しの欄は、いちばん下まで送ると、画面から出てしまう)
      log.style.setProperty("--chat-input-height", `${input.offsetHeight}px`);
      opened.scrollIntoView({ block: "nearest" });
    };
    const onViewport = () => {
      // キーボードで入力しているあいだは、ブラウザが入力欄を見せるのに任せる(閉じたときに送り直す)
      if (!(document.activeElement instanceof HTMLTextAreaElement)) keep();
    };
    const onBlur = () => window.setTimeout(onViewport, 300); // キーボードが閉じきってから

    const observer = new ResizeObserver(keep);
    observer.observe(log);
    observer.observe(input);
    window.addEventListener("scroll", onScroll, { passive: true });
    window.addEventListener("resize", onViewport);
    window.visualViewport?.addEventListener("resize", onViewport);
    input.addEventListener("focusout", onBlur);
    return () => {
      observer.disconnect();
      window.removeEventListener("scroll", onScroll);
      window.removeEventListener("resize", onViewport);
      window.visualViewport?.removeEventListener("resize", onViewport);
      input.removeEventListener("focusout", onBlur);
    };
  }, [logRef, inputRef]);
}

function toEnd() {
  window.scrollTo(0, document.documentElement.scrollHeight);
}
