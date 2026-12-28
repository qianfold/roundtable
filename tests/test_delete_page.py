"""共享目录中，普通 Windows 桌面运行：
python -B tests/test_delete_page.py --headless
手动模式省略 --headless，在前台标签打开打印的地址。可用 --browser 指定 Chrome/Edge。
ROUNDTABLE_ROOT 指定待测检出目录，默认使用共享目录的上级目录。
夹具读取正式页面（index.html + static/ 下的脚本、样式和离线依赖），离线 CSP 禁用任何外部资源。
受限 Windows 宿主中，默认命令遇到 GPU 进程启动失败时，离线夹具使用：
python -B tests/test_delete_page.py --headless --browser-arg=--no-sandbox --browser-arg=--disable-software-rasterizer
退出码 0 表示全部通过，1 表示断言失败，2 表示环境、超时或夹具错误。
"""
import argparse
import json
import os
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
from urllib.parse import urlsplit


ROOT = Path(os.environ.get("ROUNDTABLE_ROOT") or Path(__file__).resolve().parents[1]).resolve()
sys.path.append(str(Path(__file__).resolve().parents[1]))  # 本检出根目录（sandbox_tmp 在这里）
import sandbox_tmp  # noqa: E402,F401  （Windows 沙箱下让 tempfile 建的临时目录可写）
sys.path.insert(0, str(ROOT))
PAGE = ROOT / "static" / "index.html"
CASES = ["cancel", "success", "missing", "conflict", "storage", "plain500", "legacy_missing",
         "rejected_with_error", "offline", "other_success", "other_storage", "other_missing", "double",
         "rename_invalid", "rename_missing", "pin_invalid", "pin_missing", "rename_double",
         "pin_double", "stop_legacy_missing", "stop_missing", "stop_success", "stop_error",
         "stop_offline", "legacy_present", "double_error", "legacy_list_offline", "poll_missing",
         "list_retry", "sidebar_cross_click", "models_default", "models_alias", "models_custom", "models_empty",
         "send_upload", "send_upload_failed", "send_edit", "send_switch", "send_new",
         "send_path", "send_path_failed", "send_path_alias", "send_path_again", "send_switch_back",
         "send_path_removed", "send_upload_removed", "custom_rounds", "decision_resume_en",
         "ui_layout_overflow", "ui_markdown", "ui_verdict_steps", "ui_failed_worktree", "ui_card_summary", "ui_compare_views", "ui_dialogs", "ui_inline_rename",
         "ui_answer_timeout", "ui_dialog_queue", "ui_dialog_focus", "ui_drawer_left", "ui_drawer_right", "ui_title_en",
         "ui_column_scroll", "ui_member_notices", "ui_legacy_card_owner", "ui_muted_contrast", "ui_composer_fit", "ui_login", "ui_file_chips", "ui_chip_scope",
         "ui_interrupted_agent_clock", "ui_quota_review", "ui_quota_review_en", "ui_isolation_baseline_accept", "ui_isolation_baseline_cancel",
         "ui_tie_select", "ui_tie_pause", "ui_tie_revise", "ui_tie_resolved",
         "ui_flow_settings", "ui_resume_author", "ui_resume_options", "ui_evidence_en",
         "ui_codex_api", "ui_codex_api_en", "ui_plugin_guide_en", "ui_workflow_messages_en",
         "ui_all_connections", "ui_all_connections_en", "ui_sources", "ui_sources_en", "ui_provider_messages_en"]
BOOT = r"""
<script>
const fixture = (() => {
  const scenario = location.search.slice(1);
  const workflowCase = ["custom_rounds","decision_resume_en"].includes(scenario);
  const baselineCase = scenario.startsWith("ui_isolation_baseline_");
  const baseline = {repo:"C:/fixture/repo", head:"0123456789abcdef".repeat(2)+"01234567", changes:[" M 草稿.txt"], count:1};
  const largeRounds = "9007199254740993";
  const decisionQuestion = "选择哪个方案？保留原文：完成。";
  const job = {id:"abc", title:"synthetic", mode:"direct",
               state:scenario.startsWith("stop_") || scenario==="poll_missing" ? "running" : "done", turns:1, created:1};
  const quotaReview = scenario.startsWith("ui_quota_review"), resetAt = 1894699281;
  const reviewTitle = "第 1 轮审查 · gemini-4-neon-xhigh";
  const quotaText = "Gemini 个人额度已用尽（HTTP 429）。预计重置时间为 2030-01-15 18:21:21（本地时间）。";
  if (quotaReview) Object.assign(job, {mode:"review",state:"partial",turns:2,targets:["claude","antigravity","codex"],
    agent_state:{antigravity:{state:"failed",turn:2,quota_reset_at:resetAt,note:quotaText}},
    retryable_reviews:[{agent:"antigravity",turn:2,round:1,event:4}]});
  if (scenario==="ui_title_en") job.title = "完成 · 设置 · 测试";
  const other = {...job, id:"def", title:"other"};
  if (scenario==="ui_resume_author") Object.assign(job, {mode:"review",state:"needs_input",
    resume_review:{turn:1,round:2,draft_event:8,author:"codex",write:false}});
  if (scenario==="ui_resume_options") Object.assign(job, {mode:"debate",state:"needs_input",
    continuation:{turn:1,stamp:7,kind:"choices",options:{Q1:{question:"格式",options:["PDF","Word"],selected:""}},
                  ref:"R1",missing:[],write:false}});
  if (scenario==="ui_evidence_en") Object.assign(job, {mode:"workflow",state:"partial",
    evidence:[{seat:"codex",claim:"<b>Example</b>",verdict:"support",basis:"fixture",math:"mismatch",
               equation:"5+1=9",excerpt:"found",unresolved:true}],flow:{phase:"audit",revision:1}});
  const tieCase = scenario.startsWith("ui_tie_");
  if (tieCase) Object.assign(job, {mode:"debate", state:"needs_input", tie_decision:{
    status:"waiting", decision_id:"d1", reason_label:"实质代价/后果权衡",
    groups:[["A","C"],["B"]], representatives:["A","B"],
    candidates:["A","B","C"].map(ref=>({ref, hash:ref.repeat(64), approvals:4, preferred:1, text:"原稿 "+ref+"\n第二条 <i>原文</i>"})),
    comparison:{"一次性代价与运行中断":{A:"需一次停机",B:"无需停机"}},
    evidence:"四席核验，用户未明示偏好", preferred_reasons:{claude:"首选 A，运维成本低"},
    sorting:"SHA-256 可复算"}});
  if (scenario==="ui_tie_resolved") {
    job.state = "done";
    Object.assign(job.tie_decision, {status:"resolved", selected:"C", groups:[["A","B","C"]], representatives:["C"],
                                    reason_label:"核验完成，执行效果等价"});
  }
  if (scenario==="ui_card_summary") Object.assign(job, {mode:"collab", state:"partial", summary_pending:true,
    board:[{id:0, turn:1, state:"done", agent:"codex", owner:"claude", task:"补交结果"}]});
  if (scenario==="decision_resume_en") Object.assign(job, {mode:"review", state:"needs_input",
    decision_settings:{mode:"review",targets:["antigravity","codex"],lead:"codex",rounds:largeRounds,
      roles:{codex:"测试"},models:{codex:"model-b"}}});
  const target = scenario.startsWith("other_") ? other : job;
  const prefix = scenario.split("_")[0];
  const action = ["rename","pin","stop"].includes(prefix) ? prefix : scenario === "ui_inline_rename" ? "rename" : "del";
  const missing = scenario === "missing" || scenario.endsWith("_missing");
  const retryCase = scenario === "double_error";
  const double = retryCase || scenario === "double" || scenario.endsWith("_double") || scenario==="sidebar_cross_click";
  const reconcile = scenario.includes("legacy");
  const marker = "Synthetic message for deletion test";
  let jobs = [job,other], calls = 0, lists = 0, confirms = 0, pending = 0;
  let changed = performance.now(), uncaught = "", release;
  const hold = new Promise(resolve => { release = resolve; });
  let releaseRun;
  const runGate = new Promise(resolve => { releaseRun = resolve; });
  let resumeRead, waitingForRead = false, retrying = false;
  const readGate = new Promise(resolve => { resumeRead = resolve; });
  const stages = {};
  let detailReads = 0, submitted;
  let templates = [];
  const modelCase = scenario.startsWith("models_");
  const modelFixture = {key:"antigravity", label:"Gemini", available:true, running:true, color:"blue",
    families:[{base:"gemini-4-carbon",label:"Gemini 4 Carbon",levels:["low","medium","high"]}],
    models:["gemini-4-carbon-low","gemini-4-carbon-medium","gemini-4-carbon-high","flash","pro","flash_lite"],
    default_model:"gemini-4-carbon-medium"};
  if (scenario==="models_alias") modelFixture.default_model="flash";
  if (scenario==="models_custom") modelFixture.models=["custom"];
  if (scenario==="models_empty") modelFixture.models=[];
  const terminalMessage = "Synthetic cancellation confirmed by polling";
  const localPath = "C:/fixture/folder";
  const alerts = [];
  const touch = () => { changed = performance.now(); };
  localStorage.setItem("cur", job.id);
  window.confirm = () => { confirms++; touch(); return scenario !== "cancel"; };
  // 页面的弹窗层（Toast / 确认框 / 输入框）在测试里交给下面这几个替身，原有断言不变
  // ui_ 开头的场景不接管，直接测页面自己的弹窗 / 提示
  if (!scenario.startsWith("ui_"))
    window.roundtableDialogs = {alert: t => window.alert(t), confirm: t => window.confirm(t), prompt: (t, v) => window.prompt(t, v)};
  window.prompt = () => "new-title";
  window.alert = text => { alerts.push(String(text)); touch(); };
  addEventListener("error", e => { uncaught = String(e.message); touch(); });
  addEventListener("unhandledrejection", e => { uncaught = String(e.reason); touch(); e.preventDefault(); });
  new MutationObserver(touch).observe(document.documentElement,
      {subtree:true,childList:true,attributes:true,characterData:true});

  window.fetch = async (url, opts={}) => {
    const path = new URL(url, location.href).pathname;
    // 在线心跳和设置不算进被测操作（不计数、不影响“请求是否结束”的判断）
    if (path === "/api/ping") return Response.json({ok:true,app_mode:false});
    if (scenario.startsWith("ui_sources")) {
      if (path==="/api/agents") return Response.json({workspace:"test",agents:["claude","codex","gemini","deepseek"].map(key=>{
        const main={key,label:key,short:key,available:true,running:true,models:["shared"],default_model:"shared",color:"#444"};
        return {...main,sources:[{...main,source:"",connection:"account",name:"",revision:""},
          {...main,source:"api-alt",name:"studio",revision:"alt-1",models:["shared","other/demo"],text_only:true},
          {...main,source:"api-same",name:"lab",revision:"alt-2",models:["shared"],text_only:true}]};
      })});
      if(path==="/api/run"){submitted=JSON.parse(opts.body);return Response.json({id:"abc",turns:1});}
      if(path==="/api/settings"){
        if(opts.method==="POST") stages.savedProfiles=JSON.parse(opts.body);
        return Response.json({settings:{default_mode:"direct",timeout:900,port:8765,gemini_backend:"cli",
          browser:"app",auto_exit:true,agents:{},codex_profiles:[],codex_profiles_revision:"empty"},options:{},restart:[]});
      }
      if(path==="/api/connection/check"){stages.probe=JSON.parse(opts.body);return Response.json({ok:true});}
    }
    if (scenario.startsWith("ui_codex_api") || scenario==="ui_plugin_guide_en" || scenario.startsWith("ui_all_connections")) {
      if (path==="/api/connection/check") {
        (stages.probes ||= []).push(JSON.parse(opts.body));
        return Response.json({ok:true});
      }
      if (path==="/api/agents") return Response.json({workspace:"test",agents:[{
        key:"codex",label:"Codex",short:"Codex",color:"#444",available:true,running:true,
        models:["provider/demo"],default_model:"provider/demo",text_only:true,connection_id:"demo"
      }]});
      if (path==="/api/settings") {
        if (opts.method==="POST") submitted=JSON.parse(opts.body);
        const settings={default_mode:"direct",timeout:900,port:8765,gemini_backend:"cli",browser:"app",
          auto_exit:true,agents:{},codex_backend:"auto",codex_api:{protocol:"responses",model:"",base_url:"https://api.openai.com/v1"}};
        if (submitted) Object.assign(settings,{codex_backend:submitted.codex_backend,codex_api:submitted.codex_api,codex_has_key:true});
        return Response.json({settings,options:{},restart:[]});
      }
      if (path==="/api/accounts") return Response.json({accounts:[{key:"codex",label:"Codex",installed:true,connection:"api_key",logged_in:true}]});
      if (path==="/api/plugins") return Response.json({dir:"C:/apps/plugins",loaded:[{file:"echo-test.json",key:"echo-test",label:"Echo",kind:"json"}],errors:[]});
      if (path==="/api/guide/add-ai") return Response.json({text:"# Add an AI\nTest with echo-test.json"});
    }
    // 登录按钮：/api/login 打开登录，/api/auth/check 第二次查询时报告已登录
    if (path === "/api/file") { (stages.fileCalls = stages.fileCalls || []).push(JSON.parse(opts.body)); return Response.json({ok:true}); }
    if (path === "/api/image" && scenario === "ui_chip_scope") {
      const q = new URL(url, location.href).searchParams;
      (stages.images ||= []).push([q.get("conv"),q.get("max")]);
      if (q.get("max")==="2048") await hold;
      return q.get("conv")==="def" ? Response.json({error:"请重新附加"}, {status:403}) :
        Response.json({data:"data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=="});
    }
    if (path === "/api/login") { stages.loginOpened = (stages.loginOpened || 0) + 1; return Response.json({ok:true,note:"已打开登录窗口",checkable:true}); }
    if (path === "/api/auth/check") { stages.checks = (stages.checks || 0) + 1; if (stages.checks >= 2) stages.loggedIn = true;
      return Response.json({ok:stages.loggedIn ? true : false}); }
    if (path === "/api/settings" && scenario === "ui_answer_timeout") {
      if (opts.method === "POST") stages.savedTimeout = JSON.parse(opts.body).timeout;
      return Response.json({settings:{default_mode:"direct",timeout:stages.savedTimeout ?? 900,port:8765,
        gemini_backend:"cli",browser:"app",auto_exit:true,agents:{}},options:{},restart:[]});
    }
    if (path === "/api/settings") return Response.json({settings:{default_mode:"direct",timeout:900,port:8765,
      browser:"app",auto_exit:true,agents:{}},options:{},app_mode:false});
    pending++; touch();
    try {
      if (opts.method === "POST") {
        calls++;
        if (scenario.startsWith("ui_resume_")) {
          submitted = {path,...JSON.parse(opts.body)};
          job.resume_review = job.continuation = null;
          job.state = "done";
          return Response.json({job});
        }
        if (quotaReview && path==="/api/job/abc/retry-review") {
          submitted = JSON.parse(opts.body);
          await hold;
          job.retryable_reviews = [];
          job.agent_state.antigravity = {turn:2,state:"done"};
          return Response.json({ok:true});
        }
        if (tieCase && path==="/api/job/abc/resolve-tie") {
          submitted = JSON.parse(opts.body);
          await hold;
          job.tie_decision.status = {select:"selected",pause:"paused",revise:"revising"}[submitted.action];
          if (submitted.action==="select") job.tie_decision.selected = submitted.ref;
          if (submitted.action!=="pause") job.state = submitted.action==="select" ? "done" : "running";
          return Response.json({ok:true});
        }
        if (scenario==="ui_card_summary" && path==="/api/job/abc/retry-summary") {
          submitted = JSON.parse(opts.body);
          await hold;
          job.state = "running";
          return Response.json({job});
        }
        if (baselineCase && path === "/api/checkpath") return Response.json({path:baseline.repo,isdir:true});
        if (baselineCase && path === "/api/run") {
          const requests = stages.runs ||= [];
          requests.push(JSON.parse(opts.body));
          if (requests.length === 1)
            return Response.json({error:"仓库有未提交的改动。",isolation_baseline:baseline},{status:409});
          return Response.json({id:job.id,turns:2});
        }
        if (workflowCase && path==="/api/templates") {
          templates = [JSON.parse(opts.body).template];
          return Response.json({templates});
        }
        if (workflowCase && path==="/api/run") {
          submitted = JSON.parse(opts.body);
          job.state="done";
          return Response.json({id:job.id,turns:1});
        }
        if (scenario.startsWith("send_")) {
          if (path === "/api/checkpath") {
            const requested = JSON.parse(opts.body).path;
            if (requested === localPath) {
              stages.checkStarted = true;
              await hold;
              if (scenario === "send_path_failed")
                return Response.json({error:"fixture path missing"},{status:400});
            }
            return Response.json({path:requested.replace(/^"|"$/g,""),isdir:true});
          }
          if (path === "/api/upload") {
            stages.uploadStarted = true;
            await hold;
            return scenario === "send_upload_failed" ? Response.json({error:"fixture upload failed"},{status:500})
              : Response.json({path:"uploads/test.txt"});
          }
          if (path === "/api/run") {
            submitted = JSON.parse(opts.body);
            if (scenario === "send_path_again") await runGate;
            if (!scenario.startsWith("send_upload") && !scenario.startsWith("send_path")) await hold;
            if (scenario === "send_switch_back" || scenario === "send_switch") {
              job.turns = 2;
              job.state = "running";
              return Response.json({id:job.id,turns:2});
            }
            return Response.json({id:submitted.conv || "abc",turns:1});
          }
        }
        if (modelCase && path==="/api/run") {
          submitted=JSON.parse(opts.body);
          return new Response("<html>failure</html>",{status:500,headers:{"Content-Type":"text/html"}});
        }
        const expected = action === "del" ? "/api/job/"+target.id+"/delete" :
                         action === "stop" ? "/api/cancel/abc" : "/api/job/abc/meta";
        if (path !== expected) throw Error("Unexpected POST "+path);
        if (double) await hold;
        if (retryCase && !retrying) return Response.json({error:"record locked"},{status:500});
        if (scenario === "offline" || scenario === "stop_offline") throw TypeError("synthetic network failure");
        if (scenario === "stop_error") return Response.json({error:"cancel unavailable"},{status:500});
        if (scenario === "stop_success") return Response.json({ok:true});
        if (["legacy_present","legacy_list_offline"].includes(scenario)) return Response.json({ok:false});
        if (scenario === "plain500") return new Response("storage unavailable",{status:500});
        if (["storage","other_storage"].includes(scenario))
          return Response.json({error:"storage unavailable"},{status:500});
        if (scenario === "conflict") return Response.json({error:"record busy"},{status:409});
        if (scenario === "rejected_with_error") return Response.json({ok:false,error:"delete refused"});
        if (missing) {
          jobs = jobs.filter(j=>j!==target);
          if (scenario.includes("legacy")) return Response.json({ok:false});
          return Response.json({error:"not found"},{status:404});
        }
        if (action==="rename" || action==="pin") {
          if (scenario.endsWith("_invalid"))
            return Response.json({error:action==="rename"?"title 必须是字符串":"pinned 必须是布尔值"},{status:400});
          Object.assign(target, JSON.parse(opts.body));
          return Response.json({job:target});
        }
        jobs = jobs.filter(j => j !== target);
        return Response.json({ok:true});
      }
      if (path === "/api/jobs") {
        lists++;
        if (scenario==="list_retry" && lists===1) throw TypeError("list offline");
        if (calls && reconcile) {
          waitingForRead = true;
          await readGate;
          if (scenario === "legacy_list_offline") throw TypeError("synthetic list network failure");
        }
      }
      if (path === "/api/job/abc" && calls && scenario === "stop_success") {
        waitingForRead = true;
        await readGate;
        job.state = "cancelled";
      }
      if (path === "/api/job/abc" && ++detailReads===2 && scenario==="poll_missing")
        jobs=jobs.filter(j=>j!==job);
      if (path === "/api/job/abc" && !jobs.includes(job))
        return Response.json({error:"not found"},{status:404});
      const events = [{agent:"system",kind:"info",text:marker,ts:1}];
      if (job.state==="needs_input") events.push(
        {agent:"system",kind:"info",text:"第 2 轮反驳后，全体明确同意同一份表决稿 T1-R2-codex，结束辩论。",ts:1},
        {agent:"system",kind:"info",text:"已达到设定的 17 轮反驳上限，未取得全体对同一稿的明确同意。",ts:1},
        {agent:"system",kind:"info",text:"待你决定\n"+decisionQuestion,ts:2});
      if (quotaReview) {
        events.push({i:1,agent:"antigravity",kind:"output",title:reviewTitle,text:"previous-round",ts:1},
          {i:2,agent:"user",kind:"user",text:"check revised draft",ts:2},
          {i:3,agent:"claude",kind:"output",title:"初稿",text:"original draft",ts:3},
          {i:4,agent:"antigravity",kind:"start",title:reviewTitle,text:"",ts:4},
          {i:5,agent:"codex",kind:"output",title:"第 1 轮审查",text:"peer result",ts:5},
          {i:6,agent:"antigravity",kind:"error",title:reviewTitle,text:quotaText,quota_reset_at:resetAt,ts:6});
        if (!job.retryable_reviews.length) events.push(
          {i:7,agent:"antigravity",kind:"start",title:reviewTitle,text:"",review_card:4,ts:7},
          {i:8,agent:"antigravity",kind:"notice",title:reviewTitle,text:"retry notice",review_card:4,ts:8},
          {i:9,agent:"antigravity",kind:"output",title:reviewTitle+"（5 秒）",text:"recovered review\n结论：通过",review_card:4,ts:9},
          {i:10,agent:"system",kind:"info",text:"第 1 轮审查已补齐。请查看原卡意见后决定如何继续。",ts:10});
      } else if (scenario.startsWith("ui_")) events.push(...uiEvents());
      if (job.turns === 2 && path === "/api/job/abc" && job.state === "done")
        events.push({agent:"system",kind:"end",text:terminalMessage,ts:2});
      if (job.state==="cancelled") events.push({agent:"system",kind:"end",text:terminalMessage,ts:2});
      const since = Number(new URL(url, location.href).searchParams.get("since") || 0);
      const loginAgent = {...modelFixture, key:"claude", label:"Claude Code",
        auth: stages.loggedIn ? null : {bad:true, msg:"Claude 登录已失效"}};
      const workflowAgents = [modelFixture, ...["codex","deepseek"].map(key=>({...modelFixture,key,
        label:key,families:[],models:["model-a","model-b"],default_model:"model-a"}))];
      const data = {"/api/agents":{workspace:"test",agents:workflowCase||baselineCase?workflowAgents:modelCase||scenario.startsWith("send_")?[modelFixture]:scenario==="ui_login"?[loginAgent]:[]}, "/api/usage":{usage:{}},
        "/api/templates":{templates},
        "/api/files":{files:[]}, "/api/jobs":{jobs},
        "/api/job/abc":{job,events:events.slice(since)}, "/api/job/def":{job:other,events:[]}};
      if (!(path in data)) throw Error("unexpected fixture route "+path);
      if (path==="/api/agents" && scenario==="ui_title_en")
        data[path].agents = ["claude","codex","antigravity","deepseek"].map(key=>({...loginAgent,key}));
      return Response.json(data[path]);
    } finally { pending--; touch(); }
  };

  // 界面改版新增功能用的消息：超长 JSON、宽表格、无空格长行、公式、代码、本机文件链接、互审结论、并行回答
  function uiEvents(){
    const longJson = "```json\n" + JSON.stringify({plan:"x".repeat(60), tasks:[{agent:"claude",task:"y".repeat(150)},{agent:"codex",task:"z".repeat(150)}]}) + "\n```";
    const wideTable = "| " + Array.from({length:10},(_, i)=>"列" + i + "很长的表头文字").join(" | ") + " |\n|" + "---|".repeat(10) +
                      "\n| " + Array.from({length:10},(_, i)=>"单元格内容" + i + "也很长很长").join(" | ") + " |";
    const noSpace = "长".repeat(10) + "a".repeat(500);
    const t = 2;
    return [
      {agent:"user",kind:"user",title:"互相审查",text:"请审查" + noSpace,ts:t},
      {agent:"claude",kind:"output",title:"拆分任务 · m（3 秒）",text:longJson,ts:t},
      {agent:"claude",kind:"output",title:"初稿 · m（5 秒）",text:"公式 $T_0 + \\alpha$ 与价格 $5\n\n```python\ndef f():\n    return 1\n```\n\n" + wideTable +
        "\n\n[a.py](file:///D:/x/a.py#L12) [b.md](/D:/x/b.md:7) [web](https://example.com)",ts:t},
      {agent:"codex",kind:"output",title:"第 1 轮审查 · m（6 秒）",text:"问题很多\n\n结论：需要修改",ts:t},
      {agent:"antigravity",kind:"output",title:"第 1 轮审查 · m（7 秒）",text:"没问题\n\n**结论：通过**",ts:t},
      {agent:"system",kind:"info",title:"",text:"分工：\nClaude：做 A\nCodex：做 B",ts:t},
    ];
  }
  async function uiCase(){
    const el = s => document.querySelector(s), all = s => [...document.querySelectorAll(s)];
    if (scenario.startsWith("ui_sources")) {
      const keys=["claude","codex","gemini","deepseek"],en=scenario.endsWith("_en");
      await until(()=>el(".source-choice"),900);
      const choose=(k,n)=>{el('.ag-model[data-k="'+k+'"]').click();
        el('.popover[data-k="'+k+'"] .source-choice[data-source="api-alt"][data-index="'+n+'"]').click();};
      for(const k of keys) {
        choose(k,k==="deepseek"?1:0);
        await until(()=>el('.agent-chip[data-k="'+k+'"] .source-badge')?.textContent==="studio",500);
        const cb=el('#targets input[value="'+k+'"]');
        if (!cb.checked) cb.click();
      }
      el("#settingsBtn").click(); await until(()=>el("#settings").open,900);
      el('.set-nav [data-page="models"]').click();
      el("#codexAddProfile").click();
      const box=el("#codexProfiles .profile-card"), find=k=>box.querySelector('[data-field="'+k+'"]');
      const translated=en?!/[一-鿿]/.test(box.innerText):box.innerText.includes("来源名称");
      find("name").value="test";find("base_url").value="http://127.0.0.1:8000/v1";
      find("base_url").dispatchEvent(new Event("input",{bubbles:true}));
      find("models").value="shared\nother/demo";
      find("models").dispatchEvent(new Event("input",{bubbles:true}));
      find("secret").value="test-password";box.querySelector(".profile-test").click();
      await until(()=>stages.probe,900);
      el("#setSave").click();await until(()=>stages.savedProfiles&&!el("#setSave").disabled,1000);
      el("#setClose").click();
      el("#prompt").value="fixture";el("#prompt").dispatchEvent(new Event("input",{bubbles:true}));
      el("#send").click();await until(()=>submitted,1100);
      const routed=keys.every(k=>submitted?.sources?.[k]==="api-alt"&&submitted?.api_revisions?.[k]==="alt-1"
          && submitted?.models?.[k]===(k==="deepseek"?"other/demo":"shared"));
      const safe=!JSON.stringify(localStorage).includes("test-password")&&!JSON.stringify(submitted||{}).includes("test-password");
      const saved=stages.savedProfiles?.codex_profiles?.[0]?.models?.length===2 && stages.probe?.model==="shared";
      return {scenario,passed:!!(!uncaught&&routed&&saved&&safe&&translated),routed,saved,safe,translated,uncaught};
    }
    if (scenario.startsWith("ui_all_connections")) {
      el("#settingsBtn").click();
      await until(()=>el("#settings").open,900);
      el('.set-nav [data-page="models"]').click();
      const results={}, en=scenario.endsWith("_en");
      for (const k of ["claude","codex","gemini","deepseek"]) {
        const lookup=s=>el("#"+k+s), change=x=>x.dispatchEvent(new Event("change"));
        const mode=el("#set"+k[0].toUpperCase()+k.slice(1));
        mode.value="direct";change(mode);
        const config=el(".provider-settings[data-provider='"+k+"']");
        const content=config.innerText;
        const labels=en ? !/[一-鿿]/.test(content)&&content.includes("Test connection") : content.includes("测试连接");
        const api=lookup("ApiBase"), key=lookup("ApiKey");
        const setBase=value=>{api.value=value;api.dispatchEvent(new Event("input"))};
        const masked=key.type==="password"&&!lookup("Direct").hidden;
        key.value="wrong-base";
        setBase("http://127.0.0.1:18888/v1");
        const clear=!key.value&&!lookup("NoKeyRow").hidden;
        lookup("NoKey").checked=true;change(lookup("NoKey"));
        const noKey=key.disabled;
        setBase("https://example.invalid/v1");
        const guarded=lookup("NoKeyRow").hidden&&!key.disabled&&!lookup("NoKey").checked;
        lookup("ApiModel").value="test-id";
        key.value="fake-"+k;
        lookup("Test").click();
        await until(()=>!lookup("Test").disabled,800);
        const success=lookup("Result").classList.contains("ok");
        results[k]=labels&&masked&&clear&&noKey&&guarded&&success&&!submitted;
      }
      el("#setSave").click();
      await until(()=>submitted && !el("#setSave").disabled,1000);
      const order=(stages.probes||[]).map(p=>p.provider).join(",");
      const saved=Object.keys(results).every(k=>submitted?.[k+"_backend"]==="direct" &&
        submitted?.[k+"_api"]?.model==="test-id" && submitted?.[k+"_key"]==="fake-"+k &&
        !el("#"+k+"ApiKey").value);
      return {scenario,passed:!uncaught && Object.values(results).every(Boolean) && saved &&
        order==="claude,codex,gemini,deepseek",order,saved,results,uncaught};
    }
    if (scenario==="ui_provider_messages_en") {
      const messages=[
        "Claude 桌面版没有在后台打开，打开后几秒内自动恢复",
        "Codex 桌面版没有在后台打开，打开后几秒内自动恢复",
        "已打开 Antigravity，请在里面重新登录 Google 账号；登录好后点“我已登录”",
        "Gemini CLI 现在没有登录", "DeepSeek Harness 没有返回余额",
        "请在 Harness 中检查所选服务商的凭据和模型权限。",
        "请为每个来源填写不同的名称和有效的模型 ID。",
        "API 身份验证失败（HTTP 403），请核对地址、密钥和模型权限。",
        "API 请求失败（HTTP 429），请检查协议、模型 ID 和服务商额度。",
        "已打开 DeepSeek Harness。圆桌调用它的命令行时，需要环境变量 DEEPSEEK_API_KEY，或在 ⚙ 设置里勾选“沿用 DeepSeek Harness 桌面版的登录”。设置好后点“我已登录”。"
      ];
      const missing=messages.filter(x=>/[一-鿿]/.test(window.RT_T(x)));
      return {scenario,passed:!missing.length && !uncaught && window.RT_T(messages[8]).includes("429"),missing};
    }
    if (scenario==="ui_workflow_messages_en") {
      const probe=["初选提案 · sample（2 秒）","独立验收 2","全员评选","分工执行 / codex","制定分工",
        "方案及分工已就绪，请确认后开始执行。","核验 4 项，待处理 1 项。仅标注复算和原文匹配的项目经过本地检查。",
        "工作流已完成，修订 1 次。核验依据见证据表。","这一步已处理或会议已更新，请刷新","已达到本次运行的时间预算，进度已保留。"];
      const missing=probe.filter(x=>/[一-鿿]/.test(window.RT_T(x)));
      return {scenario,passed:!missing.length&&!uncaught,missing};
    }
    if (scenario.startsWith("ui_codex_api") || scenario==="ui_plugin_guide_en") {
      const optedOut=el('#targets input[value="codex"]')?.checked===false;
      el("#settingsBtn").click();
      await until(()=>el("#settings").open,600);
      const en=scenario.endsWith("_en");
      if (scenario==="ui_plugin_guide_en") {
        el('.set-nav [data-page="addai"]').click();
        await until(()=>el("#addAiGuideBody").textContent.includes("echo-test"),500);
        const text=el('.set-page[data-page="addai"]').innerText;
        return {scenario,passed:!/[一-鿿]/.test(text)&&text.includes("echo-test")&&!uncaught,text:text.slice(0,450)};
      }
      el('.set-nav [data-page="models"]').click();
      const mode=el("#setCodex");
      if (!mode) return {scenario,passed:false};
      const select=value=>{mode.value=value;mode.dispatchEvent(new Event("change"))};
      select("local");
      if (!el("#codexDirect").hidden) return {scenario,passed:false};
      select("direct");
      el("#codexApiBase").value="https://example.invalid/v1";
      el("#codexApiModel").value="provider/demo";
      el("#codexApiProtocol").value="chat";
      el("#codexApiKey").value="fixture-only";
      const panel=el("#codexDirect"), text=el(".codex-settings").innerText;
      const visible=!panel.hidden&&el("#codexApiKey").type==="password";
      el("#setSave").click();
      await until(()=>submitted && !el("#setSave").disabled,1000);
      const passed=optedOut && !el('#targets input[value="codex"]').checked && visible && submitted?.codex_api?.model==="provider/demo" &&
        submitted?.codex_api?.protocol==="chat" && submitted?.codex_key==="fixture-only" &&
        submitted?.codex_backend==="direct" && !el("#codexApiKey").value && !uncaught &&
        (en ? !/[一-鿿]/.test(text)&&text.includes("Direct API") : text.includes("API 直连"));
      return {scenario,passed,text:text.slice(0,420),uncaught};
    }
    if (scenario==="ui_flow_settings") {
      el('[data-m="workflow"]')?.click(); el("#meetingOptions")?.click();
      if (!el("#strategy")) return {scenario,passed:false};
      el("#strategy").value="rigorous"; el("#strategy").dispatchEvent(new Event("change"));
      el("#blind").checked=true; el("#approvePlan").checked=true; el("#budget").value="8";
      const template=currentTemplate("sample");
      const correct=template.mode==="workflow" && template.blind && template.approve_plan &&
                    template.budget_minutes===8 && template.strategy==="rigorous" && template.verify;
      el('[data-m="direct"]').click();
      return {scenario,passed:!!(correct && !currentTemplate("sample").blind && !uncaught),correct};
    }
    if (scenario==="ui_resume_author") {
      el("#resumeAuthor")?.click();
      await until(()=>submitted,450);
      return {scenario,passed:submitted?.path==="/api/job/abc/resume-review" && submitted?.draft_event===8 &&
                        submitted?.turn===1 && submitted?.round===2 && !uncaught,submitted};
    }
    if (scenario==="ui_resume_options") {
      const select=el("#meetingProgress select[data-question]");
      if (!select) return {scenario,passed:false};
      select.value="Q1/2"; select.dispatchEvent(new Event("change",{bubbles:true})); el("#chooseOptions").click();
      await until(()=>submitted,450);
      return {scenario,passed:submitted?.path==="/api/job/abc/continue-step" &&
          submitted?.selections?.Q1==="Q1/2" && submitted?.stamp===7 && !uncaught,submitted};
    }
    if (scenario==="ui_evidence_en") {
      const contents=el("#meetingProgress")?.textContent || "";
      return {scenario,passed:contents.includes("<b>Example</b>") && contents.includes("Calculation mismatch") &&
                         !el("#meetingProgress .claim b") && !uncaught,contents};
    }
    if (quotaReview) {
      const button = () => el("#feed [data-retry-review]"), slot = "#feed .ev[data-review-card='4']";
      const en = scenario.endsWith("_en");
      const ready = !!button() && el("#agentBar time")?.dateTime === new Date(resetAt*1000).toISOString()
        && el(slot)?.innerText.includes(en ? "Estimated reset" : "预计重置")
        && button().textContent === (en ? "Retry this review" : "重试该席审查");
      if (!ready) return {scenario,passed:false,ready};
      button().click(); button()?.click();
      const disabled = button()?.disabled;
      row(other.id).click();
      await until(()=>cur===other.id,1000);
      release();
      await until(()=>pending===0,1000);
      const scoped = cur===other.id && calls===1 && submitted?.agent==="antigravity" && submitted?.turn===2 && submitted?.event===4;
      row(job.id).click();
      const recovered = await until(()=>el(slot+" .md-body")?.textContent.includes("recovered review"),1500);
      const cards = all("#feed .ev.output").map(e=>e.querySelector(".md-body").innerText.trim());
      const exact = all(slot).length===1 && cards.length===4 && cards[0]==="previous-round" && cards[1]==="original draft"
        && cards[2].startsWith("recovered review") && cards[3]==="peer result" && !button() && !el("#feed .ev.start");
      const summary = el("#feed").textContent.includes(en ? "Round 1 review is complete." : "第 1 轮审查已补齐。");
      return {scenario,passed:!!(ready && disabled && scoped && recovered && exact && summary && !uncaught),ready,disabled,scoped,recovered,exact,summary,uncaught};
    }
    if (tieCase) {
      const action = scenario.slice("ui_tie_".length);
      const panel = el("#tieDecision"), choose = '[data-tie="select"]';
      if (action==="resolved") {
        return {scenario,passed:!uncaught && !panel.hidden && el("#tieTitle").textContent.includes("已选定执行稿") &&
          panel.textContent.includes("本次执行稿 C") && panel.querySelectorAll(".tie-archived").length===2 &&
          panel.textContent.includes("SHA-256 可复算") && !panel.querySelector("[data-tie]") && calls===0};
      }
      const shown = !panel.hidden && panel.textContent.includes("均可执行") && panel.textContent.includes("四席核验") &&
        panel.textContent.includes("运维成本低") && panel.textContent.includes("需一次停机") &&
        panel.textContent.includes("等价存档稿") && panel.textContent.includes("第二条 <i>原文</i>") &&
        !panel.querySelector("i") && all(choose).length===2 && !el('[data-ref="C"]') && calls===0;
      if (action==="revise") {
        el('[data-tie="revise"]').click();
        if (calls || !el("#toasts").textContent.includes("请填写")) return {scenario,passed:false,shown};
        el(".tie-constraints").value = "禁止停机";
      }
      if (action==="select") {
        if (el(".tie-scope").value !== "task") return {scenario,passed:false};
        el(".tie-scope").value = "conversation";
        el(".tie-constraints").value = "只在可在线升级时采用";
      }
      const button = el(action==="select" ? '[data-ref="B"]' : `[data-tie="${action}"]`);
      button.click(); button.click();
      const once = calls===1 && submitted?.decision_id==="d1" && submitted?.action===action &&
        (action!=="select" || (submitted.ref==="B" && submitted.scope==="conversation" && submitted.constraints==="只在可在线升级时采用")) &&
        (action!=="revise" || submitted.constraints==="禁止停机");
      release();
      const status = {select:"已选定执行稿",pause:"已暂缓选稿",revise:"稿件修订中"}[action];
      const settled = await until(()=>el("#tieTitle")?.textContent.includes(status),1500);
      const options = all(choose).length===(action==="pause" ? 2 : 0);
      row(other.id).click();
      return {scenario,passed:!!(shown && once && settled && options && panel.hidden && !uncaught),shown,once,settled,options};
    }
    if (baselineCase) {
      el('[data-m="collab"]').click(); el("#write").click(); el("#isolate").click();
      window.__roundtableAddPaths([baseline.repo]);
      const prompt = el("#prompt"), task = "检查计划";
      prompt.value = task; el("#f").requestSubmit();
      const shown = await until(()=>el("#dlg").open,1500);
      const details = el("#dlgMsg").textContent;
      const exact = shown && [baseline.head,baseline.repo,"草稿.txt"].every(x=>details.includes(x))
        && el("#dlgOk").textContent === "仍从此 HEAD 开始";
      const accept = scenario.endsWith("_accept");
      if (shown) el(accept ? "#dlgOk" : "#dlgCancel").click();
      await until(()=>!el("#send").disabled,1000);
      const requests = stages.runs || [], approved = requests[1]?.isolation_baseline;
      return {scenario,passed:!!(exact && !uncaught && requests[0]?.paths?.includes(baseline.repo)
        && !requests[0].isolation_baseline && (accept ? requests.length===2 && approved?.repo===baseline.repo &&
          approved.head===baseline.head && requests[1].prompt===task : requests.length===1 && prompt.value===task)),
        shown,exact,requests:requests.length};
    }
    const resize = async width => { window.frameElement.style.width = width + "px"; await pause(50); };
    const noOverflow = () => document.documentElement.scrollWidth <= innerWidth + 1 &&
      el("#feedScroll").scrollWidth <= el("#feedScroll").clientWidth + 1;
    if (scenario==="ui_layout_overflow") {
      const sizes = [[1920,1080],[1280,800],[700,600]], res = {};
      for (const [w,h] of sizes) {
        window.frameElement.style.width = w + "px"; window.frameElement.style.height = h + "px";
        await pause(250);
        res[w] = noOverflow() && el("#send").getBoundingClientRect().right <= innerWidth + 1 &&
                 el("#newConv").getClientRects().length > 0 || (w < 900 && noOverflow());
      }
      window.frameElement.style.width = ""; window.frameElement.style.height = "";
      return {scenario,passed:Object.values(res).every(Boolean) && !uncaught,res};
    }
    if (scenario==="ui_markdown") {
      const probe = document.createElement("div");
      probe.innerHTML = md('SFMATH0X `SFMATH0X $b$` [ref](https://example.com/SFMATH0X "SFMATH0X $c$") $a$\n\n$$d$$\n\n    $e$');
      const ref = probe.querySelector("a");
      const r = {ownedNodes: probe.querySelectorAll(".katex").length === 2 &&
          probe.firstElementChild.firstChild.textContent.includes("SFMATH0X") &&
          probe.querySelector("code")?.textContent === "SFMATH0X $b$" &&
          probe.querySelector("pre code")?.textContent.trim() === "$e$" &&
          ref?.title === "SFMATH0X $c$" && ref.href.endsWith("/SFMATH0X"),
        katex: all(".katex").length >= 1, currency: el("#feed").textContent.includes("$5"),
        code: all(".code-card .code-head .lang").map(x => x.textContent).includes("python") &&
              all(".code-card .code-head .lang").map(x => x.textContent).includes("json"),
        hl: !!el(".code-card code.hljs"), table: !!el(".table-wrap > table"),
        chips: all(".file-chip").map(c => c.dataset.path).join("|") === "D:\\x\\a.py|D:\\x\\b.md",
        web: el('.md-body a[target="_blank"]')?.getAttribute("href") === "https://example.com"};
      return {scenario,passed:Object.values(r).every(Boolean) && !uncaught,r};
    }
    if (scenario==="ui_verdict_steps") {
      const badges = all(".verdict").map(b => b.textContent);
      const step = el(".ev.step details.step-box");
      const r = {badges: badges.includes("⚠ 结论：需要修改") && badges.includes("✓ 结论：通过"),
        stepFolded: !!step && !step.open, systemFolded: all(".ev.system.step").length === 1,
        toc: all("#toc a.q").length === 1 && all("#toc a.sub").length >= 3};
      return {scenario,passed:Object.values(r).every(Boolean) && !uncaught,r};
    }
    if (scenario==="ui_member_notices") {
      resetFeed();
      const emit = (agent, kind, text, title="第 1 轮 · 核验 · m") =>
        addEvent({agent,kind,title:kind==="output" ? title+"（3 秒）" : title,text,ts:1});
      emit("deepseek", "notice", "上轮提示", "第 0 轮 · 核验 · m");
      emit("codex", "notice", "乙先到的提示");
      emit("claude", "notice", "甲提示一");
      emit("claude", "notice", "甲提示二");
      emit("claude", "output", "甲的回答");
      emit("codex", "output", "乙的回答");
      emit("deepseek", "output", "本轮回答");
      const cards = all("#feed .grp-items > .output");
      const notes = card => [...card.querySelectorAll(":scope > .notice > .body")].map(n => n.textContent);
      const bySeat = Object.fromEntries(cards.map(card => [card.dataset.k, notes(card)]));
      emit("antigravity", "notice", "上一场提示");
      emit("user", "user", "下一场同题");
      emit("antigravity", "output", "新回答");
      const standalone = all("#feed > .notice > .body").map(n => n.textContent);
      return {scenario,passed:bySeat.claude?.join("|")==="甲提示一|甲提示二" && bySeat.codex?.join("|")==="乙先到的提示" &&
        bySeat.deepseek?.length===0 && standalone.join("|")==="上轮提示|上一场提示" && !uncaught,bySeat,standalone};
    }
    if (scenario==="ui_legacy_card_owner") {
      renderBoard({mode:"collab",state:"partial",turns:1,board:[{id:1,turn:1,agent:"claude",task:"旧卡",state:"failed"}]});
      const header = el("#taskBoard .tb-top");
      return {scenario,passed:header.querySelector("b").textContent==="Claude" && !header.textContent.includes("原来是") &&
        header.querySelector(".dot").style.background===colors.claude && !uncaught,header:header.textContent};
    }
    if (scenario==="ui_compare_views") {
      const g = el(".ev-group");
      const items = () => all(".ev-group .grp-items > .ev").filter(e => e.getClientRects().length).length;
      el('#viewSeg [data-view="tabs"]').click(); await pause(50);
      const tabs = items() === 1 && all(".ev-group .grp-tabs button").length === 2;
      el('.ev-group .grp-tabs button:not(.on)').click(); await pause(50);
      const switched = el(".ev-group .grp-items > .ev.tab-on")?.dataset.k === "antigravity";
      el('#viewSeg [data-view="cols"]').click(); await pause(50);
      const cols = getComputedStyle(el(".ev-group .grp-items")).display === "grid" && items() === 2;
      el('#viewSeg [data-view="stream"]').click();
      return {scenario,passed:!!g && tabs && switched && cols && !uncaught,tabs,switched,cols};
    }
    if (scenario==="ui_column_scroll") {
      window.frameElement.style.height = "900px";
      await resize(1440);
      const text = Array.from({length:100}, (_,i) => "长回答的第 " + i + " 段。").join("\n\n");
      for (const agent of ["claude","codex","antigravity"])
        addEvent({agent,kind:"output",title:"并行测试 · 模型",text,ts:1});
      el('#viewSeg [data-view="cols"]').click();
      const cols = all(".view-cols:last-child .grp-items > .ev"), feed = el("#feedScroll");
      const top = feed.scrollTop;
      const independent = cols.length === 3 && cols.every(col => {
        col.scrollTop = 180;
        const ok = ["auto","scroll"].includes(getComputedStyle(col).overflowY) &&
          col.scrollTop === 180 && feed.scrollTop === top && cols.every(other => other === col || other.scrollTop === 0);
        col.scrollTop = 0;
        return ok;
      });
      await resize(390);
      const stacked = cols.length === 3 && cols[1].offsetTop > cols[0].offsetTop &&
        cols.every(col => col.scrollHeight <= col.clientHeight + 1);
      return {scenario,passed:independent && stacked && !uncaught,independent,stacked};
    }
    if (scenario==="ui_interrupted_agent_clock") {
      const job = {targets:["codex","deepseek"], turns:2, state:"running", mode:"direct", agent_state:{
        codex:{state:"running",turn:2,started:1}, deepseek:{state:"done",turn:2,started:1,note:"3 秒"}}};
      renderAgentBar(job);
      const live = all("#agentBar [data-started]").length === 1;
      job.state = "interrupted";
      const stopped = () => !el("#agentBar [data-started]") && !el("#agentBar .spin") &&
        el("#agentBar").textContent.includes("已中断") && el("#agentBar").textContent.includes("3 秒");
      renderAgentBar(job);
      const oldRecord = stopped();
      job.agent_state.codex.state = "interrupted";
      renderAgentBar(job);
      return {scenario,passed:live && oldRecord && stopped() && !uncaught,live,oldRecord};
    }
    if (scenario==="ui_muted_contrast") {
      const luminance = color => {
        const [r,g,b] = color.match(/[\d.]+/g).slice(0,3).map(n => {
          const s = Number(n)/255;
          return s <= 0.04045 ? s/12.92 : ((s+0.055)/1.055)**2.4;
        });
        return 0.2126*r + 0.7152*g + 0.0722*b;
      };
      const ratios = {};
      for (const theme of ["light","dark"]) {
        document.documentElement.dataset.theme = theme;
        for (const selector of [".ev .time", ".group-hd", ".job.on small", ".code-head .lang"]) {
          const elem = el(selector);
          let bg = elem;
          while (getComputedStyle(bg).backgroundColor === "rgba(0, 0, 0, 0)") bg = bg.parentElement;
          const a = luminance(getComputedStyle(elem).color), b = luminance(getComputedStyle(bg).backgroundColor);
          ratios[theme+" "+selector] = (Math.max(a,b)+.05)/(Math.min(a,b)+.05);
        }
      }
      return {scenario,passed:Object.values(ratios).every(r => r >= 4.5) && !uncaught,ratios};
    }
    if (scenario==="ui_composer_fit") {
      const p = el("#prompt"), fits = context => p.value === "" && p.placeholder.includes(context) &&
        p.scrollHeight <= p.clientHeight + 1;
      await resize(390);
      const resumed = fits("接着问");
      el("#newConv").click();
      const fresh = fits("新对话");
      await resize(320);
      const narrow = fits("新对话");
      row(job.id).click();
      const switched = fits("接着问");
      await resize(1440);
      const wide = fits("接着问") && p.clientHeight <= 45;
      return {scenario,passed:resumed && fresh && narrow && switched && wide && !uncaught,resumed,fresh,narrow,switched,wide};
    }
    if (scenario==="ui_card_summary") {
      const button = () => el("#taskBoard [data-summary-job]");
      const ready = await until(()=>button()?.textContent === "只重试汇总",1500);
      if (!ready) return {scenario,passed:false,ready};
      const initial = el("#taskBoard").textContent.includes("任务已完成，汇总待补") && stateName(job)==="汇总待补";
      button().click();
      renderBoard(job);  // 轮询在请求返回前重画看板
      const blocked = button()?.disabled;
      button()?.click();
      row(other.id).click(); await until(()=>cur===other.id,1000);
      const hidden = el("#taskBoard").hidden;
      release(); await until(()=>pending===0,1000);
      const scoped = cur===other.id && calls===1 && submitted?.turn===1;
      row(job.id).click();
      const working = await until(()=>el("#taskBoard").textContent.includes("主持人正在汇总") && !button(),1500);
      Object.assign(job, {state:"done", summary_pending:false});
      renderBoard(job);
      const finished = !button() && !el("#taskBoard").textContent.includes("汇总待补");
      return {scenario,passed:!!(initial && blocked && hidden && scoped && working && finished && !uncaught),
        initial,blocked,hidden,scoped,working,finished,uncaught};
    }
    if (scenario==="ui_failed_worktree") {
      const card = {turn:1, agent:"codex", owner:"codex", task:"核对文件", state:"failed", iso:true,
        saved:"dir", saved_where:"保留的目录", merge_not_scheduled:true, observed_commit:"成员提交",
        included_in:"已核实的汇总提交"};
      renderBoard({mode:"collab", state:"partial", turns:1, board:[card]});
      const saved = el("#taskBoard").textContent;
      const checked = ["保留的目录", "未安排单独合并", "成员提交", "已包含在汇总版本", "已核实的汇总提交"].every(t => saved.includes(t));
      const clean = {turn:1, agent:"codex", owner:"codex", task:"核对文件", state:"done", iso:true,
        saved:"none", extra_dir:"报告目录", extra_files:"报告"};
      renderBoard({mode:"collab", state:"done", turns:1, board:[clean]});
      const extra = el("#taskBoard .tb-files").textContent.includes("分支没有新增改动");
      renderBoard({mode:"collab", state:"partial", turns:1, board:[{...clean, extra_unverified:true, cleanup_path_state:"missing"}]});
      const unknown = el("#taskBoard .tb-files").textContent;
      const detail = "Git 拒绝移除；复查时发现暂存删除：old.txt、未跟踪：报告.md";
      renderBoard({mode:"collab", state:"done", turns:1, board:[{...clean, cleanup_path:clean.extra_dir, cleanup_detail:detail}]});
      const classified = el("#taskBoard .tb-files").textContent;
      const host = "主持人交付待核实，最后核实的汇总提交 M，主持人目录仍保留";
      const member = "提交命令成功，已核实候选 A，分支核验失败";
      renderBoard({mode:"collab", state:"partial", turns:1, board:[{...card, state:"done", commit_succeeded:true,
        saved_error:member, merge_not_scheduled:false, host_recovery:host, host_cleanup_path:"host-work",
        host_cleanup_detail:"保留主持人报告"}]});
      const both = el("#taskBoard").textContent;
      const pending = {...clean, saved:"branch", saved_where:"member-branch", extra_dir:null,
        merge_pending:true, merge_conflict:"尚未尝试合并"};
      renderBoard({mode:"collab", state:"partial", turns:1, board:[pending]});
      const unattempted = !!el("#taskBoard .tb-card.warn") && el("#taskBoard .tb-files").textContent.includes("尚未尝试合并");
      const state = stateName({state:"partial",pending_directory_check:true});
      return {scenario, passed:!uncaught && checked && extra && state==="目录待核实" && unknown.includes("未找到") &&
        !unknown.includes("分支外的文件（") && classified.includes(detail) && !classified.includes("分支外的文件（") &&
        both.includes("已提交 · 交回待核实") && both.includes(member) && both.includes(host) &&
        both.includes("host-work") && both.includes("保留主持人报告") && unattempted};
    }
    if (scenario==="ui_dialogs") {
      row(job.id).querySelector('[data-act="del"]').click(); await pause(100);
      const shown = el("#dlg").open && el("#dlgOk").textContent === "删除" &&
        el("#dlg").textContent.includes("refs/roundtable/");
      el("#dlgCancel").click(); await pause(150);
      const cancelled = !el("#dlg").open && calls === 0 && !!row(job.id);
      row(job.id).querySelector('[data-act="del"]').click(); await pause(100);
      el("#dlgOk").click();
      const deleted = await until(() => calls === 1 && !row(job.id) && !pending, 1500);
      return {scenario,passed:!!(shown && cancelled && deleted && !uncaught),shown,cancelled,deleted};
    }
    if (scenario==="ui_dialog_queue") {
      let first, second;
      ui.confirm("A").then(v => first = v);
      ui.confirm("B").then(v => second = v);
      await until(() => el("#dlg").open, 500);
      const ordered = el("#dlgMsg").textContent === "A";
      el("#dlgOk").click();
      await until(() => first !== undefined, 500);
      const separate = first === true && second === undefined && el("#dlg").open && el("#dlgMsg").textContent === "B";
      if (el("#dlg").open) el("#dlgCancel").click();
      const cancelled = await until(() => second === false && !el("#dlg").open, 500);
      return {scenario,passed:ordered && separate && cancelled && !uncaught,ordered,separate,cancelled};
    }
    if (scenario==="ui_dialog_focus") {
      el("#prompt").focus();
      const wraps = reverse => {
        const key = new KeyboardEvent("keydown",{key:"Tab",shiftKey:reverse,bubbles:true,cancelable:true});
        document.activeElement.dispatchEvent(key);
        return document.activeElement.id;
      };
      const confirmation = ui.confirm("确认");
      await until(() => el("#dlg").open, 500);
      const confirmCycle = document.activeElement.id === "dlgOk" && wraps(false) === "dlgCancel" && wraps(true) === "dlgOk";
      el("#dlgCancel").click(); await confirmation;
      const input = ui.prompt("输入","原值");
      await until(() => el("#dlg").open, 500);
      const inputCycle = document.activeElement.id === "dlgInput" && wraps(true) === "dlgOk" && wraps(false) === "dlgInput";
      el("#dlgOk").click(); const value = await input;
      const restored = value === "原值" && document.activeElement === el("#prompt");
      return {scenario,passed:confirmCycle && inputCycle && restored && !uncaught,confirmCycle,inputCycle,restored};
    }
    if (scenario==="ui_drawer_left" || scenario==="ui_drawer_right") {
      const frame = window.frameElement;
      frame.style.width = "390px"; frame.style.height = "844px";
      const escape = () => document.activeElement.dispatchEvent(new KeyboardEvent("keydown",{key:"Escape",bubbles:true,cancelable:true}));
      const clickAt = (x,y) => document.elementFromPoint(x,y)?.click();
      const left = () => el("#app").classList.contains("sb-open"), right = () => !el("#inspector").hidden;
      el("#inspBtn").click();
      if (scenario==="ui_drawer_left") {
        el("#sbOpen").click();
        el("#settingsBtn").click(); await until(() => el("#settings").open, 500);
        escape();
        const behindSettings = el("#settings").open && left() && right();
        el('#setClose').click();
        escape(); const leftOnly = !left() && right();
        el("#sbOpen").click(); clickAt(380,340);
        const leftBackdrop = !left() && right();
        return {scenario,passed:behindSettings && leftOnly && leftBackdrop && !uncaught,behindSettings,leftOnly,leftBackdrop};
      }
      el("#attachBtn").click(); escape();
      const menuOnly = el("#attachMenu").hidden && right();
      escape(); const escaped = !right();
      if (!right()) el("#inspBtn").click();
      clickAt(20,340); const backdrop = !right();
      frame.style.width = "1440px";
      if (!right()) el("#inspBtn").click();
      escape(); clickAt(600,340);
      const docked = right() && getComputedStyle(el("#inspector")).position !== "absolute";
      return {scenario,passed:menuOnly && escaped && backdrop && docked && !uncaught,menuOnly,escaped,backdrop,docked};
    }
    if (scenario==="ui_chip_scope") {
      const attachment = {agent:"user",kind:"user",text:"📁 " + String.fromCharCode(96) +
        "D:/fixture/共同.png" + String.fromCharCode(96),ts:1};
      addEvent(attachment);
      if (!await until(()=>el(".att-img img"),600)) return {scenario,passed:false,reason:"no selected image preview"};
      el(".att-img").dispatchEvent(new MouseEvent("contextmenu",{bubbles:true,cancelable:true}));
      el('#fileMenu button[data-how="saveas"]').click();
      const saved = await until(()=>(stages.fileCalls || []).some(c=>
        c.how==="saveas" && c.conv===job.id && c.path==="D:/fixture/共同.png"), 500);
      el(".att-img").click();
      if (!await until(()=>stages.images.some(x=>x[1]==="2048"),500)) return {scenario,passed:false,reason:"no zoom"};
      row(other.id).click();
      await until(()=>localStorage.getItem("cur")===other.id && !pending,700);
      addEvent(attachment);
      release();
      const denied = await until(()=>el(".att-img .att-ph")?.title.includes("重新附加"),800);
      return {scenario,passed:!!(saved && denied && !el(".att-img img") && !el(".lightbox") &&
        stages.images.map(x=>x.join("/")).join(",")==="abc/480,abc/2048,def/480" && !uncaught),
        saved,denied,images:stages.images};
    }
    if (scenario==="ui_file_chips") {
      const chip = el('.file-chip[data-path]');
      chip.click();
      const called = how => (stages.fileCalls || []).some(c => c.how === how && c.path === chip.dataset.path && c.conv === job.id);
      const opened = await until(() => called("open"), 1500);
      chip.dispatchEvent(new MouseEvent("contextmenu", {bubbles:true, cancelable:true, clientX:20, clientY:20}));
      const items = all("#fileMenu button").map(b => b.textContent);
      const menu = items.join("|") === "打开|打开文件所在位置|另存为…|复制路径";
      el('#fileMenu button[data-how="reveal"]').click();
      const revealed = await until(() => called("reveal"), 1500);
      chip.dispatchEvent(new MouseEvent("contextmenu",{bubbles:true,cancelable:true}));
      el('#fileMenu button[data-how="saveas"]').click();
      const saved = await until(() => called("saveas"), 500);
      return {scenario,passed:!!(opened && menu && revealed && saved && !el("#fileMenu") && !uncaught),opened,items,revealed,saved};
    }
    if (scenario==="ui_login") {
      const pill = () => el('#pills .pill');
      const shown = await until(() => pill()?.classList.contains("need-login") && !!el("#pills .login-btn"), 2000);
      const warned = all('.toast[role="alert"]').some(t => t.textContent.includes("登录已失效"));
      el("#pills .login-btn").click();
      const cleared = await until(() => stages.loggedIn && pill() && !pill().classList.contains("need-login") &&
                                        !el("#pills .login-btn"), 15000);
      return {scenario,passed:!!(shown && warned && stages.loginOpened === 1 && cleared && !uncaught),
        shown,warned,opened:stages.loginOpened,checks:stages.checks,cleared};
    }
    if (scenario==="ui_answer_timeout") {
      el("#settingsBtn").click(); await until(() => el("#settings").open, 500);
      el('.set-nav [data-page="collab"]').click();
      const input = el("#setTimeout"), oldLimit = input.value;
      input.value = "0";
      const valid = input.checkValidity();
      el("#setSave").click();
      const saved = await until(() => stages.savedTimeout === 0 && !el("#setSave").disabled, 1000);
      el("#setClose").click(); el("#settingsBtn").click();
      const restored = await until(() => el("#settings").open && input.value === "0", 1000);
      return {scenario,passed:!!(oldLimit==="900" && valid && saved && restored && !uncaught),oldLimit,valid,saved,restored};
    }
    if (scenario==="ui_title_en") {
      await resize(1024);
      const title = el("#convTitle"), bar = el(".topbar"), buttons = all("#pills .login-btn");
      const tip = title.title, text = title.textContent;
      const rowTip = row(job.id).title, actionTip = row(job.id).querySelector('[data-act="del"]').title;
      const layout = bar.scrollWidth <= bar.clientWidth + 1 && title.clientWidth > 0 &&
        buttons.length === 4 && buttons.every(b => b.getBoundingClientRect().right <= innerWidth + 1);
      el("#newConv").click();
      await pause(50);
      return {scenario,passed:layout && text===job.title &&
        tip.toLowerCase()===job.title+" · click to rename" && title.title.toLowerCase()==="click to rename" &&
        rowTip===job.title && actionTip==="Delete" && !uncaught,layout,tip,rowTip,actionTip,idle:title.title};
    }
    if (scenario==="ui_inline_rename") {
      el("#convTitle").click(); await pause(50);
      const input = el(".title-edit");
      if (!input) return {scenario,passed:false,reason:"no input"};
      input.value = "inline-title";
      input.dispatchEvent(new KeyboardEvent("keydown",{key:"Enter",bubbles:true}));
      const ok = await until(() => calls === 1 && row(job.id)?.querySelector(".jt")?.textContent === "inline-title" &&
                                 el("#convTitle").textContent === "inline-title", 1500);
      return {scenario,passed:!!(ok && !el(".title-edit") && !uncaught),title:el("#convTitle").textContent};
    }
  }
  const bodyPresent = () => document.querySelector("#feed").textContent.includes(marker);
  const row = id => document.querySelector('.job[data-id="'+id+'"]');
  const pause = ms => new Promise(r => setTimeout(r,ms));
  async function until(predicate, timeout) {
    const end = performance.now()+timeout;
    do { if (predicate()) return true; await pause(20); } while (performance.now()<end);
    return predicate();
  }
  function snapshot() {
    const visible = selector => [...document.querySelectorAll(selector)]
      .filter(el=>el.getClientRects().length).map(el=>el.textContent.trim()).filter(Boolean);
    return {calls,cur:localStorage.getItem("cur"),body:bodyPresent(),
      selected:document.querySelector(".job.on")?.dataset.id || null,
      listed:!!row(target.id),title:row(target.id)?.querySelector(".jt")?.textContent,
      pinned:!!row(target.id)?.closest("#pinned"),stopEnabled:!document.querySelector("#stop").disabled,
      alerts:[...alerts,...visible('[role=alert]')],status:visible('[role=status],[aria-live]:not([role=alert])'),uncaught};
  }
  function valid(s) {
    const expectedCalls = retryCase ? 2 : scenario === "cancel" ? 0 : 1;
    if (s.uncaught || s.calls !== expectedCalls) return false;
    const kept = s.body && s.selected === job.id && s.cur === job.id;
    const noCurrent = !s.body && !s.selected && s.cur === null;
    const msg = [...s.alerts,...s.status].join(" ").trim();
    if (scenario === "cancel") return kept && s.listed && s.alerts.length===0;
    if (["success","double","other_success","sidebar_cross_click"].includes(scenario))
      return !s.listed && s.alerts.length===0 && (target===job ? noCurrent : kept);
    if (reconcile && !stages.keptBeforeRead) return false;
    if (missing)
      return (target===job ? noCurrent : kept) && !s.listed && /不存在|not found/i.test(msg);
    if (retryCase) return stages.retryReady && !s.listed && noCurrent;
    if (scenario==="stop_success") return stages.keptBeforeRead && kept && s.listed && !s.stopEnabled &&
      !s.alerts.length && document.querySelector("#feed").textContent.includes(terminalMessage);
    if (scenario === "rename_double") return kept && s.listed && s.title==="new-title" && !s.alerts.length;
    if (scenario === "pin_double") return kept && s.listed && s.pinned && !s.alerts.length;
    if (!(kept && s.listed && msg) || /undefined|\[object Object\]/i.test(msg)) return false;
    if (action==="rename" && s.title!==job.title) return false;
    if (action==="pin" && s.pinned) return false;
    if (action==="stop" && !s.stopEnabled) return false;
    if (scenario==="conflict") return msg.includes("record busy");
    if (scenario==="stop_error") return msg.includes("cancel unavailable");
    if (scenario==="legacy_list_offline") return /重试|再试|retry|try again/i.test(msg);
    if (scenario==="rename_invalid") return msg.includes("title 必须是字符串");
    if (scenario==="pin_invalid") return msg.includes("pinned 必须是布尔值");
    if (scenario==="rejected_with_error") return msg.includes("delete refused");
    if (scenario==="plain500") return /storage unavailable|500/i.test(msg);
    if (["storage","other_storage"].includes(scenario)) return msg.includes("storage unavailable");
    return /失败|拒绝|无法|错误|网络|重试|fail|reject|network|retry/i.test(msg);
  }
  return {run:async () => {
    if (scenario==="list_retry") {
      const retry=document.querySelector("#retryJobs");
      const offered=await until(()=>retry && !retry.hidden,1000);
      retry?.click();
      const restored=await until(()=>bodyPresent() && row(job.id)?.classList.contains("on"),1000);
      return {scenario,passed:!!(offered && restored && retry.hidden && !uncaught)};
    }
    if (!await until(()=>bodyPresent() && row(job.id)?.classList.contains("on") &&
        row(other.id) && !pending && performance.now()-changed>=80,3000))
      throw Error("fixture did not open current job");
    const initialLists = lists;
    if (workflowCase) {
      const el = s=>document.querySelector(s), mode = m=>el('[data-m="'+m+'"]').click();
      const rounds=el("#rounds"), prompt=el("#prompt");
      if (scenario==="decision_resume_en") {
        const waiting = "Awaiting your decision";
        const restored = el(".modes .on").dataset.m==="review" && rounds.value===largeRounds &&
          el("#lead").value==="codex" && !el('#targets input[value="deepseek"]').checked &&
          el('select.role[data-k="codex"]').value==="测试" && el('select.model[data-k="codex"]').value==="model-b" &&
          !el("#write").checked;
        const status = row(job.id).innerText.includes(waiting) && el("#convMode").innerText.includes(waiting) &&
          prompt.placeholder.includes("decision") && el("#feed").innerText.includes(decisionQuestion) &&
          el("#feed").innerText.includes("agreed to draft T1-R2-codex") &&
          el("#feed").innerText.includes("17 rebuttal rounds");
        rounds.value="19"; row(job.id).click();
        await until(()=>!pending,1000);
        prompt.value="选第二个"; el("#f").requestSubmit();
        await until(()=>submitted,1000);
        return {scenario,passed:!!(restored && status && submitted?.conv===job.id &&
          submitted.mode==="review" && submitted.rounds===19 && submitted.prompt==="选第二个"),restored,status};
      }
      mode("review"); rounds.value=largeRounds;
      const reviewLabel=el("#roundsBox").innerText.includes("审查轮数");
      mode("debate");
      const debateLabel=el("#roundsBox").innerText.includes("反驳轮数");
      const preserved=rounds.value===largeRounds;
      el("#tplBtn").click(); await until(()=>!el("#tplMenu").hidden,1000);
      el('#tplMenu [data-act="save"]').click(); await until(()=>templates.length,1000);
      rounds.value="11"; el("#tplBtn").click(); await until(()=>!el("#tplMenu").hidden,1000);
      el('#tplMenu [data-tpl="0"]')?.click();
      const restored=rounds.value===largeRounds;
      prompt.value="继续";
      for (const bad of ["0","-1","2.5","1e2",""]) {
        rounds.value=bad; el("#f").requestSubmit(); await pause(10);
        if (submitted) return {scenario,passed:false,bad};
      }
      rounds.value=largeRounds; el("#f").requestSubmit(); await until(()=>submitted,1000);
      return {scenario,passed:!!(reviewLabel && debateLabel && preserved && restored &&
        templates[0]?.rounds===largeRounds && submitted?.rounds===largeRounds),reviewLabel,debateLabel,preserved,restored};
    }
    if (scenario.startsWith("ui_")) return await uiCase();
    if (scenario==="poll_missing") {
      const cleared=await until(()=>!bodyPresent() && !row(job.id) && !localStorage.getItem("cur"),2500);
      await pause(1600);
      return {scenario,passed:cleared && detailReads===2 && !uncaught &&
        document.querySelector("#pollStatus").textContent.includes("不存在")};
    }
    if (scenario.startsWith("send_")) {
      const el = s => document.querySelector(s);
      const type = text => {
        el("#prompt").value=text;
        el("#prompt").dispatchEvent(new Event("input"));
      };
      if (scenario==="send_new") el("#newConv").click();
      type("first draft");
      if (scenario.startsWith("send_path")) {
        const add = path => {
          el("#pathInput").value = path;
          el("#pathInput").dispatchEvent(new KeyboardEvent("keydown",{key:"Enter",bubbles:true}));
        };
        add(localPath);
        if (scenario === "send_path_alias") {
          add('"'+localPath+'"');
          release();
          const settled = await until(()=>!pending && el("#chips a[data-p]"),1000);
          const visible = el("#chips").querySelectorAll("a[data-p]").length;
          el("#f").requestSubmit();
          const finished = await until(()=>!el("#send").disabled,1000);
          return {scenario,passed:!!(settled && finished && visible===1 && submitted?.paths?.length===1 &&
            submitted.paths[0]===localPath && !uncaught),visible,paths:submitted?.paths};
        }
        if (scenario === "send_path_removed") {
          // 校验还挂着时点 × 移除：发送不再等它，也不带上它
          el("#f").requestSubmit();
          await until(()=>stages.checkStarted,1000);
          el("#chips a[data-p]").click();
          const sent = await until(()=>submitted && !el("#send").disabled,1000);
          release();
          await until(()=>!pending,1000);
          await pause(50);
          return {scenario,passed:!!(sent && submitted.paths.length===0 &&
            !el("#chips").textContent.includes(localPath) && !uncaught),paths:submitted?.paths};
        }
        if (scenario === "send_path_again") {
          release();
          el("#f").requestSubmit();
          if (!await until(()=>submitted,1000)) throw Error("missing first submission");
          const firstPaths = submitted.paths;
          add(localPath);
          releaseRun();
          const finished = await until(()=>!el("#send").disabled,1000);
          const retained = el("#chips").textContent.includes(localPath);
          submitted = null;
          type("second draft");
          el("#f").requestSubmit();
          const sentAgain = await until(()=>submitted && !el("#send").disabled,1000);
          return {scenario,passed:!!(finished && retained && sentAgain && firstPaths.length===1 &&
            firstPaths[0]===localPath && submitted.paths.length===1 && submitted.paths[0]===localPath && !uncaught),
            retained,firstPaths,secondPaths:submitted?.paths};
        }
        el("#f").requestSubmit();
        await pause(0);
        const waited = !!stages.checkStarted && !submitted;
        const nextPath = "C:/fixture/next";
        if (scenario === "send_path") add(nextPath);
        release();
        const finished = await until(()=>!el("#send").disabled,1000);
        const chips = el("#chips").textContent;
        const ok = scenario==="send_path_failed" ?
          !submitted && el("#prompt").value==="first draft" && [...alerts,chips].join(" ").includes("fixture path missing") :
          submitted?.paths?.length===1 && submitted.paths[0]===localPath && chips.includes(nextPath) && !chips.includes(localPath);
        return {scenario,passed:!!(waited && finished && ok && !uncaught),waited,paths:submitted?.paths,chips};
      }
      if (scenario.startsWith("send_upload")) {
        const dt = new DataTransfer();
        dt.items.add(new File(["x"],"test.txt"));
        el("#file").files = dt.files;
        el("#file").dispatchEvent(new Event("change"));
        el("#f").requestSubmit();
        const waiting = await until(()=>stages.uploadStarted,1000) && !submitted;
        if (scenario === "send_upload_removed") {
          el("#chips a[data-i]").click();
          const sent = await until(()=>submitted && !el("#send").disabled,1000);
          release();
          await until(()=>!pending,1000);
          await pause(50);
          return {scenario,passed:!!(waiting && sent && submitted.files.length===0 &&
            !el("#chips").textContent.trim() && !uncaught),files:submitted?.files};
        }
        release();
        const finished = await until(()=>!el("#send").disabled,1000);
        const ok = scenario==="send_upload_failed" ?
          !submitted && el("#prompt").value==="first draft" && el("#chips").textContent.includes("失败")
          : submitted?.files?.length===1 && submitted.files[0]==="uploads/test.txt" && !el("#chips").textContent.trim();
        return {scenario,passed:!!(waiting && finished && ok && !uncaught)};
      }
      el("#f").requestSubmit();
      if (!await until(()=>submitted,1000)) throw Error("missing submission");
      if (scenario==="send_switch" || scenario==="send_switch_back") row(other.id).click();
      if (scenario==="send_switch_back") {
        row(job.id).click();
        if (!await until(()=>bodyPresent() && el("#stop").disabled,1000))
          throw Error("did not reload the completed first turn");
      }
      type("next draft");
      release();
      const finished = await until(()=>!el("#send").disabled,1000);
      const expected = scenario==="send_switch" ? other.id : job.id;
      if (scenario==="send_switch_back") {
        const running = await until(()=>!el("#stop").disabled,2500);
        job.state = "done";
        const ended = await until(()=>el("#stop").disabled && el("#feed").textContent.includes(terminalMessage),2500);
        return {scenario,passed:!!(finished && running && ended && localStorage.getItem("cur")===job.id &&
          el("#prompt").value==="next draft" && !uncaught),running,ended};
      }
      return {scenario,passed:!!(finished && localStorage.getItem("cur")===expected &&
        el("#prompt").value==="next draft" && !uncaught)};
    }
    if (modelCase) {
      const dual=["models_default","models_alias"].includes(scenario);
      const controls=dual ? document.querySelector("select.fam") && document.querySelector("select.lvl")
                          : document.querySelector("select.model");
      document.querySelector("#prompt").value="fixture";
      document.querySelector("#f").requestSubmit();
      await until(()=>alerts.length>0,1000);
      const value=submitted?.models?.antigravity;
      const validValue=scenario==="models_empty" ? submitted && !("antigravity" in submitted.models)
        : modelFixture.models.includes(value) && value===(scenario==="models_custom"?"custom":modelFixture.default_model);
      return {scenario,passed:!!(controls && validValue && !uncaught && alerts.some(s=>s.includes("HTTP 500"))),value};
    }
    const button = action==="stop" ? document.querySelector("#stop") :
      row(target.id).querySelector('[data-act="'+action+'"]');
    button.click();
    if (double) {
      if (!await until(()=>calls>0,1000)) throw Error("first request never sent");
      if (scenario==="sidebar_cross_click") row(target.id).querySelector('[data-act="rename"]').click();
      else button.click();
      release();
    }
    if (reconcile || scenario==="stop_success") {
      const reading = await until(()=>waitingForRead,3500);
      const s = snapshot();
      stages.keptBeforeRead = reading && s.body && s.cur===job.id && s.selected===job.id &&
        (scenario!=="stop_success" || s.stopEnabled);
      resumeRead();
    }
    if (retryCase) {
      stages.retryReady = await until(()=>{
        const s = snapshot();
        return !pending && calls===1 && s.listed && s.body && s.cur===job.id && s.selected===job.id &&
          [...s.alerts,...s.status].some(text=>text.includes("record locked"));
      },1500);
      stages.callsBeforeRetry = calls;
      retrying = true;
      row(target.id)?.querySelector('[data-act="del"]')?.click();
    }
    // Require the expected UI outcome, completed fixture fetches and a quiet DOM.
    // Failed outcomes are recorded only after the observation deadline.
    const passed = await until(() => {
      const expectedRefresh = missing || double || ["success","other_success"].includes(scenario);
      return (!expectedRefresh || lists>initialLists) && !pending && performance.now()-changed>=100 &&
        (scenario!=="cancel" || confirms===1) && valid(snapshot());
    },2000);
    return {scenario,...snapshot(),stages,refreshes:lists-initialLists,passed};
  }};
})();
</script>
"""
RUNNER = """
<!doctype html><meta charset=utf-8><title>Sidebar regression</title>
<h1>侧栏与停止操作回归</h1><pre id=output>运行中</pre><script>
(async () => {
  const rows=[];
  for (const name of CASES) {
    const frame=document.createElement("iframe");
    const loaded=new Promise(r=>frame.onload=r);
    frame.src="/case?"+name; document.body.append(frame);
    try { await loaded; rows.push(await frame.contentWindow.fixtureRun()); }
    catch(e) { rows.push({scenario:name,harnessError:String(e),passed:false}); }
    frame.remove();
  }
  document.querySelector("#output").textContent=JSON.stringify(rows,null,2);
  await fetch("/result",{method:"POST",body:JSON.stringify(rows)});
})();
</script>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/":
            html = RUNNER.replace("of CASES", "of " + json.dumps(CASES))
        elif url.path.startswith("/static/"):
            # 页面拆成了 index.html + app.js / app.css / vendor，测试服务器照原样提供这些文件
            base = (ROOT / "static").resolve()
            target = (base / url.path[len("/static/"):]).resolve()
            types = {".js": "application/javascript", ".css": "text/css", ".woff2": "font/woff2"}
            if base not in target.parents or not target.is_file() or target.suffix not in types:
                return self.send_error(404)
            data = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", types[target.suffix])
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        elif url.path == "/case" and url.query in CASES:
            html = PAGE.read_text(encoding="utf-8").replace("</head>", BOOT + "</head>")
            if url.query.endswith("_en"):
                html = html.replace("__ROUNDTABLE_LANG__", "en")
            html = html.replace("</body>", "<script>window.fixtureRun=fixture.run;</script></body>")
        else:
            return self.send_error(404)
        nonce = secrets.token_urlsafe(24)
        html = html.replace("__ROUNDTABLE_NONCE__", nonce).replace("<script>", f'<script nonce="{nonce}">')
        data = html.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Security-Policy",
                         f"default-src 'none'; script-src 'self' 'nonce-{nonce}'; style-src 'self' 'unsafe-inline'; "
                         "font-src 'self'; frame-src 'self'; connect-src 'self'; img-src data:")
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        if self.path != "/result":
            return self.send_error(404)
        try:
            lengths = self.headers.get_all("Content-Length", [])
            if len(lengths) != 1 or not (lengths[0].isascii() and lengths[0].isdigit()):
                raise ValueError()
            length = int(lengths[0])
            if not 0 < length <= 32768:
                raise ValueError()
            self.connection.settimeout(3)
            data = self.rfile.read(length)
            if len(data) != length:
                raise ValueError()
            rows = json.loads(data)
            if not isinstance(rows, list) or any(
                not isinstance(r, dict) or type(r.get("passed")) is not bool for r in rows
            ) or [r.get("scenario") for r in rows] != CASES:
                raise ValueError()
        except (ValueError, TimeoutError):
            return self.send_error(400)
        self.send_response(204)
        self.end_headers()
        self.wfile.flush()
        self.server.results = rows
        self.server.finished.set()


def run_browser(browser, url, extra):
    candidates = [browser] if browser else [
        shutil.which("chrome"), shutil.which("chromium"), shutil.which("msedge"),
        Path(os.environ.get("ProgramFiles", "")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("ProgramFiles(x86)", "")) / "Microsoft/Edge/Application/msedge.exe",
    ]
    exe = next((p for p in candidates if p and Path(p).is_file()), None)
    if exe is None:
        raise OSError("未找到浏览器，请用 --browser 指定可执行文件路径")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
        cmd = [str(exe), "--headless=new", "--disable-gpu", "--disable-extensions",
               "--no-first-run", "--disable-background-networking", "--no-proxy-server",
               "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
               "--user-data-dir=" + profile, "--virtual-time-budget=90000", *extra, "--dump-dom", url]
        result = subprocess.run(cmd, capture_output=True, timeout=90,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode:
            raise OSError(result.stderr.decode(errors="replace")[-500:])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--browser")
    parser.add_argument("--browser-arg", action="append", default=[])
    args = parser.parse_args()
    print(f"测试对象：{ROOT}", file=sys.stderr, flush=True)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.finished = threading.Event()
        server.results = None
        url = f"http://127.0.0.1:{server.server_port}/"
        print(url, flush=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            if args.headless:
                run_browser(args.browser, url, args.browser_arg)
            if not server.finished.wait(2 if args.headless else 120):
                raise TimeoutError("未收到完整的浏览器结果")
        except (OSError, subprocess.TimeoutExpired) as error:
            print(error)
            return 2
        finally:
            server.shutdown()
            thread.join()
        rows = server.results
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        if any("harnessError" in r for r in rows):
            return 2
        return 0 if all(r["passed"] for r in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
