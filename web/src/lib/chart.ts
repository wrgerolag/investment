/** 图表路径的纯函数（不依赖 React/DOM，便于用 `node --test` 直接验证）。 */

/**
 * 按**原始索引**生成折线路径：null 处断开，缺口后第一个非空点发 `M`。
 *
 * 为什么不能先 filter 掉 null 再画：蜡烛、均线、成交量柱、日期刻度都用原始索引
 * 定位，折线若用压缩索引，序列里只要有一个 null（停牌 / 缺净值），
 * 整条线就会左移，与蜡烛和刻度对不上。
 *
 * 为什么缺口后要重新发 `M`：SVG 路径没有 moveto 就以 `L` 开头时浏览器不画；
 * 而跨缺口继续用 `L` 会把两个不相邻的交易日连成一条斜线，凭空造出走势。
 */
export function linePath(
  values: ReadonlyArray<number | null>,
  xOf: (index: number) => number,
  yOf: (value: number) => number,
  digits = 1,
): string {
  const parts: string[] = [];
  let started = false;
  values.forEach((value, index) => {
    if (value == null || !Number.isFinite(value)) {
      started = false;
      return;
    }
    parts.push(`${started ? "L" : "M"}${xOf(index).toFixed(digits)},${yOf(value).toFixed(digits)}`);
    started = true;
  });
  return parts.join(" ");
}