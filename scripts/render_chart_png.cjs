// v4.0：把叠加图（恒指一年 + 牛熊街货重货区/攻擊目標）渲成 PNG，作为 Discord 消息的图片附件。
//
// 为什么要这一步：Discord 的文字消息不能内嵌 HTML/JS，也不预览 SVG，图片必须以附件（PNG/JPG）
// 发送才会在消息里显示。所以「网页里那张图」要在服务器上变成真正的图片文件。
// 路线（用户选的 A）：briefing/render.py 把网页里**同一份** option 落成 chart_overlay.json，
// 这里用 echarts 的 SSR 模式生成 SVG，再交给 @resvg/resvg-js 光栅化成 PNG —— 与网页同一份配置，
// 不需要浏览器、不下载 Chromium。
//
// 用法：node scripts/render_chart_png.cjs <chart_overlay.json> <out.png>
// 退出码：0 成功 ｜ 2 参数/数据问题 ｜ 3 缺依赖（npm i echarts @resvg/resvg-js）｜ 4 渲染异常
//
// 中文渲染：resvg 用系统字体。GitHub runner（ubuntu-latest）在 workflow 里装 fonts-noto-cjk，
// 字体族名由 spec 里的 family 指定（config.CHART_PNG_CJK_FAMILY）。没装字体时中文会变成方块，
// 日志会打印族名便于排查；也可用 CHART_PNG_FONT_FILES="a.ttf;b.ttf" 直接喂字体文件。
"use strict";
const fs = require("fs");
const path = require("path");

function loadEcharts() {
  try { return require("echarts"); } catch (e) { /* 走下面的兜底 */ }
  const cands = [
    process.env.ECHARTS_UMD,
    path.join(__dirname, "..", "_echarts", "echarts.min.js"),
    path.join(__dirname, "..", "..", "_echarts", "echarts.min.js"),
    path.join(__dirname, "..", "node_modules", "echarts", "dist", "echarts.min.js"),
  ].filter(Boolean);
  for (const p of cands) {
    try { if (fs.existsSync(p)) return require(path.resolve(p)); } catch (e) { /* 继续找 */ }
  }
  return null;
}

function loadResvg() {
  try { return require("@resvg/resvg-js").Resvg; } catch (e) { return null; }
}

// echarts SSR 出的 SVG 只有根节点上的 style="background-color:#fff"，resvg 不认 CSS 背景，
// 结果 PNG 是透明底（实测 473,757/572,000 像素 alpha=0）。Discord 深色模式下透明底会把
// 深灰文字糊成一片，所以这里显式垫一层白底矩形（不依赖 resvg 的 background 选项）。
function withWhiteBg(svg, W, H) {
  const m = /^([\s\S]*?<svg[^>]*>)/.exec(svg);
  if (!m) return svg;
  const rect = `<rect x="0" y="0" width="${W}" height="${H}" fill="#FFFFFF"/>`;
  return m[0] + rect + svg.slice(m[0].length);
}

function main() {
  const specPath = process.argv[2];
  const outPath = process.argv[3];
  if (!specPath || !outPath) {
    console.error("用法: node scripts/render_chart_png.cjs <chart_overlay.json> <out.png>");
    process.exit(2);
  }
  if (!fs.existsSync(specPath)) { console.error("找不到 spec: " + specPath); process.exit(2); }
  const spec = JSON.parse(fs.readFileSync(specPath, "utf8"));
  if (!spec || !spec.option || !spec.option.series) {
    console.error("spec 里没有 option.series（叠加图数据不足？）"); process.exit(2);
  }
  const echarts = loadEcharts();
  if (!echarts) {
    console.error("缺 echarts：在仓库根目录跑 npm install（或设 ECHARTS_UMD 指向 echarts.min.js）");
    process.exit(3);
  }
  const Resvg = loadResvg();
  if (!Resvg) {
    console.error("缺 @resvg/resvg-js：在仓库根目录跑 npm install @resvg/resvg-js");
    process.exit(3);
  }
  const W = Math.max(600, Number(spec.width) || 1100);
  const H = Math.max(360, Number(spec.height) || 520);
  const scale = Math.min(4, Math.max(1, Number(spec.scale) || 2));
  const fam = spec.family || "Noto Sans CJK SC";

  // SSR 模式：不建 DOM、不联网，直接把 option 画成 SVG 字符串。
  const ch = echarts.init(null, null, { renderer: "svg", ssr: true, width: W, height: H });
  ch.setOption(spec.option);
  const svg = withWhiteBg(ch.renderToSVGString(), W, H);
  ch.dispose();
  if (!svg || svg.length < 200) { console.error("SVG 太短，图表没画出来：" + (svg || "").length); process.exit(4); }

  const fontOpts = { loadSystemFonts: true, defaultFontFamily: fam, sansSerifFontFamily: fam };
  const ff = (process.env.CHART_PNG_FONT_FILES || "").split(";").filter(Boolean);
  if (ff.length) { fontOpts.fontFiles = ff; }
  const png = new Resvg(svg, {
    fitTo: { mode: "width", value: W * scale },
    background: "#FFFFFF",
    font: fontOpts,
  }).render().asPng();
  fs.writeFileSync(outPath, png);
  console.log("PNG ok: " + outPath + " " + png.length + " bytes（" + (W * scale) + "x" + (H * scale) +
              "，SVG " + svg.length + " chars，字体族 " + fam + "）");
}

try { main(); } catch (e) {
  console.error("渲染异常: " + (e && e.message ? e.message : e));
  process.exit(4);
}
