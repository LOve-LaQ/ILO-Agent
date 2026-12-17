// 把 backend/translate_readmes.py preview 导出的 preview-data.json 渲染成可直接双击打开的静态预览页。
// 用法（在 frontend 目录下）：
//   node scripts/build-translation-preview.mjs
// 产物：docs/translation-preview/index.html（中文译文 / 英文原文可切换；逐段译文与 AI 中文导读分开标识）

import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import ReactMarkdown from 'react-markdown';
import rehypeRaw from 'rehype-raw';
import rehypeSanitize, { defaultSchema } from 'rehype-sanitize';
import remarkBreaks from 'remark-breaks';
import remarkGfm from 'remark-gfm';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, '..', '..');
const OUT_DIR = path.join(ROOT, 'docs', 'translation-preview');
const DATA_PATH = process.argv[2] || path.join(OUT_DIR, 'preview-data.json');
const OUT_PATH = path.join(OUT_DIR, 'index.html');

const schema = {
  ...defaultSchema,
  tagNames: [...(defaultSchema.tagNames ?? []), 'details', 'summary'],
  strip: [...(defaultSchema.strip ?? []), 'script', 'style'],
  attributes: {
    ...defaultSchema.attributes,
    '*': [...(defaultSchema.attributes?.['*'] ?? []), 'align'],
    img: [...(defaultSchema.attributes?.img ?? []), 'align', 'width', 'height', 'loading'],
  },
};

const components = {
  img: () => null,
  picture: () => null,
  a: ({ href, children, node: _node, ...props }) =>
    React.createElement(
      'a',
      {
        ...props,
        href,
        target: '_blank',
        rel: 'noopener noreferrer',
      },
      children,
    ),
};

function renderMd(md) {
  const html = renderToStaticMarkup(
    React.createElement(
      ReactMarkdown,
      {
        remarkPlugins: [remarkGfm, remarkBreaks],
        rehypePlugins: [rehypeRaw, [rehypeSanitize, schema]],
        components,
      },
      md || '',
    ),
  );
  // 去掉远程图片节点（徽章/截图）：静态预览页不该向第三方发请求，也避免离线时卡加载
  return html
    .replace(/<picture[\s\S]*?<\/picture>/gi, '')
    .replace(/<img\b[^>]*>/gi, '')
    .replace(/<a\b[^>]*>\s*<\/a>/gi, '');
}

function esc(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

const STOP_LABEL = {
  appendix: '命中附录类标题后停止（附录不翻）',
  budget: '达到正文预算上限后停止',
};

const data = JSON.parse(fs.readFileSync(DATA_PATH, 'utf8'));
const cards = data.cards || [];

const navHtml = cards
  .map(
    (c, i) =>
      `<a class="nav-item" href="#card-${i + 1}"><span class="nav-idx">${String(i + 1).padStart(2, '0')}</span>` +
      `<span class="nav-title">${esc(c.title)}</span><span class="nav-stars">★ ${Number(c.stars || 0).toLocaleString()}</span></a>`,
  )
  .join('\n');

const cardsHtml = cards
  .map((c, i) => {
    const tr = c.translation || {};
    const meta = tr.meta || {};
    const stop = meta.stopped_at ? STOP_LABEL[meta.stopped_at] || meta.stopped_at : '完整覆盖（未触发停止条件）';
    const appendix = (meta.appendix_skipped || []).join(' / ');
    const warnings = (meta.warnings || []).join('；');
    const digest = c.digest?.content_digest_zh;
    return `
<article class="card" id="card-${i + 1}">
  <header class="card-head">
    <div class="card-title-row">
      <h2>${esc(c.title)}</h2>
      <span class="badge gold">★ ${Number(c.stars || 0).toLocaleString()}</span>
      <span class="badge ${c.fingerprint_match ? 'ok' : 'bad'}">${c.fingerprint_match ? '指纹一致' : '指纹不一致'}</span>
    </div>
    <div class="card-links">
      <a href="${esc(c.source_url)}" target="_blank" rel="noopener noreferrer">${esc(c.source_url)}</a>
      <span class="muted">· ${esc(c.item_id)}</span>
    </div>
  </header>

  ${digest ? `<section class="digest"><div class="digest-tag">AI 中文导读（模型生成，非逐段译文，与下方译文分开存储）</div><p>${esc(digest)}</p></section>` : ''}

  <div class="tabs" role="tablist">
    <button class="tab active" data-pane="zh" type="button">中文译文（默认）</button>
    <button class="tab" data-pane="en" type="button">英文原文</button>
  </div>
  <div class="provenance zh-only">
    <span class="tag">中文译文 · 逐段翻译</span>
    <span>engine=<code>${esc(tr.engine)}</code> · mode=<code>${esc(tr.mode)}</code> · status=<code>${esc(tr.status)}</code></span>
    <span>单元 ${meta.units_translated ?? '?'}/${meta.units_total ?? '?'} · 原文 ${tr.translated_source_chars ?? '?'} 字符 → 译文 ${tr.zh_chars ?? '?'} 字符</span>
    <span>停止条件：${esc(stop)}${appendix ? `（附录跳过：${esc(appendix)}）` : ''}</span>
    <span>source_fingerprint=<code>${esc(c.source_fingerprint)}</code></span>
    ${warnings ? `<span class="warn">校验提示：${esc(warnings)}</span>` : ''}
  </div>
  <div class="provenance en-only" hidden>
    <span class="tag gray">英文原文 · raw_content（从未被替换）</span>
    <span>共 ${c.raw_content?.length ?? 0} 字符${c.source_truncated ? '（快照本身已截断）' : ''}</span>
  </div>

  <div class="pane markdown zh-pane">${renderMd(c.content_zh)}</div>
  <div class="pane markdown en-pane" hidden>${renderMd(c.raw_content)}</div>
</article>`;
  })
  .join('\n');

const okCount = cards.filter((c) => c.fingerprint_match).length;
const html = `<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>README 逐段中文翻译 · 试点 ${cards.length} 篇预览</title>
<style>
  :root { --bg:#f6f7f9; --panel:#fff; --text:#1f2328; --muted:#656d76; --line:#e3e6ea; --accent:#0b63ce; --green:#1a7f37; --red:#cf222e; --gold:#9a6700; --warn:#9a6700; }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--text); font: 17px/1.8 -apple-system, "Segoe UI", "Microsoft YaHei", "PingFang SC", sans-serif; }
  a { color: var(--accent); }
  code { background:#eef1f4; padding:1px 5px; border-radius:4px; font-size:13px; font-family: ui-monospace, Consolas, monospace; }
  .layout { display:grid; grid-template-columns: 280px minmax(0, 1fr); gap: 24px; max-width: 1320px; margin: 0 auto; padding: 24px; }
  aside { position: sticky; top: 16px; align-self: start; max-height: calc(100vh - 32px); overflow:auto; background:var(--panel); border:1px solid var(--line); border-radius:12px; padding:16px; }
  aside h1 { font-size:18px; margin:0 0 6px; }
  aside .sub { font-size:13px; color:var(--muted); margin-bottom:12px; line-height:1.5; }
  .nav-item { display:flex; gap:8px; align-items:baseline; padding:6px 8px; border-radius:8px; text-decoration:none; color:var(--text); font-size:14px; }
  .nav-item:hover { background:#f0f4f9; }
  .nav-idx { color:var(--muted); font-size:12px; width:20px; flex:none; }
  .nav-title { flex:1; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .nav-stars { color:var(--gold); font-size:12px; flex:none; }
  main { min-width:0; }
  .top { background:var(--panel); border:1px solid var(--line); border-radius:12px; padding:20px 24px; margin-bottom:24px; }
  .top h1 { margin:0 0 8px; font-size:22px; }
  .top p { margin:4px 0; color:var(--muted); font-size:15px; }
  .card { background:var(--panel); border:1px solid var(--line); border-radius:12px; padding:24px; margin-bottom:28px; scroll-margin-top: 16px; }
  .card-title-row { display:flex; flex-wrap:wrap; align-items:center; gap:10px; }
  .card-title-row h2 { margin:0; font-size:21px; }
  .badge { font-size:12px; padding:2px 8px; border-radius:999px; border:1px solid var(--line); white-space:nowrap; }
  .badge.gold { color:var(--gold); border-color:#e7d3a1; background:#fff8e7; }
  .badge.ok { color:var(--green); border-color:#b6e0c2; background:#eef9f1; }
  .badge.bad { color:var(--red); border-color:#f3b8bd; background:#fff0f1; }
  .card-links { margin:6px 0 0; font-size:14px; }
  .muted { color:var(--muted); }
  .digest { margin:16px 0 4px; padding:12px 16px; border-left:4px solid #7c5cff; background:#f6f3ff; border-radius:0 8px 8px 0; }
  .digest-tag { font-size:12px; font-weight:600; color:#5b3fd6; margin-bottom:4px; }
  .digest p { margin:0; font-size:15px; }
  .tabs { display:flex; gap:8px; margin:18px 0 10px; }
  .tab { cursor:pointer; font:inherit; font-size:14px; padding:6px 16px; border-radius:8px; border:1px solid var(--line); background:#fff; color:var(--text); }
  .tab.active { background:var(--accent); border-color:var(--accent); color:#fff; }
  .provenance { display:flex; flex-wrap:wrap; gap:6px 14px; font-size:12.5px; color:var(--muted); background:#fafbfc; border:1px dashed var(--line); border-radius:8px; padding:10px 12px; margin-bottom:16px; }
  .tag { font-weight:600; color:var(--green); }
  .tag.gray { color:var(--muted); }
  .warn { color:var(--warn); }
  .markdown { padding-top: 6px; }
  .markdown h1, .markdown h2, .markdown h3, .markdown h4 { line-height:1.4; margin:1.4em 0 .6em; }
  .markdown h1 { font-size:26px; border-bottom:1px solid var(--line); padding-bottom:8px; }
  .markdown h2 { font-size:22px; border-bottom:1px solid var(--line); padding-bottom:6px; }
  .markdown h3 { font-size:19px; }
  .markdown h4 { font-size:17px; }
  .markdown p { margin:.7em 0; }
  .markdown ul, .markdown ol { padding-left: 1.6em; }
  .markdown li { margin:.3em 0; }
  .markdown img { display:none; }
  .markdown pre { background:#0d1117; color:#e6edf3; padding:14px 16px; border-radius:8px; overflow:auto; font-size:13.5px; line-height:1.55; }
  .markdown pre code { background:transparent; padding:0; color:inherit; font-size:inherit; }
  .markdown blockquote { margin:.8em 0; padding:.2em 1em; border-left:4px solid var(--line); color:var(--muted); }
  .markdown table { border-collapse:collapse; margin:12px 0; font-size:14.5px; display:block; overflow:auto; }
  .markdown th, .markdown td { border:1px solid var(--line); padding:6px 12px; }
  .markdown th { background:#f6f8fa; }
  .markdown hr { border:none; border-top:1px solid var(--line); margin:20px 0; }
  @media (max-width: 900px) { .layout { grid-template-columns: 1fr; padding:12px; } aside { position:static; max-height:none; } }
</style>
</head>
<body>
<div class="layout">
  <aside>
    <h1>翻译试点预览</h1>
    <div class="sub">批次 <code>${esc(data.batch)}</code><br/>共 ${cards.length} 篇 · 指纹一致 ${okCount} 篇<br/>生成于 ${esc((data.generated_at || '').slice(0, 19).replace('T', ' '))} UTC</div>
    ${navHtml}
  </aside>
  <main>
    <section class="top">
      <h1>README 逐段中文翻译 · 试点 ${cards.length} 篇</h1>
      <p>默认展示中文译文，可逐篇切换英文原文。翻译对象：<strong>正文 + 标题结构</strong>；附录、贡献名单、许可证不翻译；代码 / 链接 / 图片 / HTML 原样保留。</p>
      <p>标识区分：<strong style="color:var(--green)">中文译文 · 逐段翻译</strong>（engine=workbuddy-assistant，存于 readme_translations）与 <strong style="color:#5b3fd6">AI 中文导读</strong>（模型生成摘要，另一个字段）分开显示；英文原文 raw_content 从未被替换。</p>
    </section>
    ${cardsHtml}
  </main>
</div>
<script>
document.querySelectorAll('.card').forEach(function (card) {
  var tabs = card.querySelectorAll('.tab');
  tabs.forEach(function (tab) {
    tab.addEventListener('click', function () {
      var pane = tab.dataset.pane;
      tabs.forEach(function (t) { t.classList.toggle('active', t === tab); });
      card.querySelector('.zh-pane').hidden = pane !== 'zh';
      card.querySelector('.en-pane').hidden = pane !== 'en';
      card.querySelector('.zh-only').hidden = pane !== 'zh';
      card.querySelector('.en-only').hidden = pane !== 'en';
    });
  });
});
</script>
</body>
</html>`;

fs.writeFileSync(OUT_PATH, html, 'utf8');
console.log(`wrote ${OUT_PATH} (${cards.length} cards, ${(Buffer.byteLength(html, 'utf8') / 1024).toFixed(0)} KB)`);
