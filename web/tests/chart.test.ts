import assert from "node:assert/strict";
import { test } from "node:test";

import { linePath } from "../src/lib/chart.ts";

const xOf = (index: number) => 52 + 10 * (index + 0.5);
const yOf = (value: number) => 200 - value;

/** 把路径拆成 [命令, x, y] 三元组，便于逐点断言。 */
function parse(d: string): Array<[string, number, number]> {
  return d
    .split(" ")
    .filter(Boolean)
    .map((token) => {
      const command = token[0];
      const [x, y] = token.slice(1).split(",").map(Number);
      return [command, x, y] as [string, number, number];
    });
}

test("无缺口：首点 M、其余 L，x 用原始索引", () => {
  const d = linePath([10, 20, 30], xOf, yOf);
  assert.deepEqual(parse(d), [
    ["M", xOf(0), yOf(10)],
    ["L", xOf(1), yOf(20)],
    ["L", xOf(2), yOf(30)],
  ]);
});

test("中间有 null：断开并在缺口后重新发 M，x 不左移", () => {
  const d = linePath([10, null, 30, 40], xOf, yOf);
  const points = parse(d);
  assert.deepEqual(points, [
    ["M", xOf(0), yOf(10)],
    ["M", xOf(2), yOf(30)],
    ["L", xOf(3), yOf(40)],
  ]);
  // 关键回归：第三个点必须落在原始索引 2 的 x 上，而不是压缩索引 1
  assert.notEqual(points[1][1], xOf(1));
});

test("前导 null（MA20 前 19 根）：最长的一段以 M 开头", () => {
  const values = [null, null, null, 5, 6];
  const d = linePath(values, xOf, yOf);
  assert.ok(d.startsWith("M"), `路径必须以 M 开头，实际：${d}`);
  assert.deepEqual(parse(d), [
    ["M", xOf(3), yOf(5)],
    ["L", xOf(4), yOf(6)],
  ]);
});

test("多段缺口：每段各自 M 开头，段内 L", () => {
  const d = linePath([1, null, null, 2, null, 3], xOf, yOf);
  assert.deepEqual(parse(d).map((p) => p[0]), ["M", "M", "M"]);
  assert.deepEqual(parse(d).map((p) => p[1]), [xOf(0), xOf(3), xOf(5)]);
});

test("全 null / 空序列：返回空串（不产出以 L 开头的废路径）", () => {
  assert.equal(linePath([null, null], xOf, yOf), "");
  assert.equal(linePath([], xOf, yOf), "");
});

test("NaN 与 Infinity 当作缺口，不画到图外", () => {
  const d = linePath([1, Number.NaN, 2, Number.POSITIVE_INFINITY, 3], xOf, yOf);
  assert.deepEqual(parse(d).map((p) => p[1]), [xOf(0), xOf(2), xOf(4)]);
  assert.ok(!d.includes("NaN"));
});

test("digits 控制坐标精度", () => {
  const d = linePath([1.23456], () => 12.34567, () => 98.76543, 2);
  assert.equal(d, "M12.35,98.77");
});