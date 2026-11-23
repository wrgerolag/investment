/**
 * 纯文本渲染的小工具。
 *
 * 后端的提示语（`check_freshness().message`、`market_score.warnings`）同时供
 * CLI 与日报使用，那里是 Markdown，所以带 `**告警**` 与 `` `afc sync` `` 标记。
 * SPA 的横幅 / 卡片是**纯文本**渲染（没有 Markdown 解析器），直接展示会把
 * 星号和反引号原样露出来。
 *
 * 这里只做「去掉强调标记」，不引入解析器、也不改后端文案（改了 CLI 与日报
 * 也得跟着改，而且 Markdown 语义是对的）。
 */
export function plainText(text: string): string {
  return text.replace(/\*\*(.+?)\*\*/g, "$1").replace(/`([^`]+)`/g, "$1");
}
