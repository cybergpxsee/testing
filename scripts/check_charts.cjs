// scripts/check_charts.mjs —— 本地无浏览器验证图表：用 ECharts 的 SSR/SVG 模式把 briefing.html
// 里每个图表跑一遍，报告 (1) 是否抛错 (2) 有没有把 formatter 当文字打印 (3) 画出了多少元素。
// 前置：把 echarts.min.js 放到本目录上层的 _echarts/，或设置环境变量 ECHARTS_UMD 指向它。
//   node scripts/check_charts.mjs <briefing.html>
// 退出码：0 全部 OK；1 有图表抛错或出现函数字面量。
const fs = require("fs");
const path = require("path");

const cands = [process.env.ECHARTS_UMD,
  path.join(__dirname, "..", "_echarts", "echarts.min.js"),
  path.join(__dirname, "..", "..", "_echarts", "echarts.min.js"),
  path.join(__dirname, "..", "node_modules", "echarts", "dist", "echarts.min.js"),
  path.join(process.env.HOME || "", ".cache", "echarts.min.js")].filter(Boolean);
const umd = cands.find(p => fs.existsSync(p));
if (!umd) {
  console.error("找不到 echarts.min.js（放 _echarts/echarts.min.js 或设 ECHARTS_UMD）");
  process.exit(2);
}
const echarts = require(umd);

const htmlPath = process.argv[2];
if (!htmlPath) { console.error("用法: node scripts/check_charts.mjs <briefing.html>"); process.exit(2); }
const html = fs.readFileSync(htmlPath, "utf8");

// 新版 init 形如： (function(){try{...ch.setOption({...});CHARTS.push(ch);}catch(...
const anchor = ".setOption(";
let bad = 0, idx = 0, seen = 0;
while (true) {
  const i = html.indexOf(anchor, idx);
  if (i < 0) break;
  let j = i + anchor.length, depth = 0, end = -1;
  for (let k = j; k < html.length; k++) {
    const c = html[k];
    if (c === "{") depth++;
    else if (c === "}") { depth--; if (depth === 0) { end = k; break; } }
  }
  if (end < 0) { console.log("⚠ setOption 括号没配对，跳过"); idx = i + anchor.length; continue; }
  const raw = html.slice(j, end + 1);
  const before = html.slice(Math.max(0, i - 240), i);
  const ids = [...before.matchAll(/getElementById\('(\w+)'\)/g)].map(m => m[1]);
  const dom = ids.length ? ids[ids.length - 1] : `chart#${seen}`;
  seen++;
  let opt;
  try {
    opt = JSON.parse(raw);
  } catch (e) {
    console.log(`[${dom}] ✗ option 不是纯 JSON（说明有 JS 函数/注释混进去）：${e.message}`);
    bad++; idx = end; continue;
  }
  try {
    const ch = echarts.init(null, null, { renderer: "svg", ssr: true, width: 1000, height: 460 });
    ch.setOption(opt);
    const svg = ch.renderToSVGString();
    ch.dispose();
    const texts = [...svg.matchAll(/<text[^>]*>([\s\S]*?)<\/text>/g)].map(t => t[1].trim());
    const fnLit = texts.filter(t => /function\s*\(/.test(t));
    const marks = { paths: (svg.match(/<path/g) || []).length, texts: texts.length };
    const status = fnLit.length ? "⚠ 函数被当文字打印" : "OK";
    if (fnLit.length) bad++;
    console.log(`[${dom}] ${status}  path=${marks.paths} text=${marks.texts}` +
      (fnLit.length ? "  例: " + fnLit.slice(0, 2).map(s => s.slice(0, 50)).join(" / ") : ""));
  } catch (e) {
    console.log(`[${dom}] ✗ setOption 抛错：${(e && e.message) || e}`);
    bad++;
  }
  idx = end + 1;
}
console.log(`\n共 ${seen} 个图表，问题 ${bad} 个`);
process.exit(bad ? 1 : 0);
