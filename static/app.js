/* 圆桌界面逻辑。
   结构：基础工具 → 弹窗与提示 → Markdown 渲染 → 外观偏好 → 智能体与用量 → 侧栏与对话列表 → 对话流 → 输入坞 → 抽屉 → 设置 → 启动。
   与测试的约定：#feed #pinned #jobs .job[data-id] .jt [data-act] #newConv #retryJobs #pollStatus #jobsStatus
   #f #prompt #send #stop #file #pathInput #chips #targets select.fam/.lvl/.model 这些钩子保持不变。 */
"use strict";
const $ = s => document.querySelector(s);
const $$ = s => [...document.querySelectorAll(s)];
let tieView = "";

// ---------- 基础：接口 ----------
const AUTH = window.ROUNDTABLE_AUTH || ["X-Roundtable-Token", ""];
function api(url, opts = {}){
  const headers = new Headers(opts.headers);
  headers.set(AUTH[0], AUTH[1]);
  headers.set("Content-Type", "application/json");
  return fetch(url, {...opts, headers, mode:"same-origin", redirect:"error"});
}
async function apiJson(url, opts){
  const response = await api(url, opts);
  const text = await response.text();
  let data;
  try { data = JSON.parse(text); } catch {}
  if (!response.ok || data?.error || !data || typeof data !== "object" || Array.isArray(data)) {
    const plain = response.headers.get("Content-Type")?.startsWith("text/plain") && !/^\s*</.test(text);
    const reason = typeof data?.error === "string" && data.error.trim() ||
      (plain && text.trim().slice(0, 200)) || `响应异常（HTTP ${response.status}）`;
    throw Object.assign(new Error(reason), {status:response.status, isolationBaseline:data?.isolation_baseline});
  }
  return data;
}
function esc(t){
  const d = document.createElement("div"); d.textContent = t == null ? "" : String(t);
  return d.innerHTML.replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}
const pref = {
  get(k, d){ try { const v = localStorage.getItem("ui." + k); return v === null ? d : JSON.parse(v); } catch(e){ return d; } },
  set(k, v){ try { localStorage.setItem("ui." + k, JSON.stringify(v)); } catch(e){} }
};
async function copyText(text){
  try { await navigator.clipboard.writeText(text); return true; }
  catch (e) {
    const ta = document.createElement("textarea");
    ta.value = text; ta.style.cssText = "position:fixed;opacity:0;left:-9999px";
    document.body.append(ta); ta.select();
    let ok = false; try { ok = document.execCommand("copy"); } catch(_){}
    ta.remove(); return ok;
  }
}
const host = () => window.chrome && window.chrome.webview;

// ---------- 弹窗与提示（不再用浏览器原生的 alert / confirm / prompt） ----------
// window.roundtableDialogs 可以注入替代实现（页面测试用它接管弹窗）。
const ui = {
  toast(msg, kind = "info", ms){
    const box = $("#toasts");
    const t = document.createElement("div");
    t.className = "toast " + kind;
    t.setAttribute("role", kind === "error" ? "alert" : "status");
    t.innerHTML = `<div class="msg"></div><button type="button" title="关闭">×</button>`;
    t.querySelector(".msg").textContent = msg;
    const close = () => t.remove();
    t.querySelector("button").onclick = close;
    box.append(t);
    setTimeout(close, ms || (kind === "error" ? 9000 : 2600));
    return t;
  },
  alert(msg){
    const d = window.roundtableDialogs;
    if (window.RT_T) msg = window.RT_T(String(msg));
    if (d && d.alert) return d.alert(msg);
    ui.toast(msg, "error");
  },
  async confirm(msg, o = {}){
    const d = window.roundtableDialogs;
    if (window.RT_T) msg = window.RT_T(String(msg));
    if (d && d.confirm) return !!(await d.confirm(msg));
    return (await modal({title: o.title || "请确认", msg, ok: o.ok || "确定", danger: o.danger})) === true;
  },
  async prompt(msg, value = "", o = {}){
    const d = window.roundtableDialogs;
    if (window.RT_T) msg = window.RT_T(String(msg));
    if (d && d.prompt) return d.prompt(msg, value);
    return modal({title: o.title || msg, msg: o.title ? msg : "", input: value, ok: o.ok || "确定"});
  }
};
// 通用小弹窗：确认（返回 true/false）或输入（返回文字，取消返回 null）。
let modalQueue = Promise.resolve();
function modal(options){
  const result = modalQueue.then(() => showSmallDialog(options));
  modalQueue = result.catch(() => {});
  return result;
}
function showSmallDialog({title, msg, input, ok, danger}){
  const dlg = $("#dlg"), field = $("#dlgInput");
  $("#dlgTitle").textContent = title || "";
  $("#dlgMsg").textContent = msg || "";
  $("#dlgMsg").hidden = !msg;
  field.hidden = input === undefined;
  field.value = input === undefined ? "" : input;
  $("#dlgOk").textContent = ok || "确定";
  $("#dlgOk").className = "btn" + (danger ? " danger" : "");
  return new Promise(resolve => {
    const done = v => { cleanup(); if (dlg.open) dlg.close(); resolve(v); };
    const onSubmit = e => { e.preventDefault(); done(input === undefined ? true : field.value); };
    const onCancel = e => { e.preventDefault(); done(input === undefined ? false : null); };
    const cleanup = () => {
      $("#dlgForm").removeEventListener("submit", onSubmit);
      $("#dlgCancel").removeEventListener("click", onCancel);
      dlg.removeEventListener("cancel", onCancel);
    };
    $("#dlgForm").addEventListener("submit", onSubmit);
    $("#dlgCancel").addEventListener("click", onCancel);
    dlg.addEventListener("cancel", onCancel);
    dlg.showModal();
    if (input !== undefined) { field.focus(); field.select(); } else $("#dlgOk").focus();
  });
}
for (const dialog of $$("dialog")) dialog.addEventListener("keydown", e => {
  if (e.key !== "Tab") return;
  const controls = [...dialog.querySelectorAll("button:enabled, input:enabled, select:enabled, textarea:enabled, a[href]")]
    .filter(el => el.tabIndex >= 0 && el.getClientRects().length);
  const first = controls[0], last = controls.at(-1);
  if (e.target === (e.shiftKey ? first : last)) {
    e.preventDefault();
    (e.shiftKey ? last : first).focus();
  }
});

// ---------- Markdown 渲染：marked + DOMPurify + KaTeX 公式 + 代码高亮 + 本地文件芯片 ----------
if (window.marked) marked.use({gfm: true, breaks: false});
if (window.hljs) hljs.configure({ignoreUnescapedHTML: true});
window.DOMPurify?.addHook("afterSanitizeAttributes", node => {
  // 回复里的网址在新窗口（桌面窗口里是系统浏览器）打开，不把圆桌页面本身跳走
  if (node.nodeName === "A" && /^https?:/i.test(node.getAttribute("href") || "")) {
    node.setAttribute("target", "_blank");
    node.setAttribute("rel", "noopener noreferrer");
  } else if (node.nodeName === "A" && node.hasAttribute("href") && !/^(mailto:|#)/i.test(node.getAttribute("href"))) {
    // 其他相对链接（比如 README.md）：点了不跳走，改为复制它在工作区里的路径
    let p = node.getAttribute("href");
    try { p = decodeURIComponent(p); } catch(e){}
    node.removeAttribute("href");
    node.setAttribute("data-rel", p.replace(/#.*$/, ""));
    node.setAttribute("class", "file-chip");
    node.setAttribute("title", "左键打开，右键更多");
  }
  if (node.nodeName === "IMG") {
    node.removeAttribute("srcset");
    if (!/^data:/i.test(node.getAttribute("src") || "")) node.removeAttribute("src");
  }
});
// 让 Markdown 分词器识别公式，代码和链接属性仍由它们各自的分词器处理。
function markdownMath(source){
  const math = [];
  const owner = crypto.randomUUID();
  const display = /^(?:\$\$([\s\S]+?)\$\$|\\\[([\s\S]+?)\\\])/;
  const inline = /^(?:\\\(([^\n]+?)\\\)|\$(?![\s$])([^$\n]{1,300}?)(?<![\s\\])\$(?![\w$]))/;
  const placeholder = token => {
    const index = math.push(token) - 1;
    return `<span data-rt-math="${owner}-${index}"></span>`;
  };
  const parser = new marked.Marked({gfm: true, breaks: false, extensions: [{
    name: "rtDisplay", level: "block",
    start(src){ return src.search(/(?:^|\n)(?=\$\$|\\\[)/); },
    tokenizer(src){
      const m = display.exec(src);
      if (m) return {type:"rtDisplay", raw:m[0], tex:(m[1] || m[2]).trim(), display:true};
    },
    renderer(token){ return `<div class="katex-block">${placeholder(token)}</div>\n`; }
  }, {
    name: "rtMath", level: "inline",
    start(src){ return src.search(/\$|\\[([]/); },
    tokenizer(src){
      const block = display.exec(src);
      if (block) return {type:"rtMath", raw:block[0], tex:(block[1] || block[2]).trim(), display:true};
      const m = inline.exec(src);
      if (m && !(m[2] && /^[\d.,\s]+$/.test(m[2])))
        return {type:"rtMath", raw:m[0], tex:(m[1] || m[2]).trim(), display:false};
    },
    renderer: placeholder
  }]});
  const clean = DOMPurify.sanitize(fileChips(parser.parse(source)), {RETURN_DOM_FRAGMENT:true});
  for (const node of clean.querySelectorAll("span[data-rt-math]")) {
    const marker = node.dataset.rtMath;
    if (!marker.startsWith(owner + "-")) continue;
    const entry = math[Number(marker.slice(owner.length + 1))];
    if (!entry) continue;
    node.removeAttribute("data-rt-math");
    if (!window.katex || node.closest("pre,code,kbd,samp")) {
      node.replaceWith(document.createTextNode(entry.raw));
      continue;
    }
    try { katex.render(entry.tex, node, {displayMode:entry.display, throwOnError:false, trust:false}); }
    catch { node.textContent = entry.raw; }
  }
  const host = document.createElement("div");
  host.append(clean);
  return host.innerHTML;
}
// [xxx.py](file:///D:/...#L12) 这类本机文件链接：变成可点的芯片，点击复制路径
// 也认 Codex 常写的 /D:/... 和 D:/... 这种不带 file:// 的本机路径链接（否则点了会在圆桌里跳走）
function fileChips(html){
  return html.replace(/<a href="((?:file:\/\/\/|\/)?[A-Za-z](?::|%3A)(?:\/|%5C|\\)[^"]*)"(?: title="[^"]*")?>([\s\S]*?)<\/a>/gi, (m, href, text) => {
    let raw = href.replace(/&amp;/g, "&").replace(/^file:\/\/\//i, "").replace(/^\//, "");
    let line = "";
    const hm = raw.match(/#L?(\d+)(?:-L?\d+)?$/i);
    if (hm) { line = hm[1]; raw = raw.slice(0, hm.index); }
    let path;
    try { path = decodeURIComponent(raw); } catch(e) { path = raw; }
    path = path.replace(/\//g, "\\");
    const lm = !line && path.match(/:(\d+)$/);
    if (lm) { line = lm[1]; path = path.slice(0, lm.index); }
    return `<span class="file-chip" data-path="${esc(path)}" title="${esc(path)}（左键打开，右键更多）">📄 ${text}${line ? `<span class="ln">:${esc(line)}</span>` : ""}</span>`;
  });
}
function md(t){
  t = t == null ? "" : String(t);
  try {
    if (window.marked && window.DOMPurify) {
      if (!/\$|\\[([]/.test(t)) return DOMPurify.sanitize(fileChips(marked.parse(t)));
      return markdownMath(t);
    }
  } catch(e){}
  return `<div style="white-space:pre-wrap">${esc(t)}</div>`;
}
// 渲染后加工：表格独立横滚、代码块卡片（语言名 / 复制 / 换行）、语法高亮
function enhance(root){
  root.querySelectorAll("table").forEach(t => {
    if (t.parentElement.classList.contains("table-wrap")) return;
    const w = document.createElement("div"); w.className = "table-wrap";
    t.replaceWith(w); w.append(t);
  });
  root.querySelectorAll("pre > code").forEach(code => {
    const pre = code.parentElement;
    if (pre.parentElement.classList.contains("code-card")) return;
    const lang = ((code.className.match(/language-([\w+#.-]+)/) || [])[1] || "").toLowerCase();
    const card = document.createElement("div"); card.className = "code-card";
    card.innerHTML = `<div class="code-head"><span class="lang">${esc(lang || "text")}</span>` +
      `<button type="button" class="code-wrap" title="自动换行">换行</button><button type="button" class="code-copy">复制</button></div>`;
    pre.replaceWith(card); card.append(pre);
    const text = code.textContent;
    if (!window.hljs || text.length > 60000) return;
    try {
      if (lang && hljs.getLanguage(lang)) hljs.highlightElement(code);
      else if (!lang && text.length < 8000) {
        const r = hljs.highlightAuto(text);
        if (r.relevance >= 5) { code.innerHTML = r.value; code.classList.add("hljs"); card.querySelector(".lang").textContent = r.language || "text"; }
      }
    } catch(e){}
  });
}

// ---------- 外观偏好：主题 / 字号 / 阅读宽度 / 并行回答排法 ----------
const THEMES = {system: "主题：跟随系统", light: "主题：浅色", dark: "主题：深色"};
const darkQuery = window.matchMedia ? matchMedia("(prefers-color-scheme: dark)") : null;
function themeMode(){ try { return localStorage.getItem("theme") || "system"; } catch(e){ return "system"; } }
function applyTheme(mode = themeMode()){
  try { localStorage.setItem("theme", mode); } catch(e){}
  const dark = mode === "dark" || (mode === "system" && !!darkQuery?.matches);
  document.documentElement.setAttribute("data-theme", dark ? "dark" : "light");
  $("#themeBtn").title = THEMES[mode] || THEMES.system;
  $("#themeBtn").textContent = mode === "dark" ? "🌙" : mode === "light" ? "☀" : "🌗";
  try { host()?.postMessage("theme:" + (dark ? "dark" : "light")); } catch(e){}   // 桌面窗口同步标题栏明暗
}
darkQuery?.addEventListener?.("change", () => { if (themeMode() === "system") applyTheme("system"); });
$("#themeBtn").onclick = () => {
  const order = ["system", "light", "dark"];
  applyTheme(order[(order.indexOf(themeMode()) + 1) % 3]);
};
function applyFont(px = pref.get("font", 15)){
  px = Math.max(13, Math.min(18, +px || 15));
  pref.set("font", px);
  document.documentElement.style.setProperty("--text-base", px + "px");
}
$("#fontUp").onclick = () => applyFont(pref.get("font", 15) + 1);
$("#fontDown").onclick = () => applyFont(pref.get("font", 15) - 1);
function applyWidth(w = pref.get("width", "normal")){
  pref.set("width", w);
  $("#app").classList.toggle("wide", w === "wide");
  $("#widthBtn").classList.toggle("on", w === "wide");
  $("#widthBtn").title = w === "wide" ? "阅读宽度：宽屏（点一下换回标准）" : "阅读宽度：标准（点一下换宽屏）";
}
$("#widthBtn").onclick = () => applyWidth(pref.get("width", "normal") === "wide" ? "normal" : "wide");
function applyView(v = pref.get("view", "stream")){
  if (!["stream", "tabs", "cols"].includes(v)) v = "stream";
  pref.set("view", v);
  $$("#viewSeg button").forEach(b => b.classList.toggle("on", b.dataset.view === v));
  $$(".ev-group").forEach(g => setGroupView(g, v));
}
$("#viewSeg").onclick = e => { const v = e.target.dataset?.view; if (v) applyView(v); };

// ---------- 智能体：参会条、模型选择、会话、用量 ----------
const HINTS = {
  workflow: "独立提案、评选、分工、整合、核验，按返工上限修订。",
  direct: "同一条指令同时发给选中的智能体，各自独立回答。",
  collab: "主持人拆分任务 → 各自并行完成自己那份 → 主持人汇总整合。",
  review: "作者先完成 → 其他人挑错提问 → 作者逐条回应修改，重复若干轮。",
  debate: "第 1 轮各自回答 → 看到别人的答案后反驳、修正（可设轮数）→ 主席综合共识、分歧和立场变化。全程只读。",
  pipeline: "互审 · 接力：作者先做，其他人按勾选顺序一个接一个接着检查、改进、补全。"
};
// 接力（以前叫“流水线”）现在是互审里的一种方式：内部模式名仍是 pipeline，旧对话和模板照样能用
const MODE_SHORT = {direct: "直接", collab: "分工", review: "互审", debate: "辩论", pipeline: "互审·接力", workflow:"工作流"};
// ---------- 角色预设（每家弹出框里选；发送时带上） ----------
const ROLE_PRESETS = ["安全审查", "性能", "可维护性", "反方辩手", "产品 / 用户视角", "测试"];
let roles = {};
try { roles = JSON.parse(localStorage.getItem("roles") || "{}") || {}; } catch(e){ roles = {}; }
function saveRoles(){ try { localStorage.setItem("roles", JSON.stringify(roles)); } catch(e){} }
function roleOptions(cur){
  const list = ROLE_PRESETS.includes(cur) || !cur ? ROLE_PRESETS : [cur, ...ROLE_PRESETS];
  return `<option value="">（不指定）</option>` + list.map(r => `<option value="${esc(r)}" ${r === cur ? "selected" : ""}>${esc(r)}</option>`).join("") +
    `<option value="__custom">自定义…</option>`;
}
let mode = "direct", agents = [], cur = null, since = 0, timer = null, WS = "";
// 默认名字和颜色：智能体列表还没加载到时，消息里也能显示对
const colors = {system: "var(--system)", user: "var(--accent)", claude: "var(--claude)", codex: "var(--codex)", antigravity: "var(--antigravity)", deepseek: "var(--deepseek)"};
const labels = {system: "系统", user: "你", claude: "Claude Code", codex: "ChatGPT Codex", antigravity: "Gemini / Antigravity", deepseek: "DeepSeek"};
const SHORT = {claude: "Claude", codex: "Codex", antigravity: "Gemini", deepseek: "DeepSeek"};
const loginRuns = new Map();   // 登录：家 -> 这一次登录的编号（再点一次就换新编号，旧的等待自动停）


let agentCatalog = [];
function storedMap(name){
  try {
    const value=JSON.parse(localStorage.getItem(name) || "{}");
    if (value && typeof value==="object" && !Array.isArray(value)) return value;
  } catch(e){}
  return {};
}
// A second window may change startup preferences, never a draft's current recipients.
const windowPicker = {models:storedMap("models"), modelSources:storedMap("modelSources")};
function persistPicker(keys){
  try {
    for (const [name,choices] of Object.entries(windowPicker)) {
      const saved=storedMap(name);
      for (const key of keys) {
        if (Object.hasOwn(choices,key)) saved[key]=choices[key];
        else delete saved[key];
      }
      localStorage.setItem(name,JSON.stringify(saved));
    }
  } catch(e) {
    ui.toast(meetingText("当前选择只在此窗口生效。","This selection applies only to this window."),"info");
  }
}
function sourceName(key,g){
  if (g.name) return g.name;
  const t=meetingText, name=providerSpec[key==="antigravity"?"gemini":key]?.name || key;
  if (g.text_only) return name+" · "+t("API 直连","Direct API");
  if (key==="antigravity") return "Antigravity";
  if (g.connection==="api_key") return name+" · "+t("本机 API 密钥","Local API key");
  if (g.connection==="provider") return name+" · "+t("本机服务商","Local provider");
  if (key==="deepseek" && g.needs_consent) return t("DeepSeek 账号","DeepSeek account");
  return name+t(" 账号"," account");
}
function activeAgent(main, saved){
  if (!main.sources?.length) return {...main,stale:!!saved?.source};
  const preferred=main.sources.find(g=>g.source===(saved?.source || ""));
  const group=preferred || main.sources.find(g=>!g.source) || main.sources[0];
  const stale=!!saved?.source && (!preferred || group.revision!==saved.revision);
  return {...main, families:[], text_only:false, ...group, connection_id:group.revision || "",
          groupName:sourceName(main.key,group),stale,short:providerSpec[main.key==="antigravity"?"gemini":main.key]?.name || main.short};
}
function familyChoices(g){
  const rows=(g.families || []).map(f=>({...f}));
  const known=new Set(rows.flatMap(f=>f.levels.length ? f.levels.map(l=>f.base+(f.sep||"-")+l) : [f.base]));
  return rows.concat(g.models.filter(m=>!known.has(m)).map(base=>({base,label:base,levels:[]})));
}
function sourceMenu(a,cur){
  const t=meetingText;
  if (!a.sources) return "";
  return `<div class="source-list" data-no-i18n>${a.sources.map(g=>{
    const ready=g.available && (g.running || g.needs_consent);
    const note=g.desktop_only ? t("仅桌面配置，需在 Harness 同步到 headless","Desktop only. Sync to headless in Harness.") :
      !ready ? (window.RT_T?.(g.available?g.running_note:g.note) || t("暂不可用","Unavailable")) : "";
    const kind=g.needs_consent?t("点击授权","Allow access") : g.text_only?t("仅文本","Text only") :
      g.source.startsWith("dsh-")?"Harness":g.source.startsWith("codex-")?"Codex CLI":"";
    return `<section class="source-group">
      <h5><span>${esc(sourceName(a.key,g))}</span><small>${esc(kind)}</small></h5>
      ${familyChoices(g).map((f,i)=>{
        // Translate built-in display labels only. Provider aliases belong to the user.
        const label=a.key==="claude" && !g.text_only && (!g.source || g.source==="native")
          ? (window.RT_T?.(f.label) ?? f.label) : f.label;
        const isCurrent=g.source===a.source && (cur===f.base || f.levels.some(l=>cur===f.base+(f.sep||"-")+l));
        return `<button class="source-choice" data-k="${esc(a.key)}" data-source="${esc(g.source)}" data-index="${i}"
          type="button" aria-pressed="${!!isCurrent}" title="${esc(f.model_id || label)}" ${ready?"":"disabled"}>
          <span>${esc(label)}</span>${isCurrent?'<span aria-hidden="true">✓</span>':""}</button>`;
      }).join("")}
      ${note?`<div class="hint">${esc(note)}</div>`:""}
    </section>`;
  }).join("")}</div>`;
}
function rememberSource(k,group,model){
  windowPicker.modelSources[k]={source:group.source||"",revision:group.revision||""};
  windowPicker.models[k]=model;
  persistPicker([k]);
}
function selectedSources(targets){
  return Object.fromEntries(agents.filter(a=>a.source && targets.includes(a.key)).map(a=>[a.key,a.source]));
}
async function chooseSource(btn){
  const key=btn.dataset.k, previous=agents.find(a=>a.key===key);
  let group=previous.sources.find(g=>g.source===btn.dataset.source);
  if (!group?.available || (!group.running && !group.needs_consent)) return;
  if (group.needs_consent) {
    if (!await ui.confirm(meetingText("允许圆桌调用 Harness 桌面账号，并把它设为 DeepSeek 默认接法？其他来源会保留。请在 Harness 中完成登录。",
      "Allow Roundtable to use your Harness desktop account as the DeepSeek default? Other sources stay available. Sign in inside Harness."))) return;
    try {
      const primary=agentCatalog.find(a=>a.key===key);
      await apiJson("/api/settings",{method:"POST",body:JSON.stringify({deepseek_backend:"desktop",deepseek_revision:primary.connection_id||""})});
      const fresh=await apiJson("/api/agents");
      agentCatalog=fresh.agents;
      const active=agentCatalog.find(a=>a.key===key);
      group=active?.sources?.find(g=>!g.source) || {...active,source:"",revision:""};
      if (!group.running) ui.toast(meetingText("请打开 Harness 并完成登录。","Open Harness and sign in."),"info");
    } catch(e){ui.toast(window.RT_T?.(e.message)||e.message,"error");return;}
  }
  const f=familyChoices(group)[+btn.dataset.index];
  if (!f) return;
  const current=models()[key];
  const lv=f.levels.length ? (f.levels.find(l=>previous.source===group.source && current===f.base+(f.sep||"-")+l)
      || f.default || f.levels[0]) : "";
  const next=lv ? f.base+(f.sep||"-")+lv : f.base;
  const checked=new Set(selected()), lead=$("#lead").value;
  rememberSource(key,group,next);
  await loadAgents({agents:agentCatalog,workspace:WS});
  document.querySelectorAll("#targets input[type=checkbox]").forEach(cb=>{
    cb.checked=!cb.disabled && checked.has(cb.value) && !agents.find(a=>a.key===cb.value)?.stale;
  });
  syncLead();
  if (selected().includes(lead)) $("#lead").value=lead;
  const seat=agents.find(a=>a.key===key);
  const pop=document.querySelector(`.popover[data-k="${key}"]`);
  if (pop && f.levels.length) showModelPop(pop);
  else document.querySelector(`.ag-model[data-k="${key}"]`)?.focus();
  if (seat?.text_only && previous.source!==seat.source) {
    ui.toast(meetingText("已切换到 ","Switched to ")+seat.groupName+meetingText("。发送时会带上相关对话历史，仅支持文字。",". Sends relevant history. Text only."),"info");
  }
}
function showModelPop(p){
  p.hidden=false;
  p.style.removeProperty("transform");
  if (!p.querySelector(".source-list")) return;
  const rect=p.getBoundingClientRect();
  const shift=Math.max(8-rect.left,Math.min(0,innerWidth-rect.right-8));
  const down=Math.max(0,8-rect.top);
  p.style.transform=`translate(${shift}px, ${down}px)`;
  const list=p.querySelector(".source-list"),active=list.querySelector('[aria-pressed="true"]');
  if(active) list.scrollTop=Math.max(0,active.offsetTop-list.clientHeight/2);
}

async function loadAgents(data){
  const r = data || await (await api("/api/agents")).json();
  agentCatalog=r.agents;
  const recalled=windowPicker.modelSources;
  agents = agentCatalog.map(a=>activeAgent(a,recalled[a.key])); WS = r.workspace || WS;
  const changedSeats=agents.filter(a=>a.stale).map(a=>a.short||a.label);
  if (changedSeats.length) ui.toast(changedSeats.join(", ")+meetingText(" 的模型来源已变化，请重新选择并勾选。"," model sources changed. Select the model and seat again."),"info");
  $("#ws").textContent = (WS.split(/[\\/]/).filter(Boolean).pop() || WS);
  $("#wsBtn").title = "工作区：" + WS + "（点击查看文件）";
  agents.forEach(a => { colors[a.key] = a.color; labels[a.key] = a.label; if (a.short) SHORT[a.key] = a.short; });
  // 可用 = 找得到命令 + 对应桌面应用在后台开着；不满足就整行变灰，打开应用后几秒内自动恢复
  agents.forEach(a => { a.ok = a.available && a.running && !a.needs_consent; a.why = a.needs_consent ?
      meetingText("选择官方模型以授权桌面登录，或选择其他来源。","Select an official model to allow desktop sign-in, or choose another source.") :
      !a.available ? a.note : a.running_note; });
  // 四家统一的规则：
  //   找不到程序 / 桌面应用没开 → 灰色（参会条不能勾），不提示登录（登录状态等打开后再看）
  //   开着但登录失效 → 红点 +“需要登录”+【登录】按钮，并弹一次提示
  //   开着且登录正常 → 彩色
  // 右上角状态条只列检测到装了的；没装的不占位置（在 设置 → 账号与安装 里安装，或按“接入新 AI”加插件）
  const shown = agents.filter(a => a.available || a.sources?.some(g=>g.available));
  $("#pills").innerHTML = shown.length ? shown.map(a => {
    const bad = a.ok && a.auth && a.auth.bad;
    const title = bad ? a.auth.msg : a.label + "：" + (a.ok ? (a.path || a.note || "可用") : a.why);
    const waiting = loginWaiting.has(a.key), busy = loginRuns.has(a.key);
    const btn = bad ? `<button type="button" class="login-btn" data-k="${esc(a.key)}" ${waiting ? 'data-confirm="1"' : ""} title="${waiting ? "在应用里登录好后点这里 / Click after signing in" : "在浏览器里登录；可以随时再点一次重来 / Sign in in your browser; click again to retry"}">${waiting ? "我已登录" : busy ? "重新登录" : "登录"}</button>` : "";
    return `<span class="pill ${a.ok ? "" : "off"} ${bad ? "need-login" : ""}" title="${esc(title)}"><span class="dot" style="background:${bad ? "var(--danger)" : a.ok ? a.color : '#bbb'}"></span><span class="nm">${esc(SHORT[a.key] || a.label)}</span>${bad ? '<span class="nl">需要登录</span>' : ""}${btn}</span>`;
  }).join("") : `<button type="button" class="pill off no-agent" id="noAgentPill" title="去 设置 → 账号与安装 安装，或在“接入新 AI”里加一个">未检测到可用的 AI · 去设置</button>`;
  // 刚发现某家登录失效：弹一次提示（恢复后再失效会再提示）
  agents.forEach(a => {
    if (!a.ok) return;   // 没开：先不管登录，打开后再提示
    const bad = !!(a.auth && a.auth.bad);
    if (bad && !authWarned.has(a.key)) { authWarned.add(a.key); ui.toast(`${SHORT[a.key] || a.label} 登录已失效，点右上角的「登录」重新登录。`, "error", 12000); }
    if (!bad) { authWarned.delete(a.key); loginWaiting.delete(a.key); }
  });
  const saved = windowPicker.models;
  // 参会条和右上角一样：没装的不显示（装了但应用没开的照旧灰着，开了自动恢复）
  $("#targets").innerHTML = shown.map(a => {
    const cur = [saved[a.key], a.default_model].find(m => a.models.includes(m)) || a.models[0] || "";
    const dis = a.ok ? "" : "disabled";
    let pick;
    const familyModels = (a.families || []).flatMap(f => f.levels.length
      ? f.levels.map(l => f.base + (f.sep || "-") + l) : [f.base]);
    if (familyModels.length && familyModels.every(m => a.models.includes(m))) {
      const aliases = a.models.filter(m => !familyModels.includes(m));
      a.families = a.families.concat(aliases.map(base => ({base, label:base, levels:[]})));
      // 模型 + 推理等级两个下拉框，组合成 “模型-等级”
      const fam = a.families.find(f => cur === f.base || f.levels.some(l => cur === f.base + (f.sep || "-") + l)) || a.families[0];
      const lv = cur.slice(fam.base.length + 1);
      pick = `<select class="fam" data-k="${a.key}" ${dis}>${a.families.map(f => `<option value="${esc(f.base)}" ${f === fam ? "selected" : ""}>${esc(f.label)}</option>`).join("")}</select>
        <select class="lvl" data-k="${a.key}" ${dis}>${levelOpts(fam, lv)}</select>`;
    } else {
      pick = `<select class="model" data-k="${a.key}" ${dis}>${a.models.map(m => `<option ${m === cur ? "selected" : ""}>${esc(m)}</option>`).join("")}</select>`;
    }
    return `<span class="agent agent-chip ${a.ok ? "" : "off"}" data-k="${a.key}" title="${esc(a.ok ? a.note : a.why)}">
      <label class="ag-check"><input type="checkbox" value="${esc(a.key)}" ${a.ok ? (a.text_only || a.stale || (a.source && a.source!=="native") ? "" : "checked") : "disabled"}><span class="dot" style="background:${a.ok ? a.color : "#bbb"}"></span>${esc(SHORT[a.key] || a.label)}</label>
      <button type="button" class="ag-model" data-no-i18n data-k="${a.key}"></button>
      <span class="alert-dot" data-k="${a.key}"></span>
      <div class="popover" data-k="${a.key}" hidden>
        <h4>${esc(a.label)}</h4>
        ${a.project_name ? `<div class="pop-row"><span>项目 / Project</span> <span data-no-i18n>${esc(a.project_name)}</span></div>` : ""}
        ${sourceMenu(a,cur)}
        <div class="pop-row ${a.sources?'group-effort':''}">${pick}</div>
        ${providerSpec[a.key==="antigravity"?"gemini":a.key] ? `<button type="button" data-no-i18n class="manage-sources" data-k="${esc(a.key)}">＋ ${meetingText("管理模型来源","Manage model sources")}</button>` : ""}
        <div class="pop-row"><label class="mini">角色<select class="role" data-k="${esc(a.key)}" ${dis}>${roleOptions(roles[a.key])}</select></label></div>
        <span class="hint sess" data-k="${a.key}">${a.ok ? "" : esc(a.why)}</span>
        <span class="meter" data-k="${a.key}"></span>
      </div></span>`;
  }).join("");
  $("#targets").onchange = e => {  // 用属性而不是 addEventListener：重新加载时不会叠加多个监听
    const c = e.target.classList;
    if (c.contains("fam")) {
      const a = agents.find(x => x.key === e.target.dataset.k), f = a.families.find(x => x.base === e.target.value);
      const lvSel = document.querySelector(`select.lvl[data-k="${a.key}"]`);
      lvSel.innerHTML = levelOpts(f, lvSel.value);
    }
    if (c.contains("model") || c.contains("fam") || c.contains("lvl")) {
      const key=e.target.dataset.k;
      windowPicker.models[key]=models()[key];
      persistPicker([key]);
      loadSessions();
    } else {
      const seat=agents.find(a=>a.key===e.target.value);
      if (e.target.checked && seat?.stale) {
        // Explicitly checking the currently shown fallback acknowledges the changed source.
        rememberSource(seat.key,{source:seat.source,revision:seat.connection_id},models()[seat.key]);
        seat.stale=false;
      }
      syncLead();
    }
    chipLabels();
  };
  syncLead(); loadSessions(); chipLabels();
}
// 参会条上每家显示“模型 · 强度”
function chipLabels(){
  agents.forEach(a => {
    const btn = document.querySelector(`.ag-model[data-k="${a.key}"]`);
    if (!btn) return;
    const fam = document.querySelector(`select.fam[data-k="${a.key}"]`), lvl = document.querySelector(`select.lvl[data-k="${a.key}"]`);
    const one = document.querySelector(`select.model[data-k="${a.key}"]`);
    let text = "", effort = "";
    if (fam) {
      const f = (a.families || []).find(x => x.base === fam.value);
      text = (f && f.short) || (fam.selectedOptions[0]?.textContent || fam.value).replace(/^更多：/, "").replace(/（.*?）/g, "");
      const lv = lvl?.value;
      if (lv) effort = window.RT_T?.(LV[lv] || lv) ?? lv;
    } else if (one) text = one.value || "—";
    // 模型名以这家的名字开头时省掉重复的部分（Gemini 的“Gemini 4 Neon”显示成“4 Neon”），参会条放得下一行
    const name = SHORT[a.key] || a.label || "";
    if (name && text.toLowerCase().startsWith(name.toLowerCase() + " ") && text.length > name.length + 1)
      text = text.slice(name.length + 1);
    // 放不下时只把模型名缩成省略号，强度和 ▾ 始终看得见
    const badge=(a.source && a.source!=="native") || (a.groupName && a.connection==="provider") ? `<span data-no-i18n class="source-badge">${esc(a.groupName)}</span>` : "";
    btn.innerHTML = `${badge}<span class="m" data-no-i18n>${esc(text || "—")}</span><span class="e">${effort ? " · " + esc(effort) : ""} ▾</span>`;
    const caption = [a.groupName || a.label, text || "—", effort].filter(Boolean).join(" · ");
    btn.title = caption + meetingText("（点击选模型、看会话和用量）", " (Choose a model or view sessions and usage)");
  });
}
// ---------- 各家应用是否开着：定时和切回窗口时重新检查，变了就原地更新（不用刷新页面）----------
const agentSig = list => list.map(a => [a.key, a.available, a.running, a.backend, a.connection, a.connection_id, a.default_model, JSON.stringify(a.sources), a.available ? a.running_note : a.note, !!(a.auth && a.auth.bad)].join(":")).join("|");
// ---------- 登录：右上角“需要登录”→【登录】按钮 ----------
const authWarned = new Set(), loginWaiting = new Set();
const sleep = ms => new Promise(r => setTimeout(r, ms));
// 登录：后台打开浏览器登录页，然后每 3 秒查一次。随时可以再点一次重新来（上一次的等待会被换掉），
// 登录进程结束了还没登上就马上告诉你，不会一直卡在“登录中”；查不了状态的那家可以点“我已登录”。
$("#pills").addEventListener("click", e => {
  if (e.target.closest("#noAgentPill")) return $("#settingsBtn").click();
  const btn = e.target.closest(".login-btn");
  if (btn) runLogin(btn.dataset.k, btn, btn.dataset.confirm === "1");
});
async function runLogin(k, btn, confirm){
  const name = SHORT[k] || labels[k] || k;
  if (confirm) {
    try {
      await apiJson("/api/auth/check", {method: "POST", body: JSON.stringify({agent: k, confirm: true})});
      ui.toast(`${name} 的登录提示已清除 / Login notice cleared`, "ok");
      loginWaiting.delete(k);
    } catch (err) { ui.alert(err.message); }
    return refreshAgentStatus(true);
  }
  const run = (loginRuns.get(k) || 0) + 1;
  loginRuns.set(k, run);
  if (btn) btn.textContent = "登录中… / Signing in…";
  try {
    const r = await apiJson("/api/login", {method: "POST", body: JSON.stringify({agent: k})});
    ui.toast(r.note || "已在浏览器里打开登录页", "info", 8000);
    if (!r.checkable) { loginWaiting.add(k); return; }
    const until = Date.now() + 5 * 60 * 1000;
    while (Date.now() < until && loginRuns.get(k) === run) {
      await sleep(3000);
      if (loginRuns.get(k) !== run) return;           // 用户又点了一次：交给新的那次
      const c = await apiJson("/api/auth/check", {method: "POST", body: JSON.stringify({agent: k})}).catch(() => ({}));
      if (c.ok === true) { ui.toast(`${name} 已登录 / Signed in`, "ok", 5000); return; }
      if (c.login && !c.login.running) {
        // 登录进程结束了但还没登上（取消了、浏览器里没完成、出错）
        ui.toast(`${name} 没有登录成功，可以再点一次「登录」重试 / Sign-in did not complete — click Sign in to retry`, "error", 10000);
        return;
      }
    }
    if (loginRuns.get(k) === run)
      ui.toast(`还没检测到 ${name} 登录成功；可以再点一次「登录」重试 / Not signed in yet — click Sign in to retry`, "info", 9000);
  } catch (err) {
    ui.alert("打不开登录：" + err.message);
  } finally {
    if (loginRuns.get(k) === run) { loginRuns.delete(k); await refreshAgentStatus(true); if ($("#settings").open) loadAccounts(); }
  }
}

// ---------- 设置 → 账号与安装 ----------
const LOGOUT_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><path d="M16 17l5-5-5-5"/><path d="M21 12H9"/></svg>';
let acctTimer = null, acctSeq = 0;
async function loadAccounts(){
  const seq = ++acctSeq;
  let r;
  try { r = await apiJson("/api/accounts"); } catch (e) { $("#acctList").innerHTML = `<div class="hint">检查失败：${esc(e.message)}</div>`; return; }
  if (seq !== acctSeq) return;
  const rows = r.accounts.map(a => {
    const name = esc(a.short || a.label);
    let state, cls, btns = [], note = "";
    if (a.installing) { state = "正在安装…"; cls = "busy"; note = "安装窗口里能看到进度 / see the installer window"; }
    else if (!a.installed) {
      state = "未安装"; cls = "missing"; note = a.note || "";
      // 插件接入的没法一键安装：照 note 里的说明自己装，装好后点“重新检查”
      if (a.can_install !== false)
        btns.push(`<button type="button" class="btn" data-act="install" data-k="${esc(a.key)}" title="Install">安装</button>`);
    } else {
      const busy = loginRuns.has(a.key);
      if (busy) { state = "登录中…"; cls = "busy"; }
      else if (a.logged_in === true) { state = "已登录"; cls = "ok"; }
      else if (a.logged_in === false) { state = "未登录"; cls = "bad"; }
      else { state = "已安装"; cls = "unknown"; note = "登录状态请在它的应用里查看"; }
      if (a.can_login && a.logged_in !== true)
        btns.push(`<button type="button" class="btn" data-act="login" data-k="${esc(a.key)}" title="Sign in">${busy ? "重新登录" : "登录"}</button>`);
      if (a.logout && a.logged_in !== false)
        btns.push(`<button type="button" class="btn ghost" data-act="logout" data-k="${esc(a.key)}" title="${a.logout === "app" ? "打开应用，在它的设置里退出 / Sign out in the app" : "Sign out"}">${LOGOUT_SVG}退出登录</button>`);
      if (!a.logout && a.logged_in === true)
        note = "这家没有退出登录的命令，换账号请在它自己的界面里操作";
    }
    if (a.installed && ["direct","keyless","provider","api_key"].includes(a.connection)) {
      const t=meetingText, direct=a.connection==="direct" || a.connection==="keyless";
      const saved=direct ? a.logged_in : a.connection==="api_key";
      state=a.connection==="keyless" ? t("本机免密","Local, no key") :
        saved ? t("已配置密钥","Key configured") : direct ? t("待设置","Setup needed") : t("本机服务商","Local provider");
      note=direct ? t("仅文本。可在模型与权限中测试连接。","Text only. Test under Models & permissions.") :
        t("沿用本机配置，实际请求时验证。","Uses local settings. The provider verifies requests.");
      cls="unknown";
      btns=[];
    }
    const provider=a.key==="antigravity" ? "gemini" : a.key;
    if (providers.includes(provider) && (!a.installed || !btns.length)) {
      btns.push(`<button type="button" class="btn ghost" data-act="configure" data-k="${esc(provider)}">${meetingText("接入设置","Connection")}</button>`);
    }
    return `<div class="acct-row" data-k="${esc(a.key)}"><span class="acct-icon" style="background:${esc(a.color)}"></span>
      <span class="acct-name">${name} 账号${a.plugin ? ` <span class="tag" title="来自插件 ${esc(a.plugin)}">插件</span>` : ""}</span><span class="acct-state ${cls}">${esc(state)}</span>
      <span class="acct-note" title="${esc(note)}">${esc(note)}</span><span class="acct-btns">${btns.join("")}</span></div>`;
  });
  $("#acctList").innerHTML = rows.join("") || '<div class="hint">没有编程智能体</div>';
  // 正在安装 / 登录时，过几秒自己再查一次
  clearTimeout(acctTimer);
  if ($("#settings").open && r.accounts.some(a => a.installing || loginRuns.has(a.key)))
    acctTimer = setTimeout(loadAccounts, 4000);
}
$("#acctRefresh").onclick = () => { $("#acctList").innerHTML = '<div class="hint">正在检查… / Checking…</div>'; loadAccounts(); };
$("#acctList").addEventListener("click", async e => {
  const b = e.target.closest("button[data-act]");
  if (!b) return;
  const k = b.dataset.k, act = b.dataset.act, name = SHORT[k] || labels[k] || k;
  if (act==="configure") {
    $('.set-nav [data-page="models"]').click();
    $(modeId(k)).focus();
    $(modeId(k)).scrollIntoView({block:"center"});
    return;
  }
  if (act === "login") {
    runLogin(k, b, false);
    setTimeout(loadAccounts, 500);
    return;
  }
  b.disabled = true;
  try {
    if (act === "logout") {
      if (!await ui.confirm(`退出 ${name} 的登录？之后要用它需要重新登录。`, {title: "退出登录 / Sign out", ok: "退出登录"})) return;
      const r = await apiJson("/api/logout", {method: "POST", body: JSON.stringify({agent: k})});
      ui.toast(r.note || "已退出登录", "ok", 6000);
      await refreshAgentStatus(true);
    } else if (act === "install") {
      const r = await apiJson("/api/agent/install", {method: "POST", body: JSON.stringify({agent: k})});
      ui.toast(r.note || "已打开安装窗口", "info", 8000);
    }
  } catch (err) { ui.alert(err.message); }
  finally { b.disabled = false; loadAccounts(); }
});
let statusBusy = false;
async function refreshAgentStatus(force){
  if (statusBusy || !agents.length) return;
  statusBusy = true;
  try {
    const r = await apiJson("/api/agents");
    if (force || agentSig(r.agents) !== agentSig(agentCatalog)) await rebuildAgents(r);
  } catch (e) {
    // 服务暂时连不上：下次再试
  } finally { statusBusy = false; }
}
// 重新生成参会条，保留勾选和主持人：原来就可用的保持原样；刚变可用的默认勾上；变不可用的灰掉、取消勾选
async function rebuildAgents(data){
  const checked = new Set(selected()), had = new Set(agents.filter(a => a.ok).map(a => a.key));
  const previous=new Map(agents.map(a=>[a.key,a]));
  const lead = $("#lead").value;
  await loadAgents(data);
  document.querySelectorAll("#targets input[type=checkbox]").forEach(cb => {
    if (cb.disabled) return;
    const seat=agents.find(a=>a.key===cb.value);
    const old=previous.get(cb.value);
    if (seat?.stale || (old && ((old.source||"")!==(seat.source||"") || !!old.text_only!==!!seat.text_only))) {
      cb.checked=false;
      return;
    }
    cb.checked = seat?.text_only || seat?.source
      ? had.has(cb.value) && checked.has(cb.value) && old?.connection_id===seat.connection_id
      : had.has(cb.value) ? checked.has(cb.value) : true;
  });
  syncLead();
  if (selected().includes(lead)) $("#lead").value = lead;
}
setInterval(refreshAgentStatus, 8000);
addEventListener("focus", refreshAgentStatus);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refreshAgentStatus(); });

const LV = {off: "关", low: "低", medium: "中", high: "高", xhigh: "超高", max: "最高", ultra: "极限"};
function levelOpts(fam, cur){
  if (!fam.levels.length) return `<option value="">—</option>`;
  const pick = fam.levels.includes(cur) ? cur : fam.levels.includes(fam.default) ? fam.default
             : (fam.levels.includes("medium") ? "medium" : fam.levels[0]);
  const word = fam.word || "推理";
  return fam.levels.map(l => `<option value="${esc(l)}" ${l === pick ? "selected" : ""}>${esc(word)} ${esc(LV[l] || l)}</option>`).join("");
}
function models(){
  const o = {};
  document.querySelectorAll("select.model").forEach(s => o[s.dataset.k] = s.value);
  document.querySelectorAll("select.fam").forEach(s => {
    const lv = document.querySelector(`select.lvl[data-k="${s.dataset.k}"]`).value;
    const a = agents.find(x => x.key === s.dataset.k), sep = a.families.find(f => f.base === s.value).sep || "-";
    o[s.dataset.k] = lv ? `${s.value}${sep}${lv}` : s.value;
  });
  return o;
}
function loadSessions(){
  // 显示当前对话里，各智能体对应的会话；每个对话有自己的一套
  const m = models(), sess = (cur && (window._jobs || {})[cur] || {}).sessions || {};
  document.querySelectorAll(".sess").forEach(el => {
    const ag = agents.find(x => x.key === el.dataset.k);
    if (ag && !ag.ok) return;  // 灰掉的智能体保留“没打开”的提示
    // Claude/Codex 的会话只按模型区分（“模型@强度”里 @ 后面不算）
    if (ag?.text_only) {
      el.textContent=meetingText("仅文字，发送时会包含相关对话历史。","Text only. Relevant conversation history is included.");
      return;
    }
    const scope=/^(dsh|codex)-/.test(ag?.source)?"|"+ag.connection_id:"";
    const name = sess[`${el.dataset.k}|${(m[el.dataset.k] || "").split("@")[0]}${scope}`];
    el.textContent = name ? `会话：${name}` : (cur ? "这个对话里还没用过这个模型，发送时新建会话" : "新对话，发送时新建会话");
    if (ag && ag.pending_projects) {
      el.append(`。有 ${ag.pending_projects} 个新对话已登记，DeepSeek Harness 下次重启后会出现在它的“`);
      const project = document.createElement("span");
      project.dataset.noI18n = "";
      project.textContent = ag.project_name;
      el.append(project, "”项目里");
    }
  });
  $("#prompt").placeholder = window._jobs?.[cur]?.state === "needs_input" ? "在这里回复你的决定，继续这场对话…" :
    cur ? "在这个对话里接着问…（Enter 发送，Shift+Enter 换行）" : "新对话：输入指令…（Enter 发送，Shift+Enter 换行）";
  renderMeters();
}
// ---------- 额度 / 上下文 / 缓存 ----------
let usage = {};
function fmtReset(ts){
  if (!ts) return "";
  const d = new Date(ts * 1000), now = new Date();
  const hm = d.toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"});
  return d.toDateString() === now.toDateString() ? hm : `${d.getMonth() + 1}/${d.getDate()} ${hm}`;
}
function pctCls(left){ return left == null ? "" : left <= 10 ? "bad" : left <= 30 ? "warn" : ""; }
const bar = (pct, cls) => `<div class="bar"><i class="${cls || ""}" style="width:${Math.max(0, Math.min(100, pct))}%"></i></div>`;
function meterHtml(k){
  const picked=agents.find(a=>a.key===k);
  if (picked?.text_only || /^(dsh|codex)-/.test(picked?.source))
    return '<span data-no-i18n>'+esc(meetingText("请在所选服务商查看用量和费用。","View usage and billing with the selected provider."))+'</span>';
  const stats = (cur && (window._jobs || {})[cur] || {}).stats || {};
  const u = usage[k] || {}, s = stats[k] || {};
  const quota = u.ok
    ? u.windows.map(w => w.left != null
        ? `<div>${esc(w.name)} 剩 <b class="${pctCls(w.left)}">${w.left}%</b>${w.resets ? `（${fmtReset(w.resets)} 刷新）` : ""}</div>${bar(w.left, pctCls(w.left))}`
        : `<div>${esc(w.name)} <b class="${w.low ? "warn" : ""}">${esc(String(w.value))}</b>${w.low ? "（快用完了）" : ""}</div>`).join("")
    : `<div>${esc(u.note || "额度：查询中…")}</div>`;
  const refresh = k === "claude" && !agents.some(a=>a.key===k && (a.text_only || a.connection==="api_key")) ? ` <a href="#" class="probe" title="用一次很小的 Haiku 调用读取最新额度">查询额度</a>`
    : (k === "deepseek" && u.top_up && /^https:\/\/platform\.deepseek\.com\//.test(u.top_up)) ? ` <a href="${esc(u.top_up)}" target="_blank" rel="noopener" title="打开 DeepSeek 开放平台充值">充值</a>` : "";
  const title = k === "deepseek" ? "账户余额（按量付费）" : "账号额度";
  const ctx = s.context_pct != null ? `上下文 ${s.context_pct}%${bar(s.context_pct, s.context_pct >= 90 ? "bad" : s.context_pct >= 70 ? "warn" : "")}`
    : `<div>上下文 ${s.context_tokens ? Math.round(s.context_tokens / 1000) + "k（窗口大小未知）" : "—"}</div>`;
  const cache = s.cache_pct != null ? `缓存命中 ${s.cache_pct}%` : "缓存命中 —";
  return `<div><b>${title}</b>${refresh}</div>${quota}<div style="margin-top:4px"><b>本对话</b></div><div>${ctx}</div><div>${cache}</div>`;
}
function renderMeters(){
  document.querySelectorAll(".meter").forEach(el => { el.innerHTML = meterHtml(el.dataset.k); });
  // 额度 ≤30% / ≤10% 时，在参会条上直接亮黄 / 红点
  document.querySelectorAll(".alert-dot").forEach(el => {
    const seat=agents.find(a=>a.key===el.dataset.k);
    const u = (seat?.text_only || /^(dsh|codex)-/.test(seat?.source)) ? {} : usage[el.dataset.k] || {};
    const left = u.ok ? Math.min(...u.windows.map(w => w.left == null ? 100 : w.left)) : null;
    const low = u.ok && u.windows.some(w => w.low);
    el.className = "alert-dot " + (low && pctCls(left) !== "bad" ? "warn" : pctCls(left));
    el.title = left != null && left <= 30 ? `额度只剩 ${left}%` : low ? "余额快用完了" : "";
  });
  if (!$("#usagePop").hidden) renderUsagePop();
}
function renderUsagePop(){
  $("#usagePop").innerHTML = agents.map(a => `<h4><span class="dot" style="background:${a.color}"></span> ${esc(a.label)}</h4><div class="meter">${meterHtml(a.key)}</div>`)
    .join('<hr style="border:0;border-top:1px solid var(--border-subtle);margin:10px 0">') || '<span class="hint">还没有数据</span>';
}
async function loadUsage(){
  try { usage = (await (await api("/api/usage")).json()).usage || {}; } catch(e){}
  renderMeters();
}
document.addEventListener("click", async e => {
  if (!e.target.classList.contains("probe")) return;
  e.preventDefault(); e.target.textContent = "查询中…";
  try {
    const r = await (await api("/api/usage/claude", {method: "POST", body: "{}"})).json();
    if (r.error) ui.alert(r.error); else usage.claude = r.usage;
  } catch (err) { ui.alert("查询额度失败：" + err.message); }
  renderMeters();
});

// ---------- 对话（新建 / 切换模式 / 草稿） ----------
function newConversation(){
  // 已经在新对话里再点“＋ 新对话”：只回到输入框，不清掉已经写的文字、附件和路径
  if (cur === null && pollVersion) { closeDrawer(); $("#prompt").focus(); return; }
  clearFileView();
  showDraft(null);
  pollVersion++; cur = null; since = 0; clearInterval(timer);
  $("#pollStatus").textContent = "";
  $("#agentBar").hidden = true; $("#agentBar").innerHTML = "";
  $("#taskBoard").hidden = true; $("#taskBoard").innerHTML = "";
  try { localStorage.removeItem("cur"); } catch(e){}
  resetFeed('<p class="hint">新对话：发送后各家智能体都会在各自项目里开新会话。之后在这里接着问，会续接同一组会话。</p>');
  $("#stop").disabled = true;
  document.querySelectorAll(".job").forEach(j => j.classList.remove("on"));
  loadSessions(); titleBar(); closeDrawer();
}
$("#newConv").onclick = newConversation;
function selected(){ return [...document.querySelectorAll("#targets input:checked")].map(i => i.value); }
function syncLead(){
  const s = selected(), v = $("#lead").value;
  syncRecipients(s);
  $("#lead").innerHTML = s.map(k => `<option value="${esc(k)}">${esc(SHORT[k] || labels[k])}</option>`).join("");
  if (s.includes(v)) $("#lead").value = v;
}
const meetingText = (zh, en) => window.ROUNDTABLE_LANG === "en" ? en : zh;
function syncRecipients(targets){
  const box=$("#apiRecipients");
  const direct=agents.filter(a=>a.text_only && targets.includes(a.key));
  const label=box.querySelector("strong"), summary=box.querySelector("span"), list=box.querySelector("ul");
  box.hidden=!direct.length;
  if (box.hidden) {
    box.open=false;
    label.textContent=summary.textContent="";
    list.replaceChildren();
    return;
  }
  const names=direct.map(a=>{
    const key=a.key==="antigravity"?"gemini":a.key;
    const seat=providerSpec[key]?.name || a.label;
    return a.name ? seat+" / "+a.name : seat;
  });
  label.textContent=meetingText("API 直连 · 仅文字","Direct API · Text only");
  summary.textContent=meetingText("本轮文字和相关历史将发往 ","Text and relevant history will go to ")+names.join(meetingText("、",", "));
  const current=models();
  list.replaceChildren(...direct.map((a,i)=>{
    const li=document.createElement("li");
    li.textContent=names[i]+" · "+(current[a.key]||a.default_model||"—");
    return li;
  }));
}
function meetingOptions(){
  const policy = ["workflow", "debate"].includes(mode);
  const strategy = policy ? $("#strategy").value : "balanced";
  const budget = $("#budget").valueAsNumber;
  if (!Number.isInteger(budget) || budget < 0 || budget > 1440)
    throw new Error(meetingText("时间预算须为 0 到 1440 的整数","Set a time budget between 0 and 1440 minutes."));
  return {strategy, budget_minutes:budget, blind:policy && $("#blind").checked,
          verify:mode === "workflow" || strategy === "rigorous" || $("#verify").checked,
          approve_plan: mode === "workflow" && $("#approvePlan").checked};
}
function renderMeetingOptions(){
  const policy = mode === "debate" || mode === "workflow", flow = mode === "workflow";
  $("#strategyBox").hidden = $("#blindBox").hidden = !policy;
  $("#approveBox").hidden = !flow;
  const choice = policy ? $("#strategy").value : "balanced";
  const required = flow || choice === "rigorous";
  if (required && !$("#verify").disabled) $("#verify").dataset.previous = $("#verify").checked ? "1" : "0";
  if (required) $("#verify").checked = true;
  else if ($("#verify").disabled) $("#verify").checked = $("#verify").dataset.previous === "1";
  $("#verify").disabled = required;
  const rules = {
    quick:meetingText("两席先评，有分歧再扩大范围。","Two seats start. More join on disagreement."),
    balanced:meetingText("所有所选成员参加。","All selected seats participate."),
    rigorous:meetingText("全员参与，并追加独立核验。","All seats participate with a separate verification pass.")
  };
  const hints = [];
  if (policy) hints.push(rules[choice]);
  if (flow) hints.push(meetingText("分工使用共享工作区，核验未通过时按上限返工。",
                                   "Tasks share a workspace. Revisions stop at the selected limit."));
  if (policy && $("#blind").checked) hints.push(meetingText("评审时隐藏署名，正文可能透露身份。",
                                         "Attribution is hidden from voters. Authors may identify themselves in the text."));
  if ($("#verify").checked) hints.push(meetingText("核验会额外调用模型。","Verification uses additional model calls."));
  hints.push(meetingText("时间预算按每次运行计，0 为不限时。","Time budget applies per run. Use 0 for no limit."));
  $("#strategyNote").textContent = hints.join(" ");
  const active = flow || $("#verify").checked || (policy && ($("#blind").checked || choice !== "balanced")) || +$("#budget").value;
  $("#meetingOptions").classList.toggle("active", !!active);
}
$("#meetingOptions").onclick = () => {
  const panel = $("#meetingPanel");
  panel.hidden = !panel.hidden;
  $("#meetingOptions").setAttribute("aria-expanded", String(!panel.hidden));
  renderMeetingOptions();
};
$("#meetingPanel").addEventListener("change", renderMeetingOptions);
function setMode(m){
  mode = m;
  const btn = m === "pipeline" ? "review" : m;   // 接力在“互审”按钮下面
  document.querySelectorAll(".modes button").forEach(b => b.classList.toggle("on", b.dataset.m === btn));
  $("#styleBox").hidden = btn !== "review";
  $("#reviewStyle").value = m === "pipeline" ? "relay" : "review";
  $("#modeHint").textContent = HINTS[m];
  $("#leadBox").style.display = m === "direct" ? "none" : "";
  $("#leadBox").firstChild.textContent = m === "review" || m === "pipeline" ? "作者" : m === "debate" ? "主席" : "主持";
  const usesRounds = m === "review" || m === "debate" || m === "workflow";
  $("#roundsBox").style.display = usesRounds ? "" : "none";
  $("#rounds").disabled = !usesRounds;
  if (typeof syncPerm === "function") syncPerm();   // 辩论锁成只读；独立 worktree 只在“分工 + 允许改文件”时出现
  $("#roundsBox").firstChild.textContent = m === "workflow" ? "返工上限" : m === "debate" ? "反驳轮数" : "审查轮数";
  $("#roundsBox").title = m === "debate" ? "各自独立回答后，最多反驳几轮" : "初稿完成后，最多审查几轮";
  if (m === "workflow") $("#roundsBox").title = meetingText("首次验收后最多允许修订几次","Maximum revisions after the first audit");
  renderMeetingOptions();
}
function selectedRounds(){
  const input = $("#rounds"), digits = input.value.replace(/^0+/, "");
  if (!/^[1-9][0-9]*$/.test(digits)) {
    if (input.disabled) return 1;
    throw new Error("轮数必须是正整数");
  }
  const value = Number(digits);
  return Number.isSafeInteger(value) ? value : digits;
}
document.querySelectorAll(".modes button").forEach(b => b.onclick = () =>
  setMode(b.dataset.m === "review" && $("#reviewStyle").value === "relay" ? "pipeline" : b.dataset.m));
$("#reviewStyle").onchange = e => setMode(e.target.value === "relay" ? "pipeline" : "review");

function emptyDraft(){ return {text:"", revision:0, files:[], paths:[]}; }
let draft = emptyDraft();
const drafts = new Map([[null, draft]]);
$("#prompt").addEventListener("input", () => {
  draft.text = $("#prompt").value;
  draft.revision++;
  autoGrow();
});
function autoGrow(){
  const p = $("#prompt");
  p.style.height = "";
  if (!p.value || !p.offsetWidth) return;   // 空的或还没排好版时用默认高度，免得量出错误的高度
  p.style.height = "auto";
  p.style.height = Math.min(220, Math.max(44, p.scrollHeight)) + "px";
}
addEventListener("resize", () => autoGrow());
function showDraft(id){
  draft.text = $("#prompt").value;
  if (!drafts.has(id)) drafts.set(id, emptyDraft());
  draft = drafts.get(id);
  $("#prompt").value = draft.text;
  renderChips(); autoGrow();
}

// ---------- 附件与路径 ----------
async function uploadFile(file){
  const data = await new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result.split(",")[1]);
    reader.onerror = reader.onabort = () => reject(new Error("读取文件失败"));
    reader.readAsDataURL(file);
  });
  const r = await apiJson("/api/upload", {method:"POST", body:JSON.stringify({name:file.name, data})});
  if (!r.path) throw new Error("服务端未返回附件路径");
  return r.path;
}
async function upload(list){
  const owner = draft;
  let previous = Promise.resolve();
  for (const file of Array.from(list)){
    const entry = trackRemoval({name:file.name, path:"", error:""});
    if (/^image\//.test(file.type) && file.size < 20 * 1024 * 1024) {
      // 待发送的图片先在本地读成 data: URL 显示缩略图（不经过服务器）
      const rd = new FileReader();
      rd.onload = () => { entry.preview = rd.result; if (owner === draft && !entry.removed) renderChips(); };
      rd.readAsDataURL(file);
    }
    owner.files.push(entry);
    entry.ready = previous.then(async () => {
      try { const path = await uploadFile(file); if (!entry.removed) entry.path = path; }
      catch (err) { if (!entry.removed) entry.error = err.message || "上传失败"; }
      if (owner === draft && !entry.removed) renderChips();
    });
    previous = entry.ready;
  }
  renderChips();
  await previous;
  loadFiles();
}
function renderChips(){
  $("#chips").innerHTML =
    draft.paths.map((p,i) => `<span title="智能体会直接读取这个位置">📁 ${esc(p.path)}${esc(p.error || (p.checking ? "（校验中）" : p.isdir ? "（文件夹）" : ""))} <a href="#" data-p="${i}" title="移除">×</a></span>`).join("") +
    draft.files.map((f,i) => {
      const label = f.path || (f.name + (f.error ? "（失败：" + f.error + "，请移除后重新选择）" : "（上传中）"));
      if (f.preview) {
        return `<span class="img-chip" title="${esc(label)}"><img src="${esc(f.preview)}" alt="" data-zoom="local" data-i="${i}">` +
          `<a href="#" data-i="${i}" title="移除">×</a></span>`;
      }
      return `<span title="已复制到共享工作区">⬆ ${esc(label)} <a href="#" data-i="${i}" title="移除">×</a></span>`;
    }).join("");
}
$("#chips").onclick = e => {
  if (e.target.dataset.zoom === "local") { const f = draft.files[+e.target.dataset.i]; if (f && f.preview) showImage(f.preview, f.name); return; }
  if (e.target.dataset.i){ e.preventDefault(); draft.files.splice(+e.target.dataset.i,1).forEach(removeEntry); renderChips(); }
  if (e.target.dataset.p){ e.preventDefault(); draft.paths.splice(+e.target.dataset.p,1).forEach(removeEntry); renderChips(); }
};
// 附件 / 路径被 × 移除后，发送不再等它的上传或校验
function trackRemoval(entry){
  entry.removedSignal = new Promise(resolve => { entry.markRemoved = resolve; });
  return entry;
}
function removeEntry(entry){
  entry.removed = true;
  entry.markRemoved?.();
}
function settled(entry){
  return entry.removed ? Promise.resolve() : Promise.race([entry.ready, entry.removedSignal]);
}
function mergeCheckedPaths(owner){
  // 同一文件可以在本次发送和下一条草稿中各保留一份。
  const sending = new Set(), next = new Set();
  owner.paths = owner.paths.filter(entry => {
    if (entry.checking || entry.error) return true;
    const seen = owner.sendingPaths?.has(entry) ? sending : next;
    if (seen.has(entry.path)) return false;
    seen.add(entry.path);
    return true;
  });
}
function addPath(p, owner = draft){
  if (owner.paths.some(entry => entry.path === p && !owner.sendingPaths?.has(entry))) return;
  const entry = trackRemoval({path:p, checking:true});
  owner.paths.push(entry);
  entry.ready = apiJson("/api/checkpath", {method:"POST", body:JSON.stringify({path:p})})
    .then(r => {
      if (entry.removed) return;   // 已被移除：晚到的结果不写回
      if (typeof r.path !== "string" || !r.path) throw new Error("服务端未返回路径");
      entry.path = r.path;
      entry.isdir = r.isdir;
    })
    .catch(err => { if (!entry.removed) entry.error = "（校验失败：" + err.message + "，请移除后重新选择）"; })
    .finally(() => {
      entry.checking = false;
      mergeCheckedPaths(owner);
      if (owner === draft) renderChips();
    });
  if (owner === draft) renderChips();
}
async function pick(kind){
  const owner = draft;
  const btn = kind === "folder" ? $("#pickDir") : $("#pickFile");
  if (btn.disabled) return;
  closeMenus();
  owner.picking = true;
  $("#pickDir").disabled = $("#pickFile").disabled = true;
  const label = btn.textContent;
  btn.textContent = "请在弹出的窗口里选择…";
  $("#attachBtn").textContent = "…";
  try {
    const r = await (await api("/api/pick", {method:"POST", body: JSON.stringify({kind})})).json();
    if (r.error) ui.alert(r.error);
    for (const p of r.paths || []) addPath(p, owner);
  } catch (err) {
    ui.alert("选择路径失败：" + err.message);
  } finally {
    owner.picking = false;
    $("#pickDir").disabled = $("#pickFile").disabled = false;
    btn.textContent = label;
    $("#attachBtn").textContent = "＋";
  }
}
$("#pickFile").onclick = () => pick("file");
$("#pickDir").onclick = () => pick("folder");
function showPathRow(){ $("#pathRow").hidden = false; $("#pathInput").focus(); closeMenus(); }
$("#pastePath").onclick = showPathRow;
$("#pathClose").onclick = () => { $("#pathRow").hidden = true; $("#prompt").focus(); };
$("#pathInput").addEventListener("keydown", e => {
  if (e.key === "Enter") { e.preventDefault(); const v = e.target.value.trim(); if (v) { addPath(v); e.target.value = ""; } }
  if (e.key === "Escape") { e.preventDefault(); $("#pathRow").hidden = true; $("#prompt").focus(); }
});
$("#file").onchange = e => { closeMenus(); upload(e.target.files); e.target.value = ""; };
// 拖进来的东西：文件照常上传；文件夹不能当文件读，改成交出它的本机路径（和“选文件夹”一样）
let dragDepth = 0;
const hasFiles = e => [...(e.dataTransfer?.types || [])].includes("Files");
document.addEventListener("dragenter", e => { if (hasFiles(e)) { dragDepth++; $("#f").classList.add("dragging"); } });
document.addEventListener("dragleave", e => { if (hasFiles(e) && --dragDepth <= 0) { dragDepth = 0; $("#f").classList.remove("dragging"); } });
document.addEventListener("dragover", e => e.preventDefault());
document.addEventListener("drop", e => {
  e.preventDefault();
  dragDepth = 0; $("#f").classList.remove("dragging");
  const dt = e.dataTransfer;
  if (!dt) return;
  const files = [], folders = [];
  const items = [...(dt.items || [])].filter(item => item.kind === "file");
  if (items.length) {
    for (const item of items) {
      const entry = item.webkitGetAsEntry ? item.webkitGetAsEntry() : null;
      const file = item.getAsFile();   // 必须在 drop 事件里同步取
      if (!file) continue;
      (entry && entry.isDirectory ? folders : files).push(file);
    }
  } else files.push(...dt.files);
  if (files.length) upload(files);
  if (folders.length) dropFolders(folders);
});
// ---------- 图片附件：缩略图和大图 ----------
const IMG_RE = /\.(png|jpe?g|gif|webp|bmp)$/i;
function splitAttachments(text){
  // 后端为上传文件和本机选择的文件分别附加 📎、📁 路径行。
  const images = [], files = [];
  const rest = String(text || "").split("\n").filter(line => {
    const m = line.match(/^(📎|📁) `([^`]+)`\s*$/);
    if (m) {
      if (IMG_RE.test(m[2])) images.push(m[2]);
      else files.push({icon:m[1],path:m[2]});
      return false;
    }
    return true;
  }).join("\n").replace(/\n{3,}$/, "\n").trimEnd();
  return {text: rest, images, files};
}
const thumbCache = new Map();
function clearFileView(){
  thumbCache.clear();
  closeFileMenu();
  $(".lightbox")?.click();
}
function imageData(path, max, conv){
  const key = JSON.stringify([conv, path, max]);
  if (!thumbCache.has(key)) {
    const query = new URLSearchParams({path, max, conv:conv || ""});
    const request = apiJson("/api/image?" + query).then(r => r.data)
      .catch(err => { if (thumbCache.get(key) === request) thumbCache.delete(key); throw err; });
    thumbCache.set(key, request);
  }
  return thumbCache.get(key);
}
function loadThumbs(root){
  const conv = cur;
  root.querySelectorAll(".att-img[data-path]:not([data-loaded])").forEach(btn => {
    btn.dataset.loaded = "1";
    imageData(btn.dataset.path, 480, conv).then(src => { if (conv === cur) btn.innerHTML = `<img src="${esc(src)}" alt="">`; })
      .catch(err => { btn.innerHTML = `<span class="att-ph" title="${esc(err.message)}">🖼 ${esc(btn.dataset.path.split(/[\\/]/).pop())}</span>`; });
  });
}
function showImage(src, title){
  const box = document.createElement("div");
  box.className = "lightbox";
  box.innerHTML = `<img src="${esc(src)}" alt=""><div class="lb-cap">${esc(title || "")}<span>点击任意处或按 Esc 关闭</span></div>`;
  const close = () => { box.remove(); document.removeEventListener("keydown", onKey, true); };
  const onKey = e => { if (e.key === "Escape") { e.stopPropagation(); close(); } };
  box.onclick = close;
  document.addEventListener("keydown", onKey, true);
  document.body.appendChild(box);
}
$("#feed").addEventListener("click", e => {
  const btn = e.target.closest(".att-img[data-path]");
  if (!btn) return;
  e.preventDefault();
  const conv = cur;
  imageData(btn.dataset.path, 2048, conv).then(src => {
    if (cur === conv && btn.isConnected) showImage(src, btn.dataset.path);
  }).catch(err => { if (cur === conv && btn.isConnected) ui.alert("打不开这张图片：" + err.message); });
});
$("#feed").addEventListener("contextmenu", e => {
  const btn = e.target.closest(".att-img[data-path]");
  if (!btn || typeof showFileMenu !== "function") return;
  e.preventDefault();
  showFileMenu(e.clientX, e.clientY, btn.dataset.path);
});

// 粘贴：剪贴板里是截图 / 图片 / 从资源管理器复制的文件时，和拖进来一样当附件（截图自动起个带时间的名字）；
// 剪贴板里有文字（比如从 Office 复制的内容同时带图片）时照常粘贴文字
document.addEventListener("paste", e => {
  const cd = e.clipboardData;
  if (!cd) return;
  const t = e.target;
  const inComposer = t && (t.id === "prompt" || (t.closest && t.closest("#f")));
  const editing = t && (t.isContentEditable || /^(INPUT|TEXTAREA)$/.test(t.tagName));
  if (editing && !inComposer) return;           // 别的输入框（改名、设置）里粘贴不管
  const text = cd.getData("text/plain");
  const items = [...(cd.items || [])].filter(item => item.kind === "file");
  if (!items.length || (text && text.trim())) return;
  e.preventDefault();
  const stamp = () => { const d = new Date(), z = n => String(n).padStart(2, "0");
    return `${d.getFullYear()}${z(d.getMonth() + 1)}${z(d.getDate())}-${z(d.getHours())}${z(d.getMinutes())}${z(d.getSeconds())}`; };
  const files = [], folders = [];
  items.forEach((item, i) => {
    const entry = item.webkitGetAsEntry ? item.webkitGetAsEntry() : null;
    let file = item.getAsFile();
    if (!file) return;
    if (entry && entry.isDirectory) { folders.push(file); return; }
    if (/^image\//.test(file.type) && (!file.name || /^image\.\w+$/i.test(file.name))) {
      const ext = (file.type.split("/")[1] || "png").replace("jpeg", "jpg").replace(/[^a-z0-9]/gi, "");
      file = new File([file], `粘贴的截图-${stamp()}${items.length > 1 ? "-" + (i + 1) : ""}.${ext}`, {type: file.type});
    }
    files.push(file);
  });
  if (files.length) { upload(files); ui.toast(`已把粘贴的 ${files.length} 个文件作为附件`, "ok", 3000); }
  if (folders.length) dropFolders(folders);
});
function dropFolders(list){
  const h = host();
  if (h && h.postMessageWithAdditionalObjects) {
    // 圆桌.exe 窗口：交给窗口程序取真实路径，它会回调 window.__roundtableAddPaths
    h.postMessageWithAdditionalObjects("roundtable-drop-folders", list);
  } else {
    ui.alert("在浏览器里拖进来的文件夹拿不到它在本机的位置：\n" + list.map(f => f.name).join("、") +
          "\n\n请改用「＋ → 选文件夹」，或者把文件夹路径粘贴进来按回车。");
  }
}
window.__roundtableAddPaths = paths => { (paths || []).forEach(p => typeof p === "string" && p && addPath(p)); };

// ---------- 输入坞：发送 / 停止 / 菜单 / 权限 ----------
// Enter 发送，Shift+Enter 换行；中文输入法选字时按的 Enter 不算
$("#prompt").addEventListener("keydown", e => {
  if (e.key !== "Enter" || e.shiftKey || e.isComposing || e.keyCode === 229) return;
  e.preventDefault(); $("#f").requestSubmit();
});
document.addEventListener("keydown", e => {
  if (e.defaultPrevented || $("dialog[open]")) return;
  if (e.ctrlKey && !e.shiftKey && !e.altKey && (e.key === "l" || e.key === "L")) { e.preventDefault(); showPathRow(); }
  if (e.key !== "Escape") return;
  if ($(".menu:not([hidden]), .popover:not([hidden])")) closeMenus();
  else if (narrow() && $("#app").classList.contains("sb-open")) closeDrawer();
  else if (matchMedia("(max-width: 1199px)").matches && !$("#inspector").hidden) closeInspector();
});
$("#f").onsubmit = async e => {
  e.preventDefault();
  const send = $("#send");
  if (send.disabled) return;
  if (draft.picking) return ui.alert("请先完成路径选择，再发送");
  // 发不出去的情况先在这里说清楚（点发送和按回车一样），不发请求、不动草稿；发送按钮的 disabled 只表示“正在提交”
  const why = sendBlocker();
  if (why) { ui.toast(why, "info", 4000); $("#prompt").focus(); return; }
  send.disabled = true;
  const owner = draft;
  try {
    const revision = owner.revision, view = pollVersion;
    const files = owner.files.slice(), paths = owner.paths.slice();
    owner.sendingPaths = new Set(paths);
    const targets = selected(), choices = models();
    const body = {mode, ...meetingOptions(), prompt: $("#prompt").value, targets, lead: $("#lead").value,
                  rounds: selectedRounds(), write: mode !== "debate" && $("#write").checked,
                  models: Object.fromEntries(targets.filter(k => choices[k]).map(k => [k, choices[k]])), conv: cur,
                  roles: Object.fromEntries(targets.filter(k => roles[k]).map(k => [k, roles[k]])),
                  isolate: mode === "collab" && $("#write").checked && $("#isolate").checked};
    body.sources=selectedSources(targets);
    body.api_revisions=Object.fromEntries(agents.filter(a=>(a.text_only || a.source) && targets.includes(a.key))
      .map(a=>[a.key,a.connection_id]));
    await Promise.all([...files, ...paths].map(settled));
    const selectedPaths = paths.filter(entry => !entry.removed && owner.paths.includes(entry));
    const invalid = selectedPaths.find(entry => entry.error);
    if (invalid) throw new Error(invalid.path + invalid.error);
    body.paths = [...new Set(selectedPaths.map(entry => entry.path))];
    const attachments = files.filter(file => !file.removed && owner.files.includes(file));
    const failed = attachments.find(file => file.error);
    if (failed) throw new Error(failed.name + " 上传失败，请移除后重新选择");
    body.files = attachments.map(file => file.path);
    let r;
    while (!r) {
      try {
        r = await apiJson("/api/run", {method:"POST", body: JSON.stringify(body)});
      } catch (err) {
        const baseline = err.isolationBaseline;
        if (!body.isolate || err.status !== 409 || !baseline) throw err;
        const changes = baseline.changes.join("\n") + (baseline.count > baseline.changes.length ? "\n…" : "");
        const message = [err.message, baseline.repo, "HEAD " + baseline.head, changes,
                         "隔离工作树只包含此提交中的内容。"].filter(Boolean).join("\n\n");
        if (!await ui.confirm(message, {title:"确认隔离分工基线", ok:"仍从此 HEAD 开始"})) return;
        if (owner !== draft || revision !== owner.revision || view !== pollVersion) return;
        body.isolation_baseline = {repo:baseline.repo, head:baseline.head};
      }
    }
    if (!r.id) throw new Error("服务端未返回对话 ID");
    if (owner === draft) owner.text = $("#prompt").value;
    if (owner.revision === revision && owner.text === body.prompt) owner.text = "";
    owner.files = owner.files.filter(file => !attachments.includes(file));
    owner.paths = owner.paths.filter(path => !paths.includes(path));
    if (owner === draft) {
      $("#prompt").value = owner.text;
      renderChips(); autoGrow();
    }
    if (view === pollVersion && owner === draft) {
      if (body.conv === null) {
        drafts.delete(null);
        drafts.set(r.id, owner);
      }
      openJob(r.id, r.turns);
    } else if (cur === r.id && activeTurns < r.turns) {
      openJob(r.id, r.turns);
    }
    await loadJobs();
  } catch (err) {
    ui.alert("发送时出错：" + err.message);
  } finally {
    owner.sendingPaths = null;
    mergeCheckedPaths(owner);
    if (owner === draft) renderChips();
    send.disabled = false;
  }
};
function sendBlocker(){
  // 当前对话在跑：以轮询拿到的状态为准（“停止”按钮能点 = 在跑）
  if (cur && !$("#stop").disabled) return "这个对话还在进行中：可以先把下一轮写好，等它结束再发送（或者先点“停止”）";
  if (!$("#prompt").value.trim())
    return draft.files.length || draft.paths.length ? "只有附件还不够：请再写一句要怎么处理它们" : "先写下要说的内容再发送";
  const n = selected().length;
  if (!n) return "至少选一个智能体";
  if (agents.some(a=>a.text_only && selected().includes(a.key))
      && (draft.files.length || draft.paths.length || ($("#write").checked && mode!=="debate")))
    return meetingText("API 直连只支持文本。请移除附件并关闭写入，或切换到本机接法。",
                       "Direct API is text only. Remove attachments and disable writing, or choose a local connection.");
  if (mode === "workflow" && n < 2) return meetingText("工作流至少需要两个成员","Select at least two seats for a workflow.");
  if (["review", "pipeline", "debate"].includes(mode) && n < 2) return "互审、接力和辩论至少要选两个智能体";
  return "";
}
$("#stop").onclick = () => cur && changeJob(cur, "stop");
function syncPerm(){
  // 辩论一律只读：锁住开关（不改它原来的勾选，切回别的模式还是原样）
  const debate = mode === "debate", on = $("#write").checked && !debate;
  $("#write").disabled = debate;
  $("#permBox").classList.toggle("on", on);
  $("#permBox").classList.toggle("locked", debate);
  $("#permText").textContent = debate ? "🔒 辩论只读" : on ? "✏️ 可改文件" : "🔒 只读";
  const box = $("#permBox");
  if (!box.dataset.tip) box.dataset.tip = box.title;
  $("#isoBox").hidden = !(mode === "collab" && on);
  const isolated = !$("#isoBox").hidden && $("#isolate").checked;
  $("#isoScope").hidden = !isolated;
  box.title = debate ? "辩论模式一律只读。要让智能体改文件，先在上面换成别的模式（直接问 / 分工 / 互审）"
    : isolated ? "本轮为每席分配单独的写入目录；共享目录供读取附件。命令和外部工具的限制见旁边说明。" : box.dataset.tip;
}
$("#write").addEventListener("change", syncPerm);
$("#isolate").addEventListener("change", syncPerm);
// 锁着的时候点它：说清楚为什么点不动、怎么解开（这把锁只跟“辩论”模式有关，和对话在不在跑无关）
$("#permBox").addEventListener("click", () => {
  if (mode === "debate") ui.toast("辩论模式一律只读。要允许改文件，请先换成直接问、分工或互审模式", "info", 4000);
});
// 菜单、弹层：点一下开，点别处或按 Esc 关
function closeMenus(except){
  $$(".menu, .popover").forEach(m => { if (m !== except && !m.contains(except)) m.hidden = true; });
}
$("#attachBtn").onclick = e => { const m = $("#attachMenu"); const open = m.hidden; closeMenus(); m.hidden = !open; e.stopPropagation(); };
$("#usageBtn").onclick = e => {
  const p = $("#usagePop"); const open = p.hidden; closeMenus();
  p.hidden = !open; if (open) { renderUsagePop(); loadUsage(); }
  e.stopPropagation();
};
$("#targets").addEventListener("click", e => {
  const source=e.target.closest(".source-choice");
  if (source) { e.stopPropagation(); chooseSource(source); return; }
  const manage=e.target.closest(".manage-sources");
  if (manage) {
    e.stopPropagation(); closeMenus();
    openSourceSettings(manage.dataset.k==="antigravity"?"gemini":manage.dataset.k);
    return;
  }
  const b = e.target.closest(".ag-model");
  if (!b) return;
  const p = document.querySelector(`.popover[data-k="${b.dataset.k}"]`);
  const open = p.hidden; closeMenus();
  if (open) showModelPop(p);
  e.stopPropagation();
});
document.addEventListener("click", e => {
  if (e.target.closest(".menu, .popover, #attachBtn, #usageBtn, .ag-model")) return;
  closeMenus();
});

// ---------- 对话流：消息卡片、过程步骤、结论徽章、并行分组、目录 ----------
let evIndex = 0;
const evText = new Map();       // 消息 ID → 原始 Markdown（复制用）
const pendingNotices = new Map();  // 席位 → 本次调用中已显示、等待与回答放在一起的提示
const STEP_PHASES = new Set(["拆分任务"]);
const VERDICT_RE = /^\s*\**结论[:：]\s*(通过|需要修改)\**\s*$/;
function phaseOf(title){ return String(title || "").split(" · ")[0].trim(); }
function verdictOf(text){
  // 和后端一致：最后一个非空行要整行是“结论：通过 / 需要修改”
  const lines = String(text || "").split("\n").map(s => s.trim()).filter(Boolean);
  const m = lines.length ? lines[lines.length - 1].match(VERDICT_RE) : null;
  return m ? m[1] : null;
}
const STANCE_RE = /^\s*\**立场[:：]\s*\**\s*(不变|改变)/;
function verdictBadge(text, phase, title){
  if (/反驳/.test(title || phase)) {
    // 辩论（标题是“第 N 轮 · 反驳与修正 · …”）：只认作者自己最后一个非空行的“立场：不变 / 改变——……”；
    // 正文里引用别人的“立场：改变”不算，末行没写就不出徽章
    const lines = String(text || "").split("\n").map(s => s.trim()).filter(Boolean);
    const m = lines.length ? lines[lines.length - 1].match(STANCE_RE) : null;
    if (!m) return "";
    return m[1] === "改变" ? '<span class="verdict fix">↻ 立场：改变</span>' : '<span class="verdict pass">＝ 立场：不变</span>';
  }
  if (!/审查/.test(phase)) return "";
  const v = verdictOf(text);
  if (v === "通过") return '<span class="verdict pass">✓ 结论：通过</span>';
  if (v === "需要修改") return '<span class="verdict fix">⚠ 结论：需要修改</span>';
  return '<span class="verdict unk">? 结论：待确认</span>';
}
function feedScroller(){ return $("#feedScroll"); }
function resetFeed(html = ""){
  $("#feed").innerHTML = html; evIndex = 0; evText.clear(); pendingNotices.clear(); scheduleToc();
  renderTieDecision({});
  renderMeetingProgress({});
}
function avatar(k){ return `<span class="avatar" style="--c:${colors[k] || "var(--system)"}">${esc((SHORT[k] || labels[k] || k || "?").slice(0, 1))}</span>`; }
function fmtSecs(s){ s = Math.max(0, Math.floor(s)); const m = Math.floor(s / 60); return String(m).padStart(2, "0") + ":" + String(s % 60).padStart(2, "0"); }
function addEvent(ev){
  const feed = $("#feed"), sc = feedScroller();
  const phase = phaseOf(ev.title);
  const start = feed.querySelector(`.ev.start[data-k="${CSS.escape(ev.agent)}"]`);
  const retryCard = Number.isInteger(ev.review_card)
    ? feed.querySelector(`.ev[data-review-card="${ev.review_card}"][data-k="${CSS.escape(ev.agent)}"]`) : null;
  // 将失败和补审交回原审查的位置。没有显式标记的旧记录只跟随该席仍在等待的同阶段 start。
  const previous = ["start", "output", "error"].includes(ev.kind)
    ? (retryCard || (ev.kind === "error" && start?.dataset.phase === phase && start.hasAttribute("data-review-card") ? start : null))
    : null;
  if (ev.kind !== "start" && start !== previous && !(ev.kind === "notice" && start?.hasAttribute("data-review-card"))) start?.remove();
  feed.querySelector(".empty-hint, :scope > p.hint")?.remove();
  const d = document.createElement("div");
  const id = "ev-" + (evIndex++);
  const isAgent = !["user", "system"].includes(ev.agent);
  d.id = id;
  d.className = `ev ${ev.kind} ${ev.agent}`;
  d.dataset.k = ev.agent;
  d.dataset.phase = phase;
  if (previous) d.dataset.reviewCard = previous.dataset.reviewCard;
  else if (ev.kind === "start" && Number.isInteger(ev.i) && /^第\s*\d+\s*轮审查$/.test(phase)) d.dataset.reviewCard = ev.i;
  d.style.setProperty("--c", colors[ev.agent] || "var(--system)");
  const time = new Date(ev.ts * 1000).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", second: "2-digit"});
  const who = esc(labels[ev.agent] || ev.agent);
  let collapsible = false;
  if (ev.kind === "start") {
    d.innerHTML = `<div class="hd"><span class="spin"></span><span class="who">${who}</span> 正在：${esc(ev.title)}… <span class="elapsed" data-ts="${ev.ts}">已用时 00:00</span></div>`;
  } else if (ev.kind === "user") {
    const {text: userText, images, files} = splitAttachments(ev.text);
    d.innerHTML = `<div class="hd"><span>${esc(ev.title || "")}</span><span class="time">${time}</span><span class="who">你</span></div>` +
      `<div class="body md-body">${md(userText)}</div>` +
      files.map(({icon,path}) => `<div><span class="file-chip" data-path="${esc(path)}" title="${esc(path)}">${icon} ${esc(path)}</span></div>`).join("") +
      (images.length ? `<div class="att-grid">${images.map(p => `<button type="button" class="att-img" data-path="${esc(p)}" title="${esc(p)}（点开看大图，右键更多操作）"><span class="att-ph">🖼</span></button>`).join("")}</div>` : "");
    evText.set(id, ev.text);
    if (images.length) loadThumbs(d);
  } else if (ev.kind === "output" && STEP_PHASES.has(phase)) {
    // 过程步骤（比如分工的 JSON）：默认折叠成一行摘要
    d.classList.add("step");
    d.innerHTML = `<details class="step-box"><summary>${avatar(ev.agent)}<span class="sum-text"><b>${who}</b> ${esc(ev.title || "")}</span><span class="time">${time}</span></summary>` +
      `<div class="step-body md-body">${md(ev.text)}</div></details>`;
    evText.set(id, ev.text);
  } else if (ev.kind === "output") {
    d.innerHTML = `<div class="hd">${avatar(ev.agent)}<span class="who">${who}</span>${ev.title ? `<span class="stage" title="${esc(ev.title)}">${esc(ev.title)}</span>` : ""}` +
      `${verdictBadge(ev.text, phase, ev.title)}<span class="time">${time}</span>` +
      `<span class="acts"><button type="button" data-a="copy" title="复制 Markdown 原文">复制</button><button type="button" data-a="fold" title="折叠 / 展开">折叠</button></span></div>` +
      `<div class="body md-body">${md(ev.text)}</div>`;
    evText.set(id, ev.text);
    collapsible = true;
  } else if (ev.agent === "system" && String(ev.text).startsWith("待你决定\n")) {
    d.innerHTML = '<div class="hd"><b>待你决定</b></div><div class="body" data-no-i18n></div>';
    const question = ev.text.slice("待你决定\n".length);
    d.querySelector(".body").textContent = window.RT_LABEL?.(question) ?? question;
  } else if (ev.agent === "system" && ev.kind !== "error" && ev.kind !== "notice" && (String(ev.text).includes("\n") || String(ev.text).length > 140)) {
    // 较长的系统说明（比如派发清单）：折叠成一行
    d.classList.add("step");
    const [first, ...rest] = String(ev.text).split("\n");
    const explanation = [window.RT_LABEL?.(first) ?? first, ...rest].join("\n");
    d.innerHTML = `<details class="step-box"><summary><span class="sum-text">${esc(first)}</span><span class="time">${time}</span></summary>` +
      `<div class="step-body">${esc(explanation)}</div></details>`;
  } else {
    d.innerHTML = (isAgent || ev.kind === "error"
        ? `<div class="hd">${isAgent ? avatar(ev.agent) : ""}<span class="who">${who}</span><span class="stage">${esc(ev.title || "")}</span><span class="time">${time}</span></div>` : "") +
      (ev.kind === "error" ? errorBody(ev.text) : `<div class="body">${esc(ev.text)}</div>`);
  }
  d.querySelectorAll(".md-body").forEach(enhance);
  const atBottom = sc.scrollHeight - sc.scrollTop - sc.clientHeight < 80;
  if (ev.kind === "user") pendingNotices.clear();
  if (isAgent) {
    const pending = pendingNotices.get(ev.agent);
    const title = ev.title || "";
    if (ev.kind === "notice") {
      if (pending && pending.title === title) pending.nodes.push(d);
      else pendingNotices.set(ev.agent, {title, nodes:[d]});
    } else if (ev.kind === "output" || ev.kind === "start" || ev.kind === "error") {
      // 末尾的耗时和阶段性超时说明由后端在回执时追加，提示本身使用原调用标题。
      const callTitle = title.replace(/(?: · 超时，已保留阶段结论)?（\d+ 秒）$/, "");
      if (ev.kind === "output" && pending && pending.title === callTitle) {
        const body = d.querySelector(":scope > .body, :scope > details");
        for (const notice of pending.nodes) {
          notice.classList.add("in-card");
          d.insertBefore(notice, body);
        }
      }
      pendingNotices.delete(ev.agent);
    }
  }
  if (previous) {
    let history = previous.querySelector(":scope > .review-history");
    if (previous.classList.contains("error")) {
      if (!history) {
        history = document.createElement("details");
        history.className = "review-history";
        history.innerHTML = "<summary>此前的审查错误</summary>";
      }
      const error = document.createElement("p");
      error.textContent = previous.querySelector(":scope > .body")?.textContent || "";
      history.append(error);
    }
    if (history) d.append(history);
    previous.replaceWith(d);
  } else if (collapsible) placeOutput(d, phase); else feed.appendChild(d);
  if (atBottom) sc.scrollTop = sc.scrollHeight;
  if (ev.kind !== "start") scheduleToc();
}
// 报错卡片：只显示给人看的那句话，原始输出（日志、JSON）折叠起来
const RAW_MARK = "\n\n【原始输出】\n";
function errorBody(text){
  text = String(text == null ? "" : text);
  let head = text, raw = "";
  if (text.includes(RAW_MARK)) [head, raw] = [text.slice(0, text.indexOf(RAW_MARK)), text.slice(text.indexOf(RAW_MARK) + RAW_MARK.length)];
  else if (text.length > 300 || text.split("\n").length > 6) {
    // 旧记录：没有分隔，第一行当提示，其余当原始输出
    const nl = text.indexOf("\n");
    head = nl > 0 && nl <= 300 ? text.slice(0, nl) : text.slice(0, 200) + "…";
    raw = text;
    if (/authentication_failed|Failed to authenticate|OAuth (?:token|session)[^\n]{0,30}(?:revoked|expired|could not be refreshed)|"api_error_status"\s*:\s*401/i.test(text))
      head = "登录已失效（登录令牌被撤销或过期）。Claude 请在终端运行 claude 并输入 /login 重新登录，然后再发一次。";
  }
  return `<div class="body">${esc(head.trim())}${raw ? `<details class="raw"><summary>原始输出（${raw.length} 字）</summary><pre>${esc(raw)}</pre></details>` : ""}</div>`;
}
// 同一回合里几家并行的回答放进一组，可以纵向 / 标签 / 并排查看
function placeOutput(d, phase){
  const feed = $("#feed");
  let last = feed.lastElementChild;
  // 跳过“正在…”和成员的提示（比如桌面版占用），免得一条提示把同一轮的并行回答拆成两组
  while (last && (last.classList.contains("start") || (last.classList.contains("notice") && last.dataset.k !== "system"))) {
    last = last.previousElementSibling;
  }
  const canJoin = el => el && el.dataset.phase === phase && !el.classList.contains("step");
  let group = null;
  if (last && last.classList.contains("ev-group") && last.dataset.phase === phase &&
      !last.querySelector(`.grp-items > .ev[data-k="${d.dataset.k}"]`)) {
    last.querySelector(".grp-items").append(d);
    group = last;
  } else if (last && last.classList.contains("output") && canJoin(last) && last.dataset.k !== d.dataset.k) {
    const g = document.createElement("div");
    g.className = "ev-group"; g.dataset.phase = phase;
    g.innerHTML = `<div class="grp-hd"><span class="grp-title">${esc(phase)} · 多家并行回答</span><span class="grp-tabs"></span></div><div class="grp-items"></div>`;
    last.replaceWith(g);
    g.querySelector(".grp-items").append(last, d);
    group = g;
  } else { feed.appendChild(d); return; }
  refreshGroup(group);
}
function refreshGroup(g){
  const items = [...g.querySelectorAll(":scope > .grp-items > .ev")];
  // 并排：几家就几列（最多 4 列）；窄一些的窗口里 4 家排成 2×2（见 app.css），不会出现 3+1
  g.style.setProperty("--cols", Math.min(4, items.length));
  g.dataset.n = items.length;
  const tabs = g.querySelector(".grp-tabs");
  const on = g.dataset.tab || items[0]?.dataset.k;
  tabs.innerHTML = items.map(e => `<button type="button" data-tab="${esc(e.dataset.k)}" class="${e.dataset.k === on ? "on" : ""}">${esc(SHORT[e.dataset.k] || labels[e.dataset.k] || e.dataset.k)}</button>`).join("");
  items.forEach(e => e.classList.toggle("tab-on", e.dataset.k === on));
  setGroupView(g, pref.get("view", "stream"));
}
function setGroupView(g, v){
  g.classList.toggle("view-tabs", v === "tabs");
  g.classList.toggle("view-cols", v === "cols");
}
$("#feed").addEventListener("click", async e => {
  const retry = e.target.closest("[data-retry-review]");
  if (retry) { await retryReview(retry); return; }
  const tab = e.target.closest(".grp-tabs button");
  if (tab) { const g = tab.closest(".ev-group"); g.dataset.tab = tab.dataset.tab; refreshGroup(g); return; }
  const chip = e.target.closest(".file-chip");
  if (chip) { const path = chipPath(chip); if (path) fileAction(path, "open"); return; }
  const copyBtn = e.target.closest(".code-copy");
  if (copyBtn) {
    const ok = await copyText(copyBtn.closest(".code-card").querySelector("code").textContent);
    copyBtn.textContent = ok ? "已复制" : "复制失败"; setTimeout(() => copyBtn.textContent = "复制", 1400); return;
  }
  const wrapBtn = e.target.closest(".code-wrap");
  if (wrapBtn) { const c = wrapBtn.closest(".code-card"); c.classList.toggle("wrap"); wrapBtn.textContent = c.classList.contains("wrap") ? "不换行" : "换行"; return; }
  const act = e.target.closest(".acts button");
  if (act) {
    const ev = act.closest(".ev");
    if (act.dataset.a === "copy") { if (await copyText(evText.get(ev.id) || ev.querySelector(".body").innerText)) ui.toast("已复制这条回答的 Markdown 原文", "ok"); }
    if (act.dataset.a === "fold") { ev.classList.toggle("collapsed"); act.textContent = ev.classList.contains("collapsed") ? "展开" : "折叠"; }
  }
});
// ---------- 文件芯片：左键打开，右键“打开 / 打开所在位置 / 另存为 / 复制路径”（和 Codex 一样） ----------
function chipPath(chip){
  return chip.dataset.path || (chip.dataset.rel ? wsPath(chip.dataset.rel.replace(/^\.?[\\/]/, "")) : "");
}
async function fileAction(path, how, conv = cur){
  if (how === "copy") { if (await copyText(path)) ui.toast("已复制路径：" + path, "ok"); return; }
  try {
    const r = await apiJson("/api/file", {method: "POST", body: JSON.stringify({path, how, conv})});
    if (r.note) ui.toast(r.note, "info", 6000);
    else if (how === "saveas" && r.saved) ui.toast("已另存为：" + r.saved, "ok", 5000);
  } catch (err) {
    ui.alert((how === "open" ? "打不开：" : how === "reveal" ? "打不开所在位置：" : "另存失败：") + err.message);
  }
}
function showFileMenu(x, y, path, conv = cur){
  closeFileMenu();
  const m = document.createElement("div");
  m.className = "menu file-menu"; m.id = "fileMenu";
  m.innerHTML = `<div class="fm-path" title="${esc(path)}">${esc(path.split(/[\\/]/).pop())}</div>` +
    [["open", "打开"], ["reveal", "打开文件所在位置"], ["saveas", "另存为…"], ["copy", "复制路径"]]
      .map(([k, t]) => `<button type="button" data-how="${k}">${t}</button>`).join("");
  document.body.append(m);
  const r = m.getBoundingClientRect();
  m.style.left = Math.max(8, Math.min(x, innerWidth - r.width - 8)) + "px";
  m.style.top = Math.max(8, Math.min(y, innerHeight - r.height - 8)) + "px";
  m.onclick = e => { const how = e.target.dataset?.how; if (how && cur === conv) { closeFileMenu(); fileAction(path, how, conv); } };
}
function closeFileMenu(){ $("#fileMenu")?.remove(); }
document.addEventListener("contextmenu", e => {
  const chip = e.target.closest(".file-chip");
  const file = e.target.closest(".ftree .file");
  const path = chip ? chipPath(chip) : file ? wsPath(file.dataset.rel || "") : "";
  if (!path) return;
  e.preventDefault();
  showFileMenu(e.clientX, e.clientY, path);
});
document.addEventListener("click", e => { if (!e.target.closest("#fileMenu")) closeFileMenu(); }, true);
document.addEventListener("keydown", e => { if (e.key === "Escape") closeFileMenu(); });
addEventListener("blur", closeFileMenu);
$("#feedScroll").addEventListener("scroll", closeFileMenu, {passive: true});
// 运行中的实时计时
setInterval(() => {
  const now = Date.now() / 1000;
  $$(".elapsed[data-ts]").forEach(el => { el.textContent = "已用时 " + fmtSecs(now - +el.dataset.ts); });
}, 1000);
// 回合目录：每一轮提问 + 各阶段回答（带结论），点击定位
let tocPending = false;
function scheduleToc(){
  if (tocPending) return;
  tocPending = true;
  requestAnimationFrame(() => { tocPending = false; buildToc(); });
}
function buildToc(){
  const box = $("#toc");
  if (!box) return;
  const items = $$("#feed .ev.user, #feed .ev.output, #feed .ev.error:not(.system)");
  if (!items.length) { box.innerHTML = '<span class="hint">打开一个对话后，这里列出每一轮提问和各阶段回答。</span>'; return; }
  box.innerHTML = items.map(e => {
    if (e.classList.contains("user")) {
      const t = (evText.get(e.id) || e.textContent).trim().split("\n")[0];
      return `<a href="#${e.id}" class="q" data-go="${e.id}"><span class="t">❓ ${esc(t)}</span></a>`;
    }
    const v = e.querySelector(".verdict")?.textContent.replace("结论：", "") || "";
    const err = e.classList.contains("error") ? " ⚠ 失败" : "";
    return `<a href="#${e.id}" class="sub" data-go="${e.id}"><span class="dot" style="background:${colors[e.dataset.k] || "var(--system)"}"></span>` +
      `<span class="t">${esc(SHORT[e.dataset.k] || labels[e.dataset.k] || e.dataset.k)} · ${esc(e.dataset.phase || "")}${esc(err)}</span>${v ? `<span class="hint">${esc(v)}</span>` : ""}</a>`;
  }).join("");
}
$("#toc").addEventListener("click", e => {
  const a = e.target.closest("[data-go]");
  if (!a) return;
  e.preventDefault();
  const el = document.getElementById(a.dataset.go);
  if (!el) return;
  const g = el.closest(".ev-group.view-tabs");
  if (g) { g.dataset.tab = el.dataset.k; refreshGroup(g); }
  el.closest("details")?.setAttribute("open", "");
  el.scrollIntoView({behavior: "smooth", block: "start"});
});

// ---------- 打开对话、轮询 ----------
let pollVersion = 0, activeTurns = 0;
// ---------- 每家一行状态：排队 / 启动中 / 运行中 / 完成 / 失败 / 超时 / 已取消 / 已放弃，失败的可以单独重试 ----------
const AGENT_STATES = {
  waiting: ["等额度恢复", "run"],
  queued: ["排队中", "run"], starting: ["启动中", "run"], running: ["运行中", "run"], done: ["完成", "ok"],
  failed: ["失败", "bad"], timeout: ["超时", "bad"], cancelled: ["已取消", "muted"], abandoned: ["已放弃", "muted"],
  interrupted: ["已中断", "muted"],
};
let barJob = null;
const pendingReviewRetries = new Set();
function reviewRetryKey(id, turn, event){ return `${id}/${turn}/${event}`; }
function renderReviewRetries(job){
  const feed = $("#feed");
  feed.querySelectorAll("[data-retry-review]").forEach(b => b.remove());
  for (const {agent, turn, event} of job.retryable_reviews || []) {
    if (!Number.isInteger(event) || turn !== job.turns) continue;
    const card = feed.querySelector(`.ev[data-review-card="${event}"][data-k="${CSS.escape(agent)}"]`);
    if (!card || card.classList.contains("output")) continue;
    if (card.classList.contains("start")) {
      // 老版本意外退出时可能只留下 start；再次打开应展示可补审的原卡，停止计时。
      card.classList.replace("start", "error");
      card.querySelector(".hd").innerHTML = `${avatar(agent)}<span class="who">${esc(labels[agent] || agent)}</span><span class="stage">${esc(card.dataset.phase)}</span>`;
      const message = document.createElement("div");
      message.className = "body"; message.textContent = "审查中断，未收到答复。"; card.append(message);
    }
    const b = document.createElement("button");
    b.type = "button"; b.className = "review-retry"; b.dataset.retryReview = event;
    b.disabled = pendingReviewRetries.has(reviewRetryKey(job.id, turn, event));
    b.textContent = b.disabled ? "重试中…" : "重试该席审查";
    card.querySelector(".hd").append(b);
  }
}
async function retryReview(button){
  const id = cur, turn = activeTurns, event = Number(button.dataset.retryReview);
  const agent = button.closest(".ev").dataset.k, key = reviewRetryKey(id, turn, event);
  if (!id || button.disabled || pendingReviewRetries.has(key)) return;
  pendingReviewRetries.add(key); button.disabled = true; button.textContent = "重试中…";
  try {
    await apiJson(`/api/job/${id}/retry-review`, {method:"POST", body:JSON.stringify({agent, turn, event})});
  } catch (err) {
    if (cur === id && activeTurns === turn) ui.alert("没法重试：" + err.message);
  } finally {
    pendingReviewRetries.delete(key);
    if (cur === id && activeTurns === turn) openJob(id, turn);
    loadJobs();
  }
}
function fmtDur(sec){ sec = Math.max(0, Math.round(sec)); const m = Math.floor(sec / 60), s = sec % 60; return m ? `${m}:${String(s).padStart(2, "0")}` : `${s} 秒`; }
function renderAgentBar(job){
  const bar = $("#agentBar");
  barJob = job;
  const states = (job && job.agent_state) || {};
  const keys = (job.targets || Object.keys(states)).filter(k => states[k] && states[k].turn === job.turns);
  if (!keys.length) { bar.hidden = true; bar.innerHTML = ""; return; }
  bar.hidden = false;
  const canRetry = job.mode === "direct" && job.state !== "running" && job.continuation?.kind !== "verify";
  bar.innerHTML = keys.map(k => {
    const st = states[k];
    const state = job.state === "interrupted" && AGENT_STATES[st.state]?.[1] === "run" ? "interrupted" : st.state;
    const [label, cls] = AGENT_STATES[state] || [state, "muted"];
    const active = cls === "run";
    const reset = new Date(st.quota_reset_at * 1000);
    const hasReset = typeof st.quota_reset_at === "number" && Number.isFinite(reset.getTime());
    const time = active ? `<span class="ab-time" data-started="${st.started}"></span>`
      : hasReset ? `<span class="ab-time">预计重置 <time datetime="${reset.toISOString()}">${esc(reset.toLocaleString(window.ROUNDTABLE_LANG, {month:"short", day:"numeric", hour:"2-digit", minute:"2-digit", second:"2-digit"}))}</time></span>`
      : (st.state === "done" && st.note ? `<span class="ab-time">${esc(st.note)}</span>` : "");
    const retry = canRetry && ["failed", "timeout", "cancelled", "abandoned"].includes(st.state)
      ? `<button type="button" class="ab-retry" data-k="${esc(k)}" title="只让这一家把这一轮再答一次">重试</button>` : "";
    return `<span class="ab-item ${cls}" title="${esc((labels[k] || k) + "：" + label + (st.note ? "（" + st.note + "）" : ""))}">` +
      `<span class="dot" style="background:${colors[k] || "#999"}"></span>${esc(SHORT[k] || labels[k] || k)}` +
      `<span class="ab-state">${active ? '<span class="spin"></span>' : ""}${esc(label)}</span>${time}${retry}</span>`;
  }).join("");
  tickAgentBar();
}
function tickAgentBar(){
  document.querySelectorAll("#agentBar .ab-time[data-started]").forEach(el => {
    el.textContent = fmtDur(Date.now() / 1000 - Number(el.dataset.started));
  });
}
setInterval(tickAgentBar, 1000);
$("#agentBar").addEventListener("click", async e => {
  const b = e.target.closest(".ab-retry");
  if (!b || !cur) return;
  b.disabled = true; b.textContent = "重试中…";
  try {
    await apiJson(`/api/job/${cur}/retry`, {method: "POST", body: JSON.stringify({agent: b.dataset.k})});
    openJob(cur);          // 重新开始轮询，显示这一家的新结果
    loadJobs();
  } catch (err) { b.disabled = false; b.textContent = "重试"; ui.alert("没法重试：" + err.message); }
});

function openJob(id, turns = window._jobs?.[id]?.turns || 0){
  if (id !== cur) clearFileView();
  const job = window._jobs?.[id];
  if (id !== cur && job?.state === "needs_input" && job.decision_settings)
    applyWorkflowSettings({...job.decision_settings, write:false});
  showDraft(id);
  pollVersion++; activeTurns = turns;
  cur = id; since = 0; resetFeed();
  $("#taskBoard").hidden = true; $("#taskBoard").replaceChildren();
  $("#stop").disabled = window._jobs?.[id]?.state !== "running";   // 第一次轮询回来前先按列表里的状态
  try { localStorage.setItem("cur", id); } catch(e){}
  clearInterval(timer); poll(); timer = setInterval(poll, 1500);
  document.querySelectorAll(".job").forEach(j => j.classList.toggle("on", j.dataset.id === id));
  loadSessions(); titleBar(); closeDrawer();
}
function renderMeetingProgress(job){
  const target = $("#meetingProgress"), p = job.continuation, r = job.resume_review;
  const flow = job.flow || {}, t = meetingText, id = job.id, turn = job.turns;
  const state = JSON.stringify([id, turn, job.state, p, r, flow, job.evidence, job.ratings]);
  if (state === target._last) return;
  target._last = state;
  const scroll = feedScroller(), bottom = scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 90;
  target.replaceChildren();
  const add = (parent, name, text="", cls="") => {
    const child = document.createElement(name);
    child.className = cls; child.textContent = text; parent.append(child);
    return child;
  };
  const button = (text, key, click) => {
    const b = add(target, "button", text, "btn");
    b.type = "button"; b.id = key; b.onclick = click;
    return b;
  };
  const label = k => labels[k] || SHORT[k] || k;
  function selectOption(select, text, value){
    select.add(new Option(text, value));
  }
  async function send(path, data, writes){
    if (id !== cur || turn !== activeTurns || target._busy) return;
    target._busy = true;
    const buttons = [...target.querySelectorAll("button:not(:disabled)")];
    buttons.forEach(b => b.disabled=true);
    try {
      if (writes && !await ui.confirm(t("将沿用本轮的文件写入范围，继续前请检查已完成的改动。","The original write scope will apply. Check existing changes before continuing."),
              {title:t("继续可写任务","Resume with write access"),ok:t("继续","Continue")})) return;
      if (id !== cur || turn !== activeTurns || target._last !== state) return;
      await apiJson("/api/job/" + id + "/" + path, {method:"POST", body:JSON.stringify(data)});
      if (cur === id && activeTurns === turn) openJob(id, turn);
      loadJobs();
    } catch (err) {
      if (cur === id) ui.alert(err.message);
    } finally {
      target._busy = false; buttons.forEach(b => b.disabled=false);
    }
  }
  function advance(extra={}){
    return send("continue-step",{turn,stamp:p.stamp,...extra},p.write && p.kind !== "choose");
  }
  if (flow.phase) {
    const order = ["propose","vote","plan","execute","integrate","audit","repair","done"];
    const names = t(["提案","评选","分工","执行","整合","验收","返工","交付"],
                    ["Propose","Vote","Assign","Work","Integrate","Check","Revise","Deliver"]);
    const phase = flow.phase === "pending" ? "audit" : flow.phase;
    const track = add(target, "ol", "", "phase-track");
    order.forEach((key,i)=>{
      const step = add(track,"li",names[i],key===phase ? "current" : "");
      if (key===phase) step.setAttribute("aria-current","step");
    });
    if (flow.revision) add(target, "small", t("已返工 ","Revisions completed ") + flow.revision);
    if (flow.chosen) {
      const details = add(target,"details");
      details.open = flow.gate === "approve";
      add(details,"summary",t("已选方案与分工 ","Selected proposal and tasks ") + flow.selected);
      add(details,"p",flow.chosen,"original");
      for (const row of flow.plan || []) {
        add(details,"p",label(flow.assigned?.[row.agent] || row.agent)+" · "+row.task+"  "+row.files.join(", "),"original");
      }
    }
  }
  for (const row of job.ratings || []) {
    const box = add(target,"details");
    add(box,"summary", t("独立评分和作者","Scores and authors") + " · " + (window.RT_T?.(row.round) ?? row.round));
    for (const [ref,author] of Object.entries(row.authors || {})) {
      const scores = Object.entries(row.scores[ref] || {}).map(([k,n])=>label(k) + " " + n + "/10");
      add(box,"p",ref+" · "+label(author)+"  /  "+(scores.join(" · ") || t("无有效评分","No valid scores")));
    }
  }
  if (job.evidence?.length) {
    const box = add(target,"details"), count = job.evidence.filter(e=>e.unresolved).length;
    box.open = count>0;
    add(box,"summary",t("证据表","Verification") + " · " + job.evidence.length + t(" 项，"," checks, ") + count + t(" 项待处理"," open"));
    add(box,"small",t("复算仅核对等式，引文仅比对交付正文。其余为成员意见。","Checks cover arithmetic and quotes from the deliverable only. Other findings are reviewer opinions."));
    for (const item of job.evidence) {
      const row = add(box,"div","", "finding" + (item.unresolved ? " open" : ""));
      const verdict = {support:t("支持","Supports"),challenge:t("质疑","Disputes"),uncertain:t("待核实","Uncertain")};
      add(row,"strong", item.claim,"claim");
      add(row,"small",label(item.seat)+" · "+verdict[item.verdict]);
      add(row,"div", item.basis,"original");
      if (item.quote) add(row,"p",(item.excerpt==="found" ? t("已定位引文","Quote found") : t("未找到引文","Quote not found"))+" · "+item.quote);
      if (item.equation) {
        const status={match:t("复算相符","Calculation matches"),mismatch:t("复算不符","Calculation mismatch"),
                      unsupported:t("无法复算","Not recalculated")};
        add(row,"p",status[item.math]+" · "+item.equation);
      }
    }
  }
  if (r) {
    add(target,"p",t("审查已齐，可直接交给原作者修订。","All reviews are in. Resume with the original author."));
    button(t("继续修订","Resume revision"),"resumeAuthor",()=>
      send("resume-review",{turn:r.turn,round:r.round,draft_event:r.draft_event},r.write));
  }
  if (p) {
    if (p.kind==="choose") {
      for (const [ref, proposal] of Object.entries(flow.candidates || {})) {
        add(target,"p",proposal,"original");
        button(t("选择 ","Choose ")+ref,"proposal-"+ref,()=>advance({proposal:ref}));
      }
    } else if (p.kind==="choices") {
      add(target,"strong",t("冻结稿 ","Frozen draft ")+p.ref);
      const fields = [];
      for (const [ref,item] of Object.entries(p.options)) {
        if (item.selected) {
          add(target,"p",ref+" · "+item.question+" — "+item.selected,"original");
        } else if (!p.missing.length) {
          const field = add(target,"label",ref+" · "+item.question,"decision-field");
          const select = add(field,"select"); select.dataset.question=ref;
          selectOption(select,t("请选择","Choose"),"");
          item.options.forEach((value,i)=>selectOption(select,value,ref+"/"+(i+1)));
          fields.push(select);
        }
      }
      if (fields.length) {
        const b = button(t("采纳我的选择","Apply my choices"),"chooseOptions",()=>
          advance({selections:Object.fromEntries(fields.map(f=>[f.dataset.question,f.value]))}));
        b.disabled=true;
        fields.forEach(f=>f.onchange=()=>b.disabled=fields.some(x=>!x.value));
      }
      const more = p.number > p.limit;
      button(more ? t("追加一轮核对","Add one verification round") : t("续议未决项","Resume open items"),
             "resumeChoices",()=>advance()).classList.add("ghost");
    } else {
      const title = {approve:t("确认分工并执行","Approve and run"), recheck:t("复审最后一稿","Review the last revision"),
                     verify:t("补齐核验","Retry missing checks"),
                     workflow:t("只补未完成的步骤","Resume unfinished steps")};
      button(title[p.kind] || t("从中断处继续","Resume where stopped"), "resumeStep",()=>advance());
      if (p.kind==="workflow" && flow.missing?.length===1) {
        const owner = flow.missing[0], select=add(target,"select");
        select.setAttribute("aria-label",t("改派成员","Reassign to"));
        for (const k of job.targets.filter(k=>k!==(flow.assigned?.[owner] || owner))) selectOption(select,label(k),k);
        button(t("改派缺失任务","Reassign missing task"),"reassignStep",()=>advance({substitute:select.value})).classList.add("ghost");
      }
    }
  }
  target.querySelectorAll(".original,.claim").forEach(el=>el.setAttribute("data-no-i18n",""));
  target.hidden = !target.childElementCount;
  if (bottom && !target.hidden) scroll.scrollTop = scroll.scrollHeight;
}
let pollingVersion = null;
async function poll(){
  const id = cur, version = pollVersion;
  if (!cur || pollingVersion === version) return;
  pollingVersion = version;
  try {
    const r = await apiJson(`/api/job/${id}?since=${since}`);
    if (!r.events || version !== pollVersion || id !== cur || r.job.turns < activeTurns) return;
    if (activeTurns && r.job.turns !== activeTurns) {
      openJob(id, r.job.turns);
      return;
    }
    activeTurns = r.job.turns;
    $("#pollStatus").textContent = "";
    r.events.forEach(addEvent); since += r.events.length;
    renderReviewRetries(r.job);
    renderMeetingProgress(r.job);
    renderAgentBar(r.job); renderBoard(r.job); renderTieDecision(r.job);
    const running = r.job.state === "running";
    $("#stop").disabled = !running;
    if (!running){
      clearInterval(timer);
      $("#feed").querySelectorAll(".ev.start").forEach(el => el.remove());
      await loadJobs(); loadFiles(); loadSessions(); loadUsage();
    }
  } catch (err) {
    if (version !== pollVersion || id !== cur) return;
    if (err.status === 404) {
      // 旧版操作响应可能正在通过列表核对；先让该操作完成核对。
      if (pendingChanges.has(id) || pendingChanges.has("stop/" + id)) return;
      newConversation();
      $("#pollStatus").textContent = "该对话已不存在";
      await loadJobs();
    } else {
      $("#pollStatus").textContent = "读取对话失败，将自动重试：" + err.message;
    }
  } finally { if (pollingVersion === version) pollingVersion = null; }
}

// ---------- 侧栏：对话列表、搜索、分组、改名 / 置顶 / 删除 ----------
let jobsQueue = Promise.resolve();
function loadJobs(){
  jobsQueue = jobsQueue.then(refreshJobs).catch(err => {
    $("#jobsStatus").textContent = "刷新对话列表失败，请重试：" + err.message;
    $("#retryJobs").hidden = false;
    return null;
  });
  return jobsQueue;
}
const STATE_NAMES = {running:"进行中",done:"完成",partial:"部分失败",error:"出错",cancelled:"已停止",interrupted:"已中断",needs_input:"待你决定"};
// 互审跑满轮数、最后的修订待复审且没人失败过：显示“待复审”，不算“部分失败”
function stateName(j){
  if (j.summary_pending) return j.state === "running" ? "正在汇总" : "汇总待补";
  if (j.pending_review) return "待复审";
  if (j.pending_directory_check) return "目录待核实";
  return STATE_NAMES[j.state] || j.state;
}
async function refreshJobs(){
  const r = await apiJson("/api/jobs");
  // 首屏的待决定对话要等模型选项和默认模式就绪，才能恢复当时的设置。
  await initialComposerReady;
  const when = t => { const d = new Date(t*1000); return d.toDateString() === new Date().toDateString() ? d.toLocaleTimeString([], {hour:"2-digit",minute:"2-digit"}) : d.toLocaleDateString(); };
  const row = j => `<div class="job ${j.id===cur?'on':''}" data-id="${j.id}" title="${esc(j.title || j.prompt)}">
      <span class="st ${esc(j.state)}" title="${esc(stateName(j))}"></span>
      <div class="jt">${esc(j.title || j.prompt)}</div>
      <small>${MODE_SHORT[j.mode] || j.mode} · ${stateName(j)} · ${j.turns > 1 ? j.turns + " 轮 · " : ""}${when(j.updated || j.created)}${j.save_failed ? ' · <b style="color:var(--danger)">保存失败</b>' : ""}</small>
      <span class="ops">
        <a href="#" data-act="rename" title="改标题">✎</a>
        <a href="#" data-act="pin" title="${j.pinned ? '移回最近对话' : '移到项目（置顶）'}">${j.pinned ? '↓' : '★'}</a>
        <a href="#" data-act="del" title="删除">🗑</a>
      </span></div>`;
  const pinned = r.jobs.filter(j => j.pinned), temp = r.jobs.filter(j => !j.pinned);
  $("#pinned").innerHTML = pinned.map(row).join("") || '<span class="sb-empty">把重要的对话用 ★ 移到这里</span>';
  $("#jobs").innerHTML = temp.map(row).join("") || '<span class="sb-empty">暂无</span>';
  window._jobs = Object.fromEntries(r.jobs.map(j => [j.id, j]));
  $("#jobsStatus").textContent = "";
  $("#retryJobs").hidden = true;
  applyJobFilter(); titleBar();
  return window._jobs;
}
function applyJobFilter(){
  const q = $("#jobSearch").value.trim().toLowerCase();
  $$(".job").forEach(el => {
    const j = (window._jobs || {})[el.dataset.id] || {};
    el.classList.toggle("filtered-out", !!q && !String(j.title || j.prompt || "").toLowerCase().includes(q));
  });
}
$("#jobSearch").addEventListener("input", applyJobFilter);
$$(".group-hd").forEach(h => {
  const g = h.parentElement, key = "fold." + g.dataset.group;
  g.classList.toggle("folded", !!pref.get(key, false));
  h.onclick = () => { g.classList.toggle("folded"); pref.set(key, g.classList.contains("folded")); };
});
const pendingChanges = new Set();
async function changeJob(id, act, body = {}){
  const key = act === "stop" ? "stop/" + id : id;
  if (pendingChanges.has(key)) return;
  pendingChanges.add(key);
  const url = act === "stop" ? "/api/cancel/" + id :
    `/api/job/${id}/${act === "del" ? "delete" : "meta"}`;
  try {
    let reply;
    try {
      reply = await apiJson(url, {method:"POST", body:JSON.stringify(body)});
    } catch (err) {
      if (err.status !== 404) throw err;
      if (cur === id) newConversation();
      await loadJobs();
      ui.alert("该对话已不存在");
      return;
    }
    if (act === "stop" || act === "del") {
      if (reply.ok === false && !("error" in reply)) {
        const jobs = await loadJobs();
        if (!jobs || jobs[id]) throw new Error("无法确认对话已移除，请重试");
        if (cur === id) newConversation();
        ui.alert("该对话已不存在");
        return;
      }
      if (reply.ok !== true) throw new Error("服务端未确认操作");
      if (act === "stop") return;
      drafts.delete(id);
      if (cur === id) newConversation();
      if (Array.isArray(reply.leftovers) && reply.leftovers.length)
        ui.alert("对话已删除，但下面这些文件或文件夹没有自动删掉（可能正被占用，或是旧对话的归档需要你核对是不是它的），请确认后手动删除：\n\n" + reply.leftovers.join("\n"));
    } else if (reply.job?.id !== id) {
      throw new Error("服务端未确认对话更新");
    }
    await loadJobs();
  } catch (err) {
    ui.alert("操作失败，请重试：" + err.message);
  } finally {
    pendingChanges.delete(key);
  }
}
$("#sidebar").addEventListener("click", async e => {
  const el = e.target.closest(".job"); if (!el) return;
  const id = el.dataset.id, act = e.target.dataset.act, j = (window._jobs || {})[id] || {};
  if (!act) return openJob(id);
  e.preventDefault(); e.stopPropagation();
  if (pendingChanges.has(id)) return;
  if (act === "rename") {
    const t = await ui.prompt("对话标题：", j.title || j.prompt || "", {title: "改标题", ok: "保存"}); if (t === null) return;
    changeJob(id, act, {title:t});
  } else if (act === "pin") {
    if (!j.pinned) {
      const t = await ui.prompt("移到项目，起个标题方便分辨：", j.title || j.prompt || "", {title: "移到项目", ok: "移过去"}); if (t === null) return;
      changeJob(id, act, {title:t, pinned:true});
    } else changeJob(id, act, {pinned:false});
  } else if (act === "del") {
    // 各轮还留在磁盘上的工作目录：删除记录不会删它们。分开列：确定保留的 / 本轮还在跑、收尾时可能回收的；查不到也要说
    let keptText = "";
    try {
      const r = await apiJson(`/api/job/${id}/kept`);
      const line = d => `第 ${d.turn} 轮：${d.path}`;
      if (r.kept?.length) keptText += "\n\n这些工作目录会留在磁盘上（不会被删除），需要的话先记下：\n" + r.kept.map(line).join("\n");
      if (r.running?.length) keptText += "\n\n这一轮还在跑，下面这些目录收尾时可能被回收（有你需要的文件会自动保留）：\n" + r.running.map(line).join("\n");
      if (r.unknown?.length) keptText += "\n\n下面这些目录暂时无法核实（读不了，可能还在）：\n" + r.unknown.map(line).join("\n");
    } catch (e) {
      keptText = "\n\n（没查到这场对话留在磁盘上的工作目录：" + e.message + "。删除记录本身不会删任何工作目录。）";
    }
    const refsNote = "如果这场对话用过独立 Git 工作树，仓库中的 refs/roundtable/ 交付引用会保留。";
    if (!await ui.confirm(`删除「${j.title || j.prompt}」的记录？删除后不能恢复（智能体那边的会话不受影响）。\n\n${refsNote}${keptText}`,
                          {title: "删除对话", ok: "删除", danger: true})) return;
    changeJob(id, act);
  }
});
// 侧栏：收起 / 窄屏抽屉 / 拖动调宽
const narrow = () => matchMedia("(max-width: 899px)").matches;
function closeDrawer(){ $("#app").classList.remove("sb-open"); }
$("#sbCollapse").onclick = () => { $("#app").classList.add("sb-collapsed"); pref.set("sbCollapsed", true); };
$("#sbOpen").onclick = () => {
  if (narrow()) $("#app").classList.toggle("sb-open");
  else { $("#app").classList.remove("sb-collapsed"); pref.set("sbCollapsed", false); }
};
$("#scrim").onclick = closeDrawer;
if (pref.get("sbCollapsed", false)) $("#app").classList.add("sb-collapsed");
(function sidebarResize(){
  const w = pref.get("sbWidth", 0);
  if (w) $("#app").style.setProperty("--sidebar-w", w + "px");
  const handle = $("#sbResizer");
  handle.addEventListener("pointerdown", e => {
    e.preventDefault(); handle.setPointerCapture(e.pointerId); handle.classList.add("dragging");
    const move = ev => {
      const width = Math.max(200, Math.min(380, ev.clientX));
      $("#app").style.setProperty("--sidebar-w", width + "px");
    };
    const up = ev => {
      handle.classList.remove("dragging");
      handle.removeEventListener("pointermove", move); handle.removeEventListener("pointerup", up);
      pref.set("sbWidth", Math.max(200, Math.min(380, ev.clientX)));
    };
    handle.addEventListener("pointermove", move); handle.addEventListener("pointerup", up);
  });
})();
// 顶栏：当前对话标题（点击内联改名）+ 模式标签
function titleBar(){
  const t = $("#convTitle"), tag = $("#convMode");
  const j = cur && (window._jobs || {})[cur];
  const renameHint = window.ROUNDTABLE_LANG === "en" ? "Click to rename" : "点击改名";
  if (!cur || !j) {
    t.textContent = cur ? "…" : "新对话"; t.classList.add("idle"); tag.hidden = true;
    t.title = renameHint;
    document.title = "圆桌"; return;
  }
  t.textContent = j.title || j.prompt; t.classList.remove("idle");
  t.title = (j.title || j.prompt) + " · " + renameHint;   // 标题被截断时，悬停能看到全名
  tag.hidden = false;
  tag.textContent = (MODE_SHORT[j.mode] || j.mode) + (j.turns > 1 ? ` · 第 ${j.turns} 轮` : "") + ` · ${stateName(j)}`;
  document.title = (j.title || j.prompt).slice(0, 40) + " · 圆桌";
}
$("#convTitle").onclick = () => {
  const t = $("#convTitle");
  if (!cur || t.classList.contains("idle") || $(".title-edit")) return;
  const id = cur, j = (window._jobs || {})[id] || {};
  const input = document.createElement("input");
  input.className = "title-edit"; input.value = j.title || j.prompt || "";
  t.hidden = true; t.after(input); input.focus(); input.select();
  let done = false;
  const finish = save => {
    if (done) return; done = true;
    const v = input.value.trim();
    input.remove(); t.hidden = false;
    if (save && v && v !== (j.title || j.prompt)) changeJob(id, "rename", {title: v});
  };
  input.addEventListener("keydown", e => {
    if (e.key === "Enter" && !e.isComposing) { e.preventDefault(); finish(true); }
    if (e.key === "Escape") { e.preventDefault(); finish(false); }
  });
  input.addEventListener("blur", () => finish(true));
};

// ---------- 右侧抽屉：回合目录 / 工作区文件 ----------
function openInspector(tab){
  $("#inspector").hidden = false; $("#inspBtn").classList.add("on");
  if (tab) showInspTab(tab);
  pref.set("insp", true);
}
function closeInspector(){ $("#inspector").hidden = true; $("#inspBtn").classList.remove("on"); pref.set("insp", false); }
function showInspTab(tab){
  $$(".insp-tabs .tab").forEach(b => b.classList.toggle("on", b.dataset.tab === tab));
  $("#tocPane").hidden = tab !== "toc"; $("#filesPane").hidden = tab !== "files";
  pref.set("inspTab", tab);
  if (tab === "files") loadFiles();
}
$("#inspBtn").onclick = () => $("#inspector").hidden ? openInspector() : closeInspector();
$("#inspClose").onclick = closeInspector;
$("#inspScrim").onclick = closeInspector;
$$(".insp-tabs .tab").forEach(b => b.onclick = () => showInspTab(b.dataset.tab));
$("#wsBtn").onclick = () => { openInspector("files"); closeDrawer(); };
let fileList = [];
async function loadFiles(){
  try {
    const r = await apiJson("/api/files");
    fileList = r.files || [];
    renderFiles();
    $("#filesStatus").textContent = "";
  } catch (err) { $("#filesStatus").textContent = "刷新文件列表失败，请重试：" + err.message; }
}
function fmtSize(n){ return n < 1024 ? n + " B" : n < 1048576 ? (n / 1024).toFixed(1) + " KB" : (n / 1048576).toFixed(1) + " MB"; }
function renderFiles(){
  const q = $("#fileFilter").value.trim().toLowerCase();
  const list = q ? fileList.filter(f => f.path.toLowerCase().includes(q)) : fileList;
  if (!list.length) { $("#files").innerHTML = `<span class="hint">${q ? "没有匹配的文件" : "空"}</span>`; return; }
  const tree = {};
  list.forEach(f => {
    const parts = f.path.split("/"); let node = tree;
    parts.slice(0, -1).forEach(p => { node = node[p + "/"] = node[p + "/"] || {}; });
    node[parts[parts.length - 1]] = f;
  });
  const draw = (node, depth) => Object.keys(node).sort((a, b) => (b.endsWith("/") - a.endsWith("/")) || a.localeCompare(b)).map(k => {
    const v = node[k];
    if (k.endsWith("/")) return `<details class="dir" ${q || depth < 1 ? "open" : ""}><summary title="${esc(k)}">📁 ${esc(k.slice(0, -1))}</summary><div class="kids">${draw(v, depth + 1)}</div></details>`;
    return `<div class="file" data-rel="${esc(v.path)}" title="${esc(v.path)}（左键打开，右键更多）"><span class="n">📄 ${esc(k)}</span><span class="sz">${fmtSize(v.size || 0)}</span>` +
      `<span class="fa"><button type="button" data-add="${esc(v.path)}" title="把这个文件的本机路径加入本轮">加入</button><button type="button" data-copy="${esc(v.path)}" title="复制本机路径">复制</button></span></div>`;
  }).join("");
  $("#files").innerHTML = draw(tree, 0);
}
const wsPath = rel => (WS ? WS.replace(/[\\/]+$/, "") + "\\" : "") + rel.replace(/\//g, "\\");
$("#files").addEventListener("click", async e => {
  const add = e.target.dataset?.add, cp = e.target.dataset?.copy;
  const name = !add && !cp && e.target.closest(".ftree .file .n");
  if (name) { fileAction(wsPath(name.closest(".file").dataset.rel), "open"); return; }
  if (add) { addPath(wsPath(add)); ui.toast("已加入本轮路径：" + add, "ok"); }
  if (cp && await copyText(wsPath(cp))) ui.toast("已复制路径：" + wsPath(cp), "ok");
});
$("#fileFilter").addEventListener("input", renderFiles);
$("#refreshFiles").onclick = e => { e.preventDefault(); loadFiles(); };

// ---------- 设置 ----------
let settingsData = null;
async function loadSettings(){
  try { settingsData = await apiJson("/api/settings"); } catch(e){ settingsData = null; }
  return settingsData;
}
const providerSpec = {
  claude: {name:"Claude", base:"https://api.anthropic.com", protocols:{messages:"Messages", "messages-key":"Messages (x-api-key)", chat:"Chat Completions", responses:"Responses"}},
  codex: {name:"Codex", base:"https://api.openai.com/v1", protocols:{responses:"Responses", chat:"Chat Completions"}},
  gemini: {name:"Gemini", base:"https://generativelanguage.googleapis.com/v1beta", protocols:{generate:"generateContent", chat:"Chat Completions", responses:"Responses"}},
  deepseek: {name:"DeepSeek", base:"https://api.deepseek.com", protocols:{chat:"Chat Completions", responses:"Responses"}}
};
const providers = Object.keys(providerSpec);
const modeId = k => "#set" + k[0].toUpperCase() + k.slice(1);
const field = (k,suffix) => document.getElementById(k+suffix);
const defaultMode = k => k==="gemini" ? "cli" : "auto";


async function openSourceSettings(key){
  if (!await loadSettings()) return ui.alert(meetingText("读取设置失败，请稍后再试","Could not load settings. Try again."));
  fillSettings();
  $("#settings").showModal();
  $('.set-nav [data-page="models"]').click();
  const btn=field(key,"AddProfile");
  btn.scrollIntoView({block:"center"});
  btn.focus({preventScroll:true});
}
function readProfile(box){
  const f=k=>box.querySelector(`[data-field="${k}"]`);
  const row={name:f("name").value.trim(),base_url:f("base_url").value.trim(),protocol:f("protocol").value,
             models:f("models").value.split(/[\n,，]+/).map(s=>s.trim()).filter(Boolean)};
  if (box.dataset.id) Object.assign(row,{id:box.dataset.id, revision:box.dataset.revision});
  if (f("keyless").checked) row.keyless=true;
  else if(f("secret").value.trim()) row.secret=f("secret").value.trim();
  return row;
}
function addProfile(k,row={}){
  const t=meetingText, list=field(k,"Profiles");
  const box=document.createElement("details");
  box.className="profile-card api-details";
  if (row.id) Object.assign(box.dataset,{id:row.id,revision:row.revision});
  box.open=!row.id;
  const choices=Object.entries(providerSpec[k].protocols).map(([v,l])=>`<option value="${v}">${esc(l)}</option>`).join("");
  box.innerHTML=`<summary></summary>
    <label class="set"><span>${t("来源名称","Source name")}</span><input data-field="name" type="text" maxlength="64" autocomplete="off" placeholder="${t("例如 工作室","e.g. Studio")}"></label>
    <label class="set"><span>${t("接口协议","Protocol")}</span><select data-field="protocol">${choices}</select></label>
    <label class="set"><span>${t("API 基础地址","API base URL")}</span><input data-field="base_url" type="url" autocomplete="off" spellcheck="false" maxlength="512" placeholder="https://…"></label>
    <label class="set"><span>${t("模型 ID","Model IDs")}</span><textarea rows="2" data-field="models" spellcheck="false" placeholder="${t("每行一个，可填多个","One per line")}"></textarea></label>
    <label class="set"><span>${t("API 密钥","API key")}</span><input data-field="secret" type="password" autocomplete="new-password" spellcheck="false" maxlength="1280"></label>
    <label class="local-no-key" hidden><input data-field="keyless" type="checkbox"> ${t("此本机服务无需密钥","This local service requires no key")}</label>
    <div class="hint">${t("密钥按来源保存在 Windows 凭据管理器。测试会发送一条短消息，可能计费。","Keys are stored per source in Windows Credential Manager. Tests send a short request and may incur charges.")}</div>
    <div class="api-actions"><select class="profile-model" aria-label="${t("测试模型","Model to test")}"></select>
      <button type="button" class="btn profile-test">${t("测试连接","Test connection")}</button>
      <button type="button" class="btn ghost profile-remove">${t("移除来源","Remove source")}</button>
    </div>
    <div class="hint api-result" role="status"></div>`;
  const f=s=>box.querySelector(`[data-field="${s}"]`);
  for(const key of ["name","protocol","base_url"]) if (row[key]) f(key).value=row[key];
  f("models").value=(row.models||[]).join("\n");
  f("keyless").checked=!!row.keyless;
  const select=box.querySelector(".profile-model"),test=box.querySelector(".profile-test"),result=box.querySelector(".api-result");
  function update(event){
    if (["base_url","keyless"].includes(event?.target?.dataset?.field)) f("secret").value="";
    const url=f("base_url").value.trim().replace(/\/+$/,"");
    const local=/^https?:\/\/(127\.0\.0\.1|localhost|\[::1\])(:\d+)?(\/|$)/i.test(url);
    f("keyless").closest("label").hidden=!local;
    if (!local) f("keyless").checked=false;
    f("secret").disabled=f("keyless").checked;
    f("secret").placeholder=f("keyless").checked ? t("免密","No key") : row.id&&!row.keyless&&row.base_url===url?
      t("留空沿用已保存的密钥","Leave blank to keep saved key"):t("输入密钥","Enter API key");
    const data=readProfile(box);
    box.querySelector("summary").textContent=(data.name||t("新 API 来源","New API source"))+" · "+data.models.length+t(" 个模型"," models");
    const prior=select.value;
    select.replaceChildren(...data.models.map(m=>new Option(m,m)));
    if (data.models.includes(prior)) select.value=prior;
    select.hidden=data.models.length<2;
    result.textContent="";
  }
  box.addEventListener("input",update);
  box.addEventListener("change",update);
  box.querySelector(".profile-remove").onclick=async()=>{
    if (row.id && !await ui.confirm(t("保存后将移除此来源及专属密钥，其他登录不受影响。继续吗？","Saving will remove this source and its key. Other sign-ins stay intact. Continue?"))) return;
    f("secret").value="";
    box.remove();
  };
  test.onclick=async()=>{
    const payload=()=>JSON.stringify({provider:k,profile:readProfile(box),model:select.value});
    const body=payload();
    test.disabled=true;
    result.className="hint api-result";
    result.textContent=t("正在发送测试消息…","Sending test message…");
    try {
      await apiJson("/api/connection/check",{method:"POST",body});
      if (body!==payload()) return;
      result.textContent=t("已收到模型回复。保存后可在参会条切换。","Model replied. Save to use this source in the model picker.");
      result.classList.add("ok");
    } catch(e){
      if(body!==payload()) return;
      result.textContent=window.RT_T?.(e.message) ?? e.message;
      result.classList.add("bad");
    } finally {test.disabled=false;}
  };
  list.append(box);update();
  if(!row.id) f("name").focus();
}
function readProfiles(k){return [...field(k,"Profiles").children].map(readProfile);}

function createConnections(){
  const t=meetingText;
  $("#connections").innerHTML=providers.map(k=>{
    const {name,base,protocols}=providerSpec[k];
    const modes = k==="gemini"
      ? {cli:t("Gemini CLI（Google 登录或 API Key）","Gemini CLI (Google sign-in or API key)"),
         antigravity:t("Antigravity 本机进程","Antigravity desktop")}
      : {auto:t("自动识别（推荐）","Auto-detect (recommended)"),
         desktop:k==="deepseek" ? t("沿用 Harness 桌面账号","Use Harness desktop account") : t(name+" 桌面版",name+" desktop"),
         local:k==="deepseek" ? t("本机 Harness（环境变量）","Local Harness (environment key)") :
               t("本机 "+name+"（沿用现有登录）","Local "+name+" (existing sign-in)")};
    modes.direct=t("API 直连（仅文本）","Direct API (text only)");
    const choices = map => Object.entries(map).map(([v,label])=>`<option value="${v}">${esc(label)}</option>`).join("");
    return `<div class="provider-settings ${k}-settings" data-provider="${k}" data-no-i18n>
      <label class="set"><span>${esc(name)} ${t("接入方式","connection")}</span><select id="${modeId(k).slice(1)}">${choices(modes)}</select></label>
      <div class="hint" id="${k}ModeHint"></div>
      <div id="${k}Direct" class="api-details" hidden>
        <label class="set"><span>${t("接口协议","API protocol")}</span><select id="${k}ApiProtocol">${choices(protocols)}</select></label>
        <label class="set"><span>${t("API 基础地址","API base URL")}</span><input id="${k}ApiBase" type="url" autocomplete="off" spellcheck="false" maxlength="512" placeholder="${base}"></label>
        <label class="set"><span>${t("模型 ID","Model ID")}</span><input id="${k}ApiModel" type="text" autocomplete="off" spellcheck="false" maxlength="160"></label>
        <label class="set"><span>${t("API 密钥","API key")}</span><input id="${k}ApiKey" type="password" autocomplete="new-password" spellcheck="false" maxlength="1280"></label>
        <label class="local-no-key" id="${k}NoKeyRow" hidden><input id="${k}NoKey" type="checkbox"> ${t("此本机服务无需密钥","This local service requires no key")}</label>
        <div class="hint" id="${k}VaultHint"></div>
        <div class="api-actions">
          <button type="button" class="btn" id="${k}Test">${t("测试连接","Test connection")}</button>
          <button type="button" class="btn ghost" id="${k}Forget" hidden>${t("移除已保存的密钥","Remove saved key")}</button>
        </div>
        <div class="hint api-result" role="status" id="${k}Result"></div>
      </div>
      <div class="profile-section">
        <div id="${k}Profiles"></div>
        <button class="btn ghost add-profile" type="button" id="${k}AddProfile">＋ ${t("添加 API 来源","Add API source")}</button>
        <div class="hint">${t("保留原登录。保存后，点参会条的模型名切换来源。直连仅支持文字。","Keep your sign-in. After saving, click the model name to switch sources. Direct APIs are text only.")}</div>
      </div>
    </div>`;
  }).join("");
  for (const k of providers) {
    field(k,"AddProfile").onclick=()=>addProfile(k);
    const clearResult=()=>{field(k,"Result").textContent="";};
    const reset=()=>{
      field(k,"ApiKey").value="";
      field(k,"NoKey").checked=false;
      clearResult();
      syncConnection(k);
    };
    $(modeId(k)).onchange=reset;
    field(k,"ApiBase").oninput=reset;
    field(k,"ApiProtocol").onchange=clearResult;
    field(k,"ApiModel").oninput=clearResult;
    field(k,"ApiKey").oninput=clearResult;
    field(k,"NoKey").onchange=()=>{
      field(k,"ApiKey").value="";
      clearResult();
      syncConnection(k);
    };
    field(k,"Test").onclick=()=>probeConnection(k);
    field(k,"Forget").onclick=()=>forgetKey(k);
  }
}
function connectionOptions(k){
  const data={base_url:field(k,"ApiBase").value.trim(),model:field(k,"ApiModel").value.trim(),protocol:field(k,"ApiProtocol").value};
  if (field(k,"NoKey").checked) data.keyless=true;
  return data;
}
function syncConnection(k){
  const t=meetingText, mode=$(modeId(k)).value, direct=mode==="direct", s=settingsData.settings;
  const url=field(k,"ApiBase").value.trim().replace(/\/+$/,"");
  const local=/^https?:\/\/(127\.0\.0\.1|localhost|\[::1\])(:\d+)?(\/|$)/i.test(url);
  field(k,"NoKeyRow").hidden=!local;
  if (!local) field(k,"NoKey").checked=false;
  const keyless=field(k,"NoKey").checked;
  const stored=!!s[k+"_has_key"] && url===s[k+"_api"]?.base_url;
  field(k,"Direct").hidden=!direct;
  field(k,"Forget").hidden=!stored || keyless;
  field(k,"ApiKey").disabled=keyless;
  field(k,"ApiKey").placeholder=keyless ? t("免密","No key") :
    stored ? t("留空沿用已保存的密钥","Leave blank to reuse the saved key") : t("输入密钥","Enter API key");
  field(k,"VaultHint").textContent=keyless ? t("仅连接本机回环地址，不发送已保存的密钥。","Loopback only. Saved keys will not be sent.") :
    t("密钥存入 Windows 凭据管理器，按服务商和地址区分。测试会发送一条短消息，可能计费。",
      "Windows Credential Manager saves each key by provider and address. Testing sends a short request and may incur charges.");
  const hints={
    auto:k==="deepseek" ? t("可使用 DEEPSEEK_API_KEY，或在下方授权沿用桌面登录。","Use DEEPSEEK_API_KEY or enable your desktop sign-in below.") :
      k==="claude" ? t("沿用 Claude Code。设置 API 密钥后无需打开桌面版。","Use Claude Code. An API key lets you close the desktop app.") :
      t("使用已有 API 密钥或自定义服务商时，可关闭 Codex 桌面版。","An API key or custom provider works with the Codex desktop app closed."),
    desktop:k==="deepseek" ? t("允许 Harness 使用桌面登录。请打开应用并在应用里登录。","Allow Harness to use your desktop account. Open the app and sign in there.") :
      t("保持桌面应用打开，沿用已有项目和会话。","Keep the app open to use your existing projects and sessions."),
    local:k==="deepseek" ? t("通过已安装的 Harness 调用 DEEPSEEK_API_KEY，无需窗口。","Use DEEPSEEK_API_KEY with the installed Harness. No window required.") :
      t("调用本机命令行及已有登录，保留文件工具，无需桌面窗口。","Use the installed CLI, its sign-in and file tools with the desktop app closed."),
    cli:t("用 Google 账号或 GEMINI_API_KEY 登录本机 CLI。","Use Google sign-in or GEMINI_API_KEY with the local CLI."),
    antigravity:t("打开 Antigravity 并在应用里完成登录。","Open Antigravity and sign in there."),
    direct:t("仅支持文本。选中此席后，会议文字和相关历史会发送到下方地址。请填写基础地址，勿附加完整请求路径。","Text only. This seat sends meeting text and relevant history to the address below. Use a base URL without the request path.")
  };
  field(k,"ModeHint").textContent=hints[mode] || "";
  for (const id of [k,...(k==="gemini"?["antigravity"]:[])]) {
    const hide=direct || s[k+"_backend"]==="direct" || (k==="gemini" && mode!==s.gemini_backend);
    document.querySelectorAll(`#setModels [data-k="${id}"],#setExtra [data-k="${id}"]`).forEach(x=>x.closest("label").hidden=hide);
    if (k==="claude") $("#setBash").closest("label").hidden=hide;
    if (k==="deepseek") $("#setDsLogin").closest("label").hidden=hide || mode!=="auto";
  }
}
async function probeConnection(k){
  const t=meetingText, result=field(k,"Result"), btn=field(k,"Test");
  const options=connectionOptions(k), secret=field(k,"ApiKey").value.trim();
  const revision=settingsData.settings[k+"_revision"] || "";
  btn.disabled=true;
  result.className="hint api-result";
  result.textContent=t("正在发送测试消息…","Sending test message…");
  const same=()=>JSON.stringify(options)===JSON.stringify(connectionOptions(k)) && secret===field(k,"ApiKey").value.trim()
    && $(modeId(k)).value==="direct";
  try {
    await apiJson("/api/connection/check",{method:"POST",body:JSON.stringify({provider:k,options,secret,revision})});
    if (!same()) return;
    result.textContent=t("测试成功，已收到模型回复。点保存后生效。","Model replied. Save to apply these settings.");
    result.classList.add("ok");
  } catch(e) {
    if (!same()) return;
    result.textContent=window.RT_T?.(e.message) ?? e.message;
    result.classList.add("bad");
  } finally { btn.disabled=false; }
}
async function forgetKey(k){
  if (!await ui.confirm(meetingText("移除此地址已保存的密钥？本机工具的登录不受影响。","Remove the saved key for this address? Local sign-ins stay intact."))) return;
  try {
    const s=settingsData.settings;
    const r=await apiJson("/api/settings",{method:"POST",body:JSON.stringify({
      ["forget_"+k+"_key"]:true,[k+"_api"]:s[k+"_api"],[k+"_revision"]:s[k+"_revision"]
    })});
    settingsData.settings=r.settings;
    field(k,"ApiKey").value="";
    syncConnection(k);
    await rebuildAgents();
    field(k,"Result").textContent=meetingText("密钥已移除","Key removed");
  } catch(e){ field(k,"Result").textContent=window.RT_T?.(e.message) ?? e.message; }
}
createConnections();
$("#settings").addEventListener("close",()=>providers.forEach(k=>{
  field(k,"ApiKey").value="";
  field(k,"Profiles").replaceChildren();
}));
function fillSettings(){
  const d = settingsData, s = d.settings;
  $("#setModels").innerHTML = Object.entries(d.options).map(([k, o]) =>
    `<label class="set"><span>${esc(o.label)}</span><select data-k="${esc(k)}">
      <option value="">${k === "codex" ? "跟随 Codex 自己的设置" : "程序默认"}</option>
      ${(s.agents[k]?.model && !o.models.includes(s.agents[k].model) ? [s.agents[k].model] : []).concat(o.models)
          .map(m => `<option ${m === s.agents[k]?.model ? "selected" : ""}>${esc(m)}</option>`).join("")}
    </select></label>`).join("");
  $("#setBash").checked = !!s.agents.claude?.allow_bash;
  $("#setDsLogin").checked = !!s.agents.deepseek?.use_desktop_login;
  // 适配器声明的其他开关（比如 Codex 的“常驻服务”）：按服务端给的说明自动列出来
  const FIXED = new Set(["allow_bash", "use_desktop_login"]);
  $("#setExtra").innerHTML = Object.entries(d.options).flatMap(([k, o]) => Object.entries(o.settings || {})
    .filter(([f]) => !FIXED.has(f))
    .map(([f, label]) => `<label class="set"><span></span><span><input type="checkbox" class="set-extra" data-k="${esc(k)}" data-f="${esc(f)}" ${s.agents[k]?.[f] ? "checked" : ""}> ${esc(label)}</span></label>`)).join("");
  $("#setMode").value = s.default_mode;
  for (const k of providers) {
    const list=field(k,"Profiles");
    list.replaceChildren();
    for (const row of s[k+"_profiles"]||[]) addProfile(k,row);
    list.dataset.initial=JSON.stringify(readProfiles(k));
    const config=s[k+"_api"] || {};
    $(modeId(k)).value=s[k+"_backend"] || defaultMode(k);
    field(k,"ApiBase").value=config.base_url || providerSpec[k].base;
    field(k,"ApiModel").value=config.model || "";
    field(k,"ApiProtocol").value=config.protocol || Object.keys(providerSpec[k].protocols)[0];
    field(k,"ApiKey").value="";
    field(k,"NoKey").checked=!!config.keyless;
    field(k,"Result").textContent="";
    syncConnection(k);
  }
  $("#setTimeout").value = s.timeout;
  $("#setBrowser").value = s.browser;
  const win = $("#setBrowser").querySelector('option[value="window"]');
  win.disabled = !s.window_available;
  win.textContent = s.window_available ? "独立桌面窗口（推荐）" : "独立桌面窗口（需要先安装 pywebview）";
  $("#setAutoExit").checked = s.auto_exit;
  $("#setPort").value = s.port;
  $("#setTheme").value = themeMode();
  $("#setFont").value = String(pref.get("font", 15));
  $("#setWidth").value = pref.get("width", "normal");
  $("#setView").value = pref.get("view", "stream");
  $("#setLang").value = s.language || "zh";
  $("#setMsg").textContent = "";
}
$$(".set-nav button").forEach(b => b.onclick = () => {
  $$(".set-nav button").forEach(x => x.classList.toggle("on", x === b));
  $$(".set-page").forEach(p => p.hidden = p.dataset.page !== b.dataset.page);
  if (b.dataset.page === "addai") loadPlugins();
});
// ---------- 设置 → 接入新 AI：插件加载情况 + 接入指南（docs\接入新AI.md） ----------
let guideLoaded = false;
async function loadPlugins(){
  try {
    const r = await apiJson("/api/plugins");
    const rows = r.loaded.map(p => `<div class="acct-row"><span class="acct-icon" style="background:${esc(colors[p.key] || "#888")}"></span>
      <span class="acct-name">${esc(p.label)}</span><span class="acct-state ok">已加载</span>
      <span class="acct-note" title="${esc(p.file)}">${esc(p.file)} · ${p.kind === "json" ? "命令行插件" : "Python 插件"}</span></div>`)
      .concat(r.errors.map(p => `<div class="acct-row"><span class="acct-icon" style="background:var(--danger)"></span>
      <span class="acct-name">${esc(p.file)}</span><span class="acct-state bad">没加载</span>
      <span class="acct-note" title="${esc(p.error)}">${esc(p.error)}</span></div>`));
    $("#pluginList").innerHTML = (rows.join("") || `<div class="hint">插件文件夹里还没有插件。</div>`) +
      `<div class="hint">插件文件夹：<code data-no-i18n>${esc(r.dir)}</code>（加好或改了插件，要重启圆桌才生效）</div>`;
  } catch (e) { $("#pluginList").innerHTML = `<div class="hint">读取失败：${esc(e.message)}</div>`; }
  if (guideLoaded) return;
  try {
    const g = await apiJson("/api/guide/add-ai");
    $("#addAiGuideBody").innerHTML = g.text ? md(g.text) : `<div class="hint">${esc(g.error || "没有指南")}</div>`;
    guideLoaded = !!g.text;
  } catch (e) { $("#addAiGuideBody").innerHTML = `<div class="hint">读取失败：${esc(e.message)}</div>`; }
}
async function openPluginFolder(what){
  try { await apiJson("/api/plugins/open", {method: "POST", body: JSON.stringify({what})}); }
  catch (e) { ui.alert(e.message); }
}
$("#pluginOpen").onclick = () => openPluginFolder("plugins");
$("#pluginExamples").onclick = () => openPluginFolder("examples");
$("#pluginRefresh").onclick = () => loadPlugins();
// 外观项只存在本机，改了马上生效
$("#setTheme").onchange = e => applyTheme(e.target.value);
$("#setFont").onchange = e => applyFont(+e.target.value);
$("#setWidth").onchange = e => applyWidth(e.target.value);
$("#setView").onchange = e => applyView(e.target.value);
$("#setLang").onchange = async e => {
  try {
    await apiJson("/api/settings", {method: "POST", body: JSON.stringify({language: e.target.value})});
    location.reload();
  } catch (err) { ui.alert(err.message); }
};
$("#settingsBtn").onclick = async () => {
  if (!await loadSettings()) return ui.alert("读取设置失败，请稍后再试");
  fillSettings();
  $("#settings").showModal();
  loadAccounts();
};
// 在设置页的输入框里按回车 = 点“保存”（以前回车会触发“关闭”，改了的值就丢了）
$("#setClose").onclick = () => $("#settings").close("cancel");
$("#setForm").addEventListener("submit", e => { e.preventDefault(); if (!$("#setSave").disabled) $("#setSave").click(); });
$("#setForm").addEventListener("keydown", e => {
  if (e.key === "Enter" && e.target.matches("input:not([type=checkbox]):not([type=radio])")) { e.preventDefault(); if (!$("#setSave").disabled) $("#setSave").click(); }
});
$("#setSave").onclick = async () => {
  // 只发改动过的项：config.json 里手动写的值（页面上没有的模型等）没动就原样保留，不会因为校验不过而存不了别的项
  const before = settingsData.settings, agentsBody = {};
  document.querySelectorAll("#setModels select").forEach(sel => {
    if (sel.value !== (before.agents[sel.dataset.k]?.model || "")) agentsBody[sel.dataset.k] = {model: sel.value};
  });
  if ($("#setDsLogin").checked !== !!before.agents.deepseek?.use_desktop_login)
    agentsBody.deepseek = Object.assign(agentsBody.deepseek || {}, {use_desktop_login: $("#setDsLogin").checked});
  if ($("#setBash").checked !== !!before.agents.claude?.allow_bash)
    agentsBody.claude = Object.assign(agentsBody.claude || {}, {allow_bash: $("#setBash").checked});
  document.querySelectorAll("#setExtra .set-extra").forEach(cb => {
    if (cb.checked !== !!before.agents[cb.dataset.k]?.[cb.dataset.f])
      agentsBody[cb.dataset.k] = Object.assign(agentsBody[cb.dataset.k] || {}, {[cb.dataset.f]: cb.checked});
  });
  const all = {default_mode: $("#setMode").value, timeout: $("#setTimeout").valueAsNumber, port: +$("#setPort").value,
               browser: $("#setBrowser").value, auto_exit: $("#setAutoExit").checked};
  const body = Object.fromEntries(Object.entries(all).filter(([k, v]) => v !== before[k]));
  const changedConnections=[], changedProfiles=[];
  for (const k of providers) {
    const rows=readProfiles(k);
    if (field(k,"Profiles").dataset.initial!==JSON.stringify(rows)) {
      body[k+"_profiles"]=rows;
      body[k+"_profiles_revision"]=before[k+"_profiles_revision"];
      changedProfiles.push(k);
    }
    const connection=$(modeId(k)).value, previous=before[k+"_backend"] || defaultMode(k);
    if (connection!==previous) body[k+"_backend"]=connection;
    if (connection==="direct") {
      const config=connectionOptions(k), saved=before[k+"_api"] || {}, secret=field(k,"ApiKey").value.trim();
      if (connection!==previous || secret || ["base_url","model","protocol","keyless"].some(f=>config[f]!==saved[f]))
        body[k+"_api"]=config;
      if (secret) body[k+"_key"]=secret;
    }
    if (connection==="direct" || previous==="direct" || (k==="gemini" && connection!==previous)) {
      delete agentsBody[k];
      if (k==="gemini") delete agentsBody.antigravity;
    }
    if (body[k+"_backend"] || body[k+"_api"] || body[k+"_key"]) {
      changedConnections.push(k);
      body[k+"_revision"]=before[k+"_revision"] || "";
    }
  }
  if (Object.keys(agentsBody).length) body.agents = agentsBody;
  $("#setSave").disabled = true;
  try {
    const r = await apiJson("/api/settings", {method:"POST", body: JSON.stringify(body)});
    settingsData.settings = r.settings;
    // 改了默认模型：清掉本页记住的选择，按新的默认显示
    const changed = Object.keys(r.settings.agents).filter(k => r.settings.agents[k].model !== before.agents[k]?.model);
    if (changedConnections.length || changedProfiles.length){
      changed.push(...changedConnections);
      for (const k of providers) field(k,"ApiKey").value="";
      if (await loadSettings()) fillSettings();
      loadAccounts();
    }
    if (changed.length || changedProfiles.length) {
      for (const k of changed) {
        delete windowPicker.modelSources[k];
        delete windowPicker.models[k];
      }
      if (changed.length) persistPicker(changed);
      await rebuildAgents();
    }
    if (r.settings.default_mode !== before.default_mode) setMode(r.settings.default_mode);
    $("#setMsg").textContent = "已保存" + (r.restart.includes("port") ? "。端口要关掉圆桌再打开才生效。" : "")
      + (r.restart.includes("gemini_backend") ? "。Gemini 的接法要退出圆桌（托盘 → 退出）再打开才生效。" : "");
  } catch (err) {
    $("#setMsg").textContent = "保存失败：" + err.message;
  } finally { $("#setSave").disabled = false; }
};

// ---------- 网页在线心跳：桌面图标启动时，所有网页关掉后服务自动退出 ----------
const PAGE_ID = (crypto.randomUUID ? crypto.randomUUID() : String(Math.random()).slice(2) + Date.now()).replace(/[^0-9a-zA-Z_-]/g, "");
function ping(bye){
  return api("/api/ping", {method:"POST", body: JSON.stringify(bye ? {page: PAGE_ID, bye: true} : {page: PAGE_ID}), keepalive: !!bye})
    .catch(() => {});
}
ping(); setInterval(ping, 20000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) ping(); });
addEventListener("pagehide", () => ping(true));
addEventListener("pageshow", e => { if (e.persisted) ping(); });

// ---------- 启动 ----------
applyTheme(); applyFont(); applyWidth(); applyView(); syncPerm();
if (pref.get("insp", false) && !matchMedia("(max-width: 1199px)").matches) openInspector(pref.get("inspTab", "toc"));   // 窄窗口里抽屉会盖住内容，不自动打开
setMode("direct"); loadFiles();
const initialAgents = loadAgents();
initialAgents.then(loadUsage);
const initialMode = loadSettings().then(d => { if (!pollVersion && d?.settings?.default_mode) setMode(d.settings.default_mode); });
const initialComposerReady = Promise.allSettled([initialAgents, initialMode]);
// 刷新或重开后回到上次打开的对话
async function restoreConversation(){
  const jobs = await loadJobs();
  if (!jobs || pollVersion) return;
  let c = null; try { c = localStorage.getItem("cur"); } catch(e){}
  if (c && jobs[c]) openJob(c); else newConversation();
}
$("#retryJobs").onclick = restoreConversation;
restoreConversation();

// ---------- 更新（设置 → 启动与服务） ----------
async function loadVersion(){
  try { const v = await apiJson("/api/version"); $("#verCur").textContent = v.version; } catch(e){}
}
loadVersion();
async function runLocalUpdate(){
  const ok = await ui.confirm("选一个新的圆桌安装包（.zip）来更新？" +
    "圆桌会先关掉，更新完自动重新打开。聊天记录、文件和设置都不会动，更新前会自动备份。", {title: "更新圆桌", ok: "更新"});
  if (!ok) return;
  try {
    const r = await apiJson("/api/update/run", {method: "POST", body: JSON.stringify({how: "zip"})});
    if (r.cancelled) return;
    ui.toast(r.note || "更新已开始", "ok", 8000);
  } catch (err) { ui.alert("没法更新：" + err.message); }
}
$("#updZip").addEventListener("click", runLocalUpdate);

document.addEventListener("change", async e => {
  const sel = e.target.closest && e.target.closest("select.role");
  if (!sel) return;
  const k = sel.dataset.k;
  if (sel.value === "__custom") {
    const v = await ui.prompt("这一家在协作里扮演什么角色？（比如“只挑安全问题”）", roles[k] || "", {title: "自定义角色", ok: "确定"});
    if (v && v.trim()) roles[k] = v.trim().slice(0, 200);
    sel.innerHTML = roleOptions(roles[k] || "");
  } else if (sel.value) roles[k] = sel.value; else delete roles[k];
  saveRoles();
  if (typeof chipLabels === "function") chipLabels();
});

// ---------- 工作流模板 ----------
let templates = [];
async function loadTemplates(){ try { templates = (await apiJson("/api/templates")).templates || []; } catch(e){ templates = []; } }
function currentTemplate(name){
  const targets = selected(), ch = models();
  return {name, mode, ...meetingOptions(), targets, sources:selectedSources(targets), lead: $("#lead").value, rounds: selectedRounds(), write: mode !== "debate" && $("#write").checked,
          roles: Object.fromEntries(targets.filter(k => roles[k]).map(k => [k, roles[k]])),
          models: Object.fromEntries(targets.filter(k => ch[k]).map(k => [k, ch[k]]))};
}
function renderTplMenu(){
  $("#tplMenu").innerHTML = (templates.length
    ? templates.map((t, i) => `<button type="button" data-tpl="${i}" title="${esc(MODE_SHORT[t.mode] || t.mode)} · ${esc((t.targets || []).map(k => SHORT[k] || k).join("、"))}">▸ ${esc(t.name)}</button>`).join("") +
      `<hr style="border:0;border-top:1px solid var(--border-subtle);margin:4px 0">`
    : `<div class="hint" style="padding:6px 10px">还没有模板</div>`) +
    `<button type="button" data-act="save">保存当前设置为模板…</button>` +
    (templates.length ? `<button type="button" data-act="export">导出全部模板</button><button type="button" data-act="del">删除一个模板…</button>` : "") +
    `<button type="button" data-act="import">导入模板文件…</button>`;
}
$("#tplBtn").addEventListener("click", async e => {
  e.stopPropagation();
  const m = $("#tplMenu"), open = m.hidden;
  closeMenus();
  if (!open) return;
  await loadTemplates(); renderTplMenu(); m.hidden = false;
});
function applyWorkflowSettings(t){
  $("#strategy").value = t.strategy || "balanced";
  $("#blind").checked = !!t.blind;
  $("#verify").disabled = false;
  $("#verify").checked = !!t.verify;
  $("#approvePlan").checked = t.approve_plan !== false;
  $("#budget").value = t.budget_minutes || 0;
  setMode(t.mode || "direct");
  if (t.rounds) $("#rounds").value = t.rounds;
  if (typeof t.write === "boolean") {
    $("#write").checked = mode !== "debate" && t.write;
    syncPerm();
  }
  roles = Object.assign({}, t.roles || {}); saveRoles();
  document.querySelectorAll("select.role").forEach(sel => { sel.innerHTML = roleOptions(roles[sel.dataset.k] || ""); });
  if (t.models && Object.keys(t.models).length) {
    Object.assign(windowPicker.models,t.models);
    const picked=windowPicker.modelSources;
    for (const key of Object.keys(t.models)) {
      const group=agentCatalog.find(a=>a.key===key)?.sources?.find(g=>g.source===(t.sources?.[key]||"") && g.models.includes(t.models[key]));
      if (group) picked[key]={source:group.source, revision:group.revision};
      else if (t.sources?.[key]) picked[key]={source:t.sources[key],revision:""};
      else delete picked[key];
    }
    persistPicker(Object.keys(t.models));
    loadAgents({agents:agentCatalog, workspace:WS});
  }
  document.querySelectorAll("#targets input[type=checkbox]").forEach(cb => { if (!cb.disabled) {
    const seat=agents.find(a=>a.key===cb.value);
    cb.checked = (t.targets || []).includes(cb.value) && !seat?.stale && !seat?.text_only && !seat?.source;
  } });
  syncLead();
  if (t.lead && selected().includes(t.lead)) $("#lead").value = t.lead;
}
$("#tplMenu").addEventListener("click", async e => {
  const b = e.target.closest("button");
  if (!b) return;
  closeMenus();
  if (b.dataset.tpl) {
    const template = templates[+b.dataset.tpl];
    applyWorkflowSettings(template);
    return ui.toast(`已套用模板「${template.name}」`, "ok", 2500);
  }
  const act = b.dataset.act;
  try {
    if (act === "save") {
      const name = await ui.prompt("给这个模板起个名字（同名会覆盖）", "", {title: "保存为模板", ok: "保存"});
      if (!name || !name.trim()) return;
      templates = (await apiJson("/api/templates", {method: "POST", body: JSON.stringify({template: currentTemplate(name.trim())})})).templates;
      ui.toast(`已保存模板「${name.trim()}」`, "ok", 2500);
    } else if (act === "export") {
      const r = await apiJson("/api/templates/export", {method: "POST", body: "{}"});
      ui.toast(`已导出 ${r.count} 个模板：${r.path}`, "ok", 8000);
      if (typeof fileAction === "function") fileAction(r.path, "reveal");
    } else if (act === "del") {
      const name = await ui.prompt("要删除哪个模板？输入它的名字：\n" + templates.map(t => "· " + t.name).join("\n"), "", {title: "删除模板", ok: "删除"});
      if (!name) return;
      templates = (await apiJson("/api/templates/delete", {method: "POST", body: JSON.stringify({name: name.trim()})})).templates;
    } else if (act === "import") {
      $("#tplFile").click();
    }
  } catch (err) { ui.alert(err.message); }
});
$("#tplFile").addEventListener("change", async e => {
  const f = e.target.files[0]; e.target.value = "";
  if (!f) return;
  try {
    const text = await f.text();
    const r = await apiJson("/api/templates/import", {method: "POST", body: JSON.stringify({data: text})});
    templates = r.templates; ui.toast(`导入了 ${r.count} 个模板`, "ok", 3000);
  } catch (err) { ui.alert("导入失败：" + err.message); }
});

// ---------- 项目共享记忆 ----------
$("#memBtn").addEventListener("click", async () => {
  $("#memMsg").textContent = "";
  // 只有“还没有这个文件（新建）”或“完整读到”时才能保存；读不了或太长没显示全时保存会把原文整份覆盖掉
  let canSave = false;
  try {
    const r = await apiJson("/api/memory");
    $("#memText").value = r.text || "";
    if (r.readable === false) $("#memMsg").textContent = `${r.error || "读取失败"}（为免覆盖原文件，暂不能保存）：${r.path}`;
    else if (r.truncated) $("#memMsg").textContent = `文件太长，只显示了前 20 万字（为免覆盖，暂不能在这里保存，请直接打开文件编辑）：${r.path}`;
    else { canSave = true; $("#memMsg").textContent = r.path; }
  } catch (err) { $("#memText").value = ""; $("#memMsg").textContent = "读取失败：" + err.message + "（为免覆盖原文件，暂不能保存）"; }
  $("#memSave").disabled = !canSave;
  $("#memDlg").showModal();
});
$("#memSave").addEventListener("click", async () => {
  if ($("#memSave").disabled) return;
  try {
    await apiJson("/api/memory", {method: "POST", body: JSON.stringify({text: $("#memText").value})});
    $("#memMsg").textContent = "已保存，下一次发任务起四家都会带上";
  } catch (err) { $("#memMsg").textContent = "保存失败：" + err.message; }
});

// ---------- 分工任务看板：每份分工一张卡片；失败的卡片可以改派给另一家（同一张卡只能被领一次） ----------
const CARD_STATES = {doing: ["进行中", "run"], done: ["完成", "ok"], failed: ["失败", "bad"], stopped: ["已中断", "muted"]};
const pendingSummaryRetries = new Set();
function renderTieDecision(job){
  const panel = $("#tieDecision"), decision = job.tie_decision;
  if (!decision) {
    panel.hidden = true;
    panel.replaceChildren();
    tieView = "";
    return;
  }
  const view = JSON.stringify([job.id, job.state, decision]);
  if (tieView === view) return;
  const scroller = feedScroller(), nearEnd = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 80;
  tieView = view;
  panel.dataset.decision = decision.decision_id || "";
  panel.hidden = false;
  const canChoose = job.state === "needs_input" && ["paused", "waiting"].includes(decision.status) && !!decision.decision_id;
  const names = {waiting:"平票待选", paused:"已暂缓选稿", selected:"已选定执行稿", resolved:"已选定执行稿", revising:"稿件修订中", choices_pending:"已选稿，执行项待定"};
  const interrupted = ["cancelled", "interrupted", "error"].includes(job.state) && ["checking", "revising"].includes(decision.status);
  const heading = interrupted ? "平票处理已停止" : (names[decision.status] || "平票核验");
  const representatives = decision.representatives || [], candidates = decision.candidates || [];
  const original = (draft, archived) => `<details class="tie-original"><summary>${archived ? "等价存档稿" : "查看原稿"} <code>${esc(draft.ref)}</code></summary>` +
    `<pre>${esc(draft.text)}</pre><small>SHA-256 <code>${esc(draft.hash)}</code></small></details>`;
  const choices = representatives.map(ref => {
    const draft = candidates.find(item => item.ref === ref);
    if (!draft) return "";
    const group = (decision.groups || []).find(items => items.includes(ref)) || [ref];
    const archived = candidates.filter(item => item.ref !== ref && group.includes(item.ref));
    return `<article class="tie-choice"><h4><code>${esc(ref)}</code></h4>` +
      `<div class="hint">认可 ${esc(draft.approvals)} 票 · 首选 ${esc(draft.preferred)} 票</div>` +
      original(draft, false) + archived.map(item =>
        `<div class="tie-archived">${original(item, true)}<small>认可 ${esc(item.approvals)} 票 · 首选 ${esc(item.preferred)} 票</small></div>`).join("") +
      (canChoose ? `<button class="btn" type="button" data-tie="select" data-ref="${esc(ref)}">原样执行 <code>${esc(ref)}</code></button>` : "") + "</article>";
  }).join("");
  const comparison = Object.entries(decision.comparison || {});
  const table = comparison.length ? '<div class="tie-table"><table><caption>执行后果对照</caption><thead><tr><th scope="col">核验维度</th>' +
    representatives.map(ref => `<th scope="col"><code>${esc(ref)}</code></th>`).join("") + '</tr></thead><tbody>' +
    comparison.map(([dimension, values]) => `<tr><th scope="row">${esc(dimension)}</th>` +
      representatives.map(ref => values[ref] && values[ref] !== "原文及现有资料未写明"
        ? `<td data-no-i18n>${esc(values[ref])}</td>` : "<td>原文及现有资料未写明</td>").join("") +
      "</tr>").join("") + "</tbody></table></div>" : "";
  const reasons = Object.entries(decision.preferred_reasons || {}).map(([seat, reason]) =>
    `<dt>${esc(SHORT[seat] || seat)}</dt><dd data-no-i18n>${esc(reason)}</dd>`).join("");
  const scopes = {task:"仅本次任务", conversation:"本对话后续平票", workspace:"本工作区后续平票"};
  panel.innerHTML = `<h3 id="tieTitle">${esc(heading)} · ${esc(decision.reason_label)}</h3>` +
    (decision.selected ? `<p>本次执行稿 <code>${esc(decision.selected)}</code></p>` : "") +
    (decision.selection_note ? `<p>${esc(scopes[decision.selection_scope] || scopes.task)} · <span data-no-i18n>${esc(decision.selection_note)}</span></p>` : "") +
    '<p>入围稿均已获全体原样认可，均可执行。选择默认仅对当前任务生效。</p>' +
    table + (decision.evidence ? `<details open><summary>核验记录与引证</summary><pre>${esc(decision.evidence)}</pre></details>` : "") +
    (reasons ? `<details><summary>各席首选理由</summary><dl>${reasons}</dl></details>` : "") +
    (decision.sorting ? `<details><summary>代表稿排序依据</summary><pre>${esc(decision.sorting)}</pre></details>` : "") +
    (canChoose ? '<div class="tie-actions"><label>选稿准则或修订要求<textarea class="tie-constraints" rows="2"></textarea></label>' +
      '<label>选稿适用范围<select class="tie-scope">' + Object.entries(scopes).map(([id, label]) =>
        `<option value="${id}">${label}</option>`).join("") + '</select></label></div>' : "") +
    '<div class="tie-choices">' + choices + '</div>' +
    (canChoose ? '<div class="tie-actions">' +
      (decision.status === "paused" ? "" : '<button class="btn" type="button" data-tie="pause">暂不执行</button>') +
      '<button class="btn" type="button" data-tie="revise">退回修订并重新核验新稿</button></div>' : "");
  if (nearEnd && canChoose) panel.scrollIntoView({block:"start"});
}
$("#tieDecision").addEventListener("click", async e => {
  const button = e.target.closest("button[data-tie]");
  if (!button || button.disabled) return;
  const panel = $("#tieDecision"), id = cur, version = pollVersion;
  const field = panel.querySelector(".tie-constraints"), action = button.dataset.tie;
  const payload = {action, decision_id:panel.dataset.decision};
  if (action === "select") {
    payload.ref = button.dataset.ref;
    payload.scope = panel.querySelector(".tie-scope").value;
    payload.constraints = field.value.trim();
    if (payload.scope !== "task" && !payload.constraints) {
      field.focus(); ui.alert("请为后续选稿填写适用的条件或准则"); return;
    }
  }
  if (action === "revise") {
    payload.constraints = field.value.trim();
    if (!payload.constraints) { field.focus(); ui.alert("请填写澄清点、新偏好或约束"); return; }
  }
  const buttons = [...panel.querySelectorAll("button[data-tie]")];
  buttons.forEach(b => { b.disabled = true; });
  try {
    await apiJson(`/api/job/${id}/resolve-tie`, {method:"POST", body:JSON.stringify(payload)});
    if (cur === id && pollVersion === version) openJob(id);
  } catch (err) {
    if (cur !== id || pollVersion !== version) return;
    buttons.forEach(b => { b.disabled = false; });
    ui.alert(err.message);
    if (err.status === 409) poll();
  }
});

function renderBoard(job){
  const box = $("#taskBoard");
  const cards = (job.mode === "collab" && job.board || []).filter(c => c.turn === job.turns);
  if (!cards.length) { box.hidden = true; box.innerHTML = ""; return; }
  box.hidden = false;
  const idle = job.state !== "running";
  let summary = "";
  if (job.summary_pending) {
    const busy = pendingSummaryRetries.has(`${job.id}/${job.turns}`);
    const retry = idle ? `<span class="tb-move"><button type="button" class="ab-retry" data-summary-job="${esc(job.id)}" data-turn="${job.turns}" ${busy ? "disabled" : ""}>${busy ? "重试中…" : "只重试汇总"}</button></span>` : "";
    summary = `<div class="tb-card${idle ? " warn" : ""}"><div class="tb-task">${idle ? "任务已完成，汇总待补" : "任务已完成，主持人正在汇总"}</div>${retry}</div>`;
  }
  box.innerHTML = `<div class="tb-hd">任务看板</div>` + summary + cards.map(c => {
    let [label, cls] = CARD_STATES[c.state] || [c.state, "muted"];
    // 回复了但文件还没交付到位：主标签直接写还差哪一步，不显示绿色“完成”
    if (c.state === "done" && c.saved === "dir") [label, cls] = [c.commit_succeeded ? "已提交 · 交回待核实" : "已回复 · 文件待保存", "warn"];
    else if (c.state === "done" && c.merged === false) [label, cls] = ["已回复 · 待合并", "warn"];
    else if (c.state === "done" && c.merge_unverified) [label, cls] = ["已回复 · 合并待核实", "warn"];
    else if (c.state === "done" && c.merge_pending) [label, cls] = ["已回复 · 待汇总", "warn"];
    else if (c.state === "done" && c.host_recovery) [label, cls] = ["主持人交付待核实", "warn"];
    else if (c.state === "failed" && (c.saved === "branch" || c.saved === "dir")) [label, cls] = ["失败 · 留有半成品", "bad"];
    const owner = c.owner || c.agent;
    const ownerName = SHORT[owner] || labels[owner] || owner;
    const moved = owner !== c.agent ? `（原来是 ${esc(SHORT[c.agent] || c.agent)}）` : "";
    // 独立 worktree 的卡：如实写成果在哪（分支 / 没提交成功时留着的目录 / 没有文件改动），合没合进汇总分支
    const iso = c.iso || (c.dirs || []).some(d => /[\\/](?:\.roundtable[\\/]worktrees[\\/]|worktrees[\\/][0-9a-f]{32}[\\/]t\d+[\\/])/.test(d));
    const code = v => `<code data-no-i18n>${esc(v)}</code>`;
    const where = c.saved === "dir" ? `最新文件在目录 ${code(c.saved_where)}${c.saved_error ? `（${esc(c.saved_error)}）` : ""}`
      : c.saved === "none" ? (c.extra_dir ? "分支没有新增改动" : c.state === "failed" ? "没有留下文件改动" : "已回复 · 无文件改动")
      : (c.saved === "branch" || c.branch) ? `${c.state === "failed" ? "失败前的改动" : "成果"}在分支 ${code(c.saved_where || c.branch)}` +
        (c.commit ? `（交回的提交 ${code(c.commit.slice(0, 8))}）` : "") +
        (c.merged === true ? `，已合进汇总分支${c.merged_commit ? `（汇总提交 ${code(c.merged_commit.slice(0, 8))}）` : ""}`
          : c.merge_unverified ? `，${esc(c.merge_conflict || "已执行合并，结果待核实")}`
          : c.merged === false ? `，没能自动合进汇总分支（${esc(c.merge_conflict || "原因未知")}）`
          : c.merge_pending ? `，待汇总（${esc(c.merge_conflict || "")}）`
          : c.state === "failed" ? "，未安排单独合并"
          : c.state === "done" ? "，合并结果待核实" : "")
      : "";
    // 源码进了分支、分支外的文件（比如生成的报告）留在目录：两处都写
    let extra = "";
    if (c.cleanup_path && c.cleanup_detail) {
      extra = (where ? "；" : "") + code(c.cleanup_path) + "（" + esc(c.cleanup_detail) + "）";
    } else if (c.extra_dir) {
      const state = {exists:"路径存在", missing:"未找到该路径", inaccessible:"暂时无法访问"}[c.cleanup_path_state] || "目录待核实";
      extra = (where ? "；" : "") + (c.extra_unverified
        ? `收尾时${state}：${code(c.extra_dir)}${c.cleanup_error ? `（${esc(c.cleanup_error)}）` : ""}`
        : `分支外的文件（${esc(c.extra_files || "")}）在目录 ${code(c.extra_dir)}`);
    }
    const failedMerge = c.merge_not_scheduled ? "；未安排单独合并" +
      (c.observed_commit && c.included_in ? `；提交 ${code(c.observed_commit)} 已包含在汇总版本 ${code(c.included_in)} 中` : "") : "";
    let host = c.host_recovery ? `<div class="tb-files">${esc(c.host_recovery)}</div>` : "";
    if (c.host_cleanup_path && c.host_cleanup_detail) {
      host += `<div class="tb-files">主持人目录 ${code(c.host_cleanup_path)}（${esc(c.host_cleanup_detail)}）</div>`;
    }
    const saved = (iso && (where || extra) ? `<div class="tb-files">${where}${extra}${failedMerge}</div>` : "") + host;
    // 独立 worktree 的卡暂时不能改派（接手后的改动还不能可靠地合进汇总分支）；普通分工照常改派
    const pick = saved + (iso && idle && c.state === "failed" ? `<div class="tb-files">独立 worktree 分工的卡暂时不能改派</div>` : "") + (!iso && idle && c.state === "failed"
      ? `<span class="tb-move"><select data-card="${c.id}">${agents.filter(a => a.ok).sort((x, y) => (x.key === owner) - (y.key === owner)).map(a => `<option value="${esc(a.key)}">${esc(SHORT[a.key] || a.label)}${a.key === owner ? "（当前负责人）" : ""}</option>`).join("")}</select><button type="button" class="ab-retry" data-card="${c.id}">改派</button></span>` : "");
    return `<div class="tb-card ${cls}"><div class="tb-top"><span class="dot" style="background:${colors[owner] || "#999"}"></span><b>${esc(ownerName)}</b>${moved}<span class="tb-state">${esc(label)}</span></div>` +
      `<div class="tb-task" title="${esc(c.task)}">${esc(c.task)}</div>` +
      (c.files && c.files.length ? `<div class="tb-files">${c.files.map(f => `<code>${esc(f)}</code>`).join(" ")}</div>` : "") + pick + `</div>`;
  }).join("");
}
$("#taskBoard").addEventListener("click", async e => {
  const summary = e.target.closest("button[data-summary-job]");
  if (summary) {
    const id = summary.dataset.summaryJob, turn = Number(summary.dataset.turn), key = `${id}/${turn}`;
    if (id !== cur || turn !== activeTurns || pendingSummaryRetries.has(key)) return;
    pendingSummaryRetries.add(key);
    summary.disabled = true; summary.textContent = "重试中…";
    try {
      await apiJson(`/api/job/${id}/retry-summary`, {method:"POST", body:JSON.stringify({turn})});
    } catch (err) {
      if (id === cur && turn === activeTurns) ui.alert("没法重试：" + err.message);
    } finally {
      pendingSummaryRetries.delete(key);
      if (id === cur && turn === activeTurns) openJob(id, turn);
      loadJobs();
    }
    return;
  }
  const b = e.target.closest("button[data-card]");
  if (!b || !cur) return;
  const sel = $("#taskBoard").querySelector(`select[data-card="${b.dataset.card}"]`);
  b.disabled = true; b.textContent = "改派中…";
  try {
    await apiJson(`/api/job/${cur}/reassign`, {method: "POST", body: JSON.stringify({card: +b.dataset.card, agent: sel.value})});
    openJob(cur); loadJobs();
  } catch (err) { b.disabled = false; b.textContent = "改派"; ui.alert("没法改派：" + err.message); }
});
