// 画面の機能の切り替え。ビルドのときに、環境変数(VITE_*)から入れる。

/** 応答ごとの評価(1〜5 と「詳しく」)を出すか。人間評価の期間だけ出す(既定は出さない)。報告は、いつも出す。 */
export const SHOW_RATINGS = import.meta.env.VITE_SHOW_RATINGS === "true";
