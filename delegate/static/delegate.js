// Delegate console. The session lives only in this page's memory and travels
// in the Authorization header. Nothing is stored in the browser. The page
// renders server snapshots and never infers state or allowed actions itself.
(function () {
  'use strict';
  var session = null, caps = null, current = null, timer = null, pre = null, planDirty = false;
  var snap = null, stream = null, reportText = '', view = 'console', team = null, teamVersion = 0;
  // gen changes whenever the detail page changes hands; a callback that started under another
  // value belongs to a page that is gone. shown is the snapshot now on screen, as text.
  var gen = 0, retries = 0, lastQuick = 0, shown = '', sending = false, creating = false, pendingKeys = {};
  var resumeTo = null, planDraft = null, expiryTimer = null, sessionEnds = 0, askedReset = false;
  var OFFLINE = '无法连接本机服务，请求未确认送达。再点一次会重发同一请求，不会重复执行。';
  var TOOLS = ['claude', 'codex', 'antigravity', 'grok', 'openai'];
  var PRESETS = { default: '默认团队', all_claude: '全 Claude', all_codex: '全 Codex', all_antigravity: '全 Antigravity (Gemini)', claude_plan_codex_exec: 'Claude 规划 + Codex 执行' };
  var $ = function (id) { return document.getElementById(id); };
  var PATTERN_NAMES = {
    auto: '自动 · Auto', pipeline: '串行 · Pipeline', parallel: '并行 · Parallel',
    routing: '路由 · Routing', supervisor: '主管 · Supervisor', handoff: '交接 · Handoff',
    group_chat: '群聊 · Group Chat', blackboard: '黑板 · Blackboard', magentic: '动态规划 · Magentic'
  };
  var decisionNotes = {};          // note being typed for an open question, by delegation/task/attempt
  var REASONS = {
    needs_p2_review: '需 P2 验收', supervisor_needs_strict: '主管模式须选「每个任务都验收」', needs_p2_coordination: '需 P2 协调',
    slots_short: '团队槽位不足', coordination_off: '当前团队未开启协调',
    conflicts_with_strict: '与 strict 验收策略冲突', capability_unverified: '工具未通过验证',
    model_evidence_missing: '缺少实际模型证据来源', review_needs_p2: '验收需 P2'
  };
  var STATUS = {
    planning: '规划中', awaiting_approval: '等待你批准计划', running: '运行中',
    needs_attention: '需要处理', synthesizing: '汇总中', done: '已完成', failed: '失败',
    canceling: '正在取消', canceled: '已永久取消', interrupted: '已中断'
  };
  var TASK = { pending: '等待中', running: '执行中', done: '已完成', failed: '失败', blocked: '受阻', canceled: '已取消', skipped: '已跳过',
               awaiting_review: '待验收', reviewing: '验收中', redo: '待返工' };
  // P2 acceptance. Only a Coordinator pass reads "已验收"; a result exempt by policy stays "免审".
  var VERDICT = { passed: '已验收', unverified: '未验证', unapproved: '未通过' };
  var REVIEW_REASON = { review_failed: '验收调用失败', review_invalid: '验收答复无法识别', review_interrupted: '验收被中止',
                        review_rejected: '验收拒绝了这份结果', redo_exhausted: '返工后仍未通过', early_synthesis: '提前汇总时尚未验收',
                        review_canceled: '验收已由你取消', review_input_unavailable: '结果文件不可读，无法送审',
                        review_input_too_large: '结果超过送审上限，没有送审' };
  function verdictNote(t) {
    if (t.verdict === 'passed') return '已验收' + (t.redo_used ? '（经过一次返工）' : '');
    if (t.verdict !== 'unverified' && t.verdict !== 'unapproved') return '免审';
    var why = REVIEW_REASON[t.reason] || t.reason || '没有可用的验收结论';
    var said = t.verdict === 'unapproved' && t.review && t.review.feedback
      ? '。验收意见：' + t.review.feedback.replace(/[\s。.！!]+$/, '') : '';
    return why + said + '。结果未放行';
  }
  STATUS.stopping = '正在中止'; STATUS.draining = '正在收尾并冻结';
  var WAIT = { dependency: '等待上游', slot: '等待槽位', concurrency: '等待并发名额', budget: '预算不足', scarce_budget: '稀缺额度不足', capability: '工具能力失效，需重新验证', review_queue: '等待验收名额', coordination: '等待本轮协调结束', proposal: '等待追加任务的预览' };
  var READ_MODES = { copy: '只读副本（工具直接读文件）', text: '纯文本内联（平台提取文本发送）' };
  var READ_MODE_HINTS = {
    copy: '材料读取方式：平台复制一份只读文件，由执行任务的 AI 自己打开查看。适合代码项目或文件较多的情况，不会改动原文件。',
    text: '材料读取方式：平台提取文件内容，直接放进提示词，AI 不接触文件。适合少量文本，最多发送 256 KiB，超出部分会截断。'
  };

  function api(method, path, body, key) {
    var headers = {};
    if (session) headers.Authorization = 'Bearer ' + session;
    if (body) { headers['Content-Type'] = 'application/json'; headers['Idempotency-Key'] = key || crypto.randomUUID(); }
    return fetch(path, { method: method, headers: headers, credentials: 'omit',
                         body: body ? JSON.stringify(body) : undefined })
      .then(function (r) {
        return r.json().then(function (data) {
          if (r.status === 401 && session) { session = null; login(true); }
          // An action on the open delegation that finds nothing there: look once, and if the
          // delegation itself is gone (deleted from somewhere else) say so and take its actions away.
          // A finished delegation is not listened to, so this is where the page finds out.
          if (r.status === 404 && current && path.indexOf('/api/delegate/' + current + '/') === 0) {
            var missing = current;
            refresh().then(function (state) { if (missing === current && state === 'gone') gone(); });
          }
          return { status: r.status, data: data };
        });
      });
  }
  // One Idempotency-Key per thing the user did. It is kept while the answer is unknown, so a
  // second click after a lost connection is the same request and the service answers it once.
  function send(path, body) {
    var sig = path + '\n' + JSON.stringify(body);
    var key = pendingKeys[sig] || (pendingKeys[sig] = crypto.randomUUID());
    return api('POST', path, body, key).then(function (res) { delete pendingKeys[sig]; return res; });
  }
  var ERRORS = {
    REVISION_CONFLICT: '委派状态已变化，这次操作没有执行。页面已更新，请核对后再试',
    STATE_NOT_ALLOWED: '当前状态下不能执行这个操作',
    PLAN_DIGEST_STALE: '计划已变化，请核对后再批准',
    PREFLIGHT_STALE: '预检已过期或已被使用，请重新预检',
    SNAPSHOT_CHANGED: '材料在预检之后发生了变化，请重新预检',
    CAPABILITY_UNVERIFIED: '所需工具尚未通过能力验证',
    BUDGET_INSUFFICIENT: '调用预算不足，请先增额',
    SCARCE_BUDGET_INSUFFICIENT: '稀缺调用额度不足，请先增额',
    CONCURRENCY_FULL: '并发名额已满，请稍后再试',
    IDEMPOTENCY_CONFLICT: '同一请求的内容前后不一致，请刷新页面后重试',
    NO_USABLE_RESULT: '没有可用的任务结果，无法汇总',
    PROPOSAL_EXPIRED: '这条建议所依据的情况已经变化，请放弃它',
    PROPOSAL_NOT_APPLICABLE: '所选的建议已不能应用，请重新选择',
    NOT_READY: '服务正在启动或重启，请稍候',
    NOT_FOUND: '没有找到，可能已被删除',
    CONFIG_CORRUPT: '团队配置文件已损坏',
    ARTIFACT_CORRUPT: '产物文件缺失，或与登记的摘要不符，不予提供',
    INTERNAL_ERROR: '服务内部出错，详情见服务日志',
    UNAUTHENTICATED: '登录已失效'
  };
  var DETAILED = { PLAN_INVALID: '计划或参数不符合规则', BAD_REQUEST: '请求内容有误' };   // the server's sentence names the field
  function codeOf(res) { return (res.data && res.data.error && res.data.error.code) || ''; }
  function message(res) {
    var e = res.data.error || {}, code = e.code || String(res.status);
    if (ERRORS[code]) return ERRORS[code] + '（' + code + '）';
    if (DETAILED[code]) return DETAILED[code] + '：' + (e.message || '') + '（' + code + '）';
    return code + '：' + (e.message || '请求未被受理');
  }
  function show(id) {
    if (isExpanded()) expand(false);
    document.body.classList.toggle('locked', id === 'login');
    if ($(id).hidden) window.scrollTo(0,0);
    ['login', 'console', 'new', 'detail', 'settings'].forEach(function (n) { $(n).hidden = n !== id; }); }
  function el(tag, text) { var n = document.createElement(tag); if (text != null) n.textContent = text; return n; }

  // ---- header links to the local documents the service can serve (delegate_docs); none in the packaged app
  function loadDocs() {
    fetch('/api/docs', { credentials: 'omit' }).then(function (r) { return r.ok ? r.json() : { docs: [] }; }).then(function (d) {
      var box = $('docs'); box.textContent = '';
      (d.docs || []).forEach(function (doc) {
        var a = el('a', doc.label);
        a.href = doc.href; a.title = doc.title; a.target = '_blank'; a.rel = 'noopener noreferrer';
        box.appendChild(a);
      });
      box.hidden = !box.children.length;
    }).catch(function () {});
  }

  // ---- header quota (D37): the tightest of each tool's main windows; the rest on hover
  var usage = {}, usageBusy = false;
  var CAP_MARKS = {
    claude: function (g) { for (var i = 0; i < 12; i++) { var p = svgEl('path', { d: 'M11.4 12.3 10.9 1.6Q12 .5 13 1.6L12.7 12.3Z', fill: 'currentColor', stroke: 'none', transform: 'rotate(' + 30 * i + ' 12 12)' }); g.appendChild(p); } },
    codex: function (g) { for (var i = 0; i < 6; i++) g.appendChild(svgEl('path', { d: 'M6.6 12.1V6.7a5.35 5.35 0 0 1 9.97-2.7M6.6 8.9l5.4-3.12 5.4 3.12', 'stroke-width': '1.58', transform: 'rotate(' + 60 * i + ' 12 12)' })); },
    antigravity: function (g) { g.appendChild(svgEl('path', { d: 'M1 21 10.5 3.5Q12 .75 13.5 3.5L23 21h-5.2l-7.1-4.5 2.1-3.9 2.5 1.6L12 8 5.4 21Z', fill: 'currentColor', stroke: 'none' })); }
  };
  function svgEl(tag, attrs) {
    var n = document.createElementNS('http://www.w3.org/2000/svg', tag);
    Object.keys(attrs || {}).forEach(function (k) { n.setAttribute(k, attrs[k]); });
    return n;
  }
  function capMark(tool, size) {
    var svg = svgEl('svg', { viewBox: '0 0 24 24', width: size, height: size, 'aria-hidden': 'true' });
    if (CAP_MARKS[tool]) CAP_MARKS[tool](svg); else svg.appendChild(svgEl('circle', { cx: 12, cy: 12, r: 7, fill: 'currentColor', stroke: 'none' }));
    return svg;
  }
  function capLeft(u) {
    var main = (u.windows || []).filter(function (w) { return w.main; });
    return main.length ? Math.min.apply(null, main.map(function (w) { return w.left; })) : null;
  }
  function capTone(n) { return n <= 10 ? ' low' : n <= 25 ? ' mid' : ''; }
  function capReset(w) {
    if (w.resets_at) {
      var d = new Date(w.resets_at * 1000), same = d.toDateString() === new Date().toDateString();
      return d.toLocaleString('zh-CN', same ? { hour: '2-digit', minute: '2-digit' } : { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' });
    }
    return w.resets ? w.resets.replace(/\s*\([^)]*\)\s*$/, '') : '';
  }
  var CAP_LOGIN = { claude: 'claude auth login', codex: 'codex login', antigravity: 'agy login' };   // the command that signs the tool's CLI in again
  function capOut(u) { return u.error === 'not_logged_in'; }
  function renderUsage() {
    var box = $('caps'), tools = Object.keys(usage).filter(function (t) { return capOut(usage[t]) || capLeft(usage[t]) != null; });
    box.hidden = !tools.length; box.replaceChildren();
    if (!tools.length) return;
    var btn = el('button'), pop = el('div'); btn.type = 'button'; btn.className = 'cap-btn'; btn.setAttribute('aria-label', '剩余额度，点击刷新');
    pop.className = 'cap-pop'; pop.setAttribute('role', 'tooltip');
    var head = el('div', '剩余额度'); head.className = 'cap-head'; pop.appendChild(head);
    tools.forEach(function (t) {
      var u = usage[t], n = capLeft(u), chip = el('span');
      if (capOut(u)) {   // no login, so no reading: say so instead of dropping the tool from the bar
        chip.className = 'cap cap-' + t + ' out'; chip.appendChild(capMark(t, 15)); chip.appendChild(el('b', '未登录')); btn.appendChild(chip);
        var ob = el('div'), on = el('div'), ot = el('div', '本机的 ' + toolName(t) + ' 命令行没有登录，读不到额度，委派给它的调用也会失败。'
          + (CAP_LOGIN[t] ? '在终端运行 ' + CAP_LOGIN[t] + ' 登录后，点击顶栏刷新。' : '登录后点击顶栏刷新。'));
        ob.className = 'cap-tool cap-' + t; on.className = 'cap-name'; ot.className = 'cap-out';
        on.appendChild(capMark(t, 14)); on.appendChild(el('span', toolName(t))); on.appendChild(el('i', '未登录'));
        ob.appendChild(on); ob.appendChild(ot); pop.appendChild(ob);
        return;
      }
      chip.className = 'cap cap-' + t + capTone(n) + (u.stale ? ' stale' : '');
      chip.appendChild(capMark(t, 15)); chip.appendChild(el('b', n + '%')); btn.appendChild(chip);
      var block = el('div'), name = el('div'); block.className = 'cap-tool cap-' + t; name.className = 'cap-name';
      name.appendChild(capMark(t, 14)); name.appendChild(el('span', toolName(t))); if (u.stale) name.appendChild(el('i', '上次读数'));
      block.appendChild(name);
      var grouped = u.windows.every(function (w) { return w.name; });   // every window named: names become sub-headings
      u.windows.forEach(function (w, i) {
        if (grouped && (!i || u.windows[i - 1].name !== w.name)) { var g = el('div', w.name); g.className = 'cap-group'; block.appendChild(g); }
        var row = el('div'), bar = el('span'), fill = el('i'), reset = capReset(w);
        row.className = 'cap-row' + capTone(w.left); bar.className = 'cap-bar'; fill.style.width = w.left + '%'; bar.appendChild(fill);
        row.appendChild(el('span', (w.key === '5h' ? '5 小时' : '每周') + (w.name && !grouped ? ' · ' + w.name : '')));
        row.appendChild(bar); row.appendChild(el('b', w.left + '%')); row.appendChild(el('em', reset ? reset + ' 重置' : ''));
        block.appendChild(row);
      });
      pop.appendChild(block);
    });
    var foot = el('div', '顶栏显示最紧的一项限额，点击可刷新。读数来自本机各工具的当前登录，只作参考，不影响预检与调度。'); foot.className = 'cap-foot'; pop.appendChild(foot);
    btn.addEventListener('click', function () { refreshUsage(true); });
    box.appendChild(btn); box.appendChild(pop);
  }
  function refreshUsage(force) {
    if (usageBusy || !session) return;
    usageBusy = true; $('caps').classList.add('busy');
    api('GET', '/api/delegate/usage' + (force ? '?refresh=1' : '')).then(function (r) {
      if (r.status !== 200) return false;
      usage = r.data.tools || {}; renderUsage();
      return !!(r.data.pending && r.data.pending.length);   // slower tools are still being read: ask again for them
    }).catch(function () { return false; }).then(function (more) {
      usageBusy = false;
      if (more) { setTimeout(function () { refreshUsage(false); }, 600); return; }
      $('caps').classList.remove('busy');
    });
  }
  setInterval(function () { if (!document.hidden) refreshUsage(false); }, 180000);

  function conn(text) {
    $('conn').classList.toggle('on', text === '已连接');
    if (session && sessionEnds && sessionEnds - Date.now() < 120000) text += ' · 登录即将到期';
    $('conn').textContent = text;
  }

  // ---- login
  function login(expired) {
    // A session that ran out is no reason to lose the place: remember the page that was open,
    // and a plan edit that had not been previewed yet. Both stay in this page's memory only.
    if (expired === true && current) {
      resumeTo = { id: current, view: view };
      if (planDirty) planDraft = { id: current, text: $('d-plan-json').value };
    }
    clearTimeout(expiryTimer); sessionEnds = 0;
    stopPolling(); clearDetail(); current = null; clearTimeout(settingsTimer);
    ['team', 'ask', 'rebind', 'library', 'atlas', 'paths'].forEach(function (id) { if ($(id).open) $(id).close(); });
    show('login');
    $('login-retry').hidden = true;
    $('login-hint').textContent = resumeTo ? '登录已到期，请重新确认。确认后回到刚才的委派。' :
      expired === true ? '登录已到期，请重新确认。' : '等待确认';
    api('POST', '/api/session/request', {}).then(function (res) {
      if (res.status === 503) { whyNotReady(); return; }
      if (res.status !== 200) { loginFailed('暂时无法申请登录'); return; }
      $('login-code').textContent = res.data.request_id;
      var deadline = Date.now() + res.data.expires_in * 1000;
      (function poll() {
        if (Date.now() > deadline) { loginFailed('登录编号已过期'); return; }
        api('POST', '/api/session/claim', { request_id: res.data.request_id, challenge: res.data.challenge })
          .then(function (claim) {
            if (claim.status === 200) { session = claim.data.session; watchSession(claim.data.expires_in); start(); }
            else if (claim.status === 202) { setTimeout(poll, 1000); }
            else { loginFailed('登录被拒绝或已失效'); }
          }, function () { loginFailed('连接中断'); });
      })();
    }, function () { loginFailed('无法连接本机服务'); });
  }
  // The session ends at a fixed time and using it does not extend it. Say so two minutes
  // ahead, then go back to the login step from here instead of waiting for a refused request.
  function watchSession(seconds) {
    clearTimeout(expiryTimer);
    if (!(seconds > 0)) return;
    sessionEnds = Date.now() + seconds * 1000;
    var last = Math.min(120, seconds);
    expiryTimer = setTimeout(function () {
      if (!session) return;
      conn($('conn').textContent.replace(' · 登录即将到期', ''));
      expiryTimer = setTimeout(function () { if (session) { session = null; login(true); } }, last * 1000);
    }, (seconds - last) * 1000);
  }
  var BLOCKED = {
    INSTANCE_CORRUPT: '实例文件 instance.json 已损坏，无法确认数据目录属于谁',
    OWNER_MISMATCH: '数据目录属于另一个用户',
    DATA_ROOT_OVERLAP: '数据目录与问答（Compare）的目录重叠',
    STARTUP_FAILED: '启动时出错，详情见服务日志'
  };
  function whyNotReady() {
    fetch('/api/status', { credentials: 'omit' }).then(function (r) { return r.json(); }).then(function (s) {
      loginFailed(s.stage === 'blocked' ? '服务无法启动：' + (BLOCKED[s.error] || s.error || '原因未知') + '。处理后请重新打开 Delegate。' :
        s.stage === 'restarting' || s.stage === 'stopping' ? '服务正在重启' : '服务正在启动');
    }, function () { loginFailed('服务正在启动'); });
  }
  function loginFailed(text) {
    $('login-code').textContent = '······';
    $('login-hint').textContent = text;
    $('login-retry').hidden = false;
    conn('未登录');
  }

  // ---- list
  document.querySelectorAll('.brand-art').forEach(function (img) {
    img.src = document.querySelector('link[rel=icon]').href;
  });
  function expand(active) {
    $('studio').classList.toggle('expanded',active);
    var b = $('expand');
    b.setAttribute('aria-pressed',String(active));
    b.title = active ? '收起画布' : '展开画布';
    b.setAttribute('aria-label',b.title);
    document.querySelector('.top').inert = active;
    $('console').querySelector('.head').inert = active;
    $('queue').inert = active;
    connect($('team-map'));
  }
  $('expand').addEventListener('click',function () { expand(!isExpanded()); });
  function isExpanded() { return $('studio').classList.contains('expanded'); }
  document.addEventListener('keydown',function (e) {
    if (e.key === 'Escape' && isExpanded() && !document.querySelector('dialog[open]')) {
      expand(false); $('expand').focus();
    }
  });
  ['map-mode','list-mode'].forEach(function (id) {
    $(id).addEventListener('click', function () {
      $('team-map').classList.toggle('compact',id === 'list-mode');
      $('map-mode').setAttribute('aria-pressed',String(id === 'map-mode'));
      $('list-mode').setAttribute('aria-pressed',String(id === 'list-mode'));
      renderTeamMap();
    });
  });
  $('verify').addEventListener('click',function () {
    document.querySelector('[data-view=settings]').click();
    focusVerification = true;
  });
  $('see-history').addEventListener('click',function () { document.querySelector('[data-view=history]').click(); });
  $('refresh').addEventListener('click',listView);

  var loadId = 0;
  function start() {
    conn('已连接');
    var filter = $('filter');
    if (filter.options.length === 1) Object.keys(STATUS).forEach(function (k) { var o = el('option', STATUS[k]); o.value = k; filter.appendChild(o); });
    var back = resumeTo; resumeTo = null;
    if (back) { setView(back.view); openDetail(back.id); }         // where the session ended
    else listView();
  }
  function setView(v) {
    view = v;
    document.querySelectorAll('nav .nav').forEach(function (x) {
      var on = x.dataset.view === v;
      x.classList.toggle('on', on);
      if (on) x.setAttribute('aria-current', 'page'); else x.removeAttribute('aria-current');
    });
  }
  // The team file cannot be read, so nothing can be created. Offer the one repair the service
  // has: start the file again from the default team. The damaged file is kept beside it.
  function offerReset() {
    conn('团队配置文件已损坏');
    $('studio').hidden = true;
    if (askedReset) return;
    askedReset = true;
    if (!confirm('团队配置文件 delegate_config.json 已损坏，无法读取，暂时不能新建委派。\n\n要用默认团队重新建立它吗？原文件会另存为 delegate_config.json.corrupt，已有的委派不受影响。')) return;
    api('POST', '/api/delegate/config', { version: 0, reset: true }).then(function (res) {
      if (res.status === 200) { askedReset = false; if (view === 'settings') loadSettings(); else listView(); }
      else conn('重置没有成功：' + message(res));
    }, function () { conn('无法连接本机服务，尚未重置'); });
  }
  // D38: a CLI that updated itself is checked again by the service on start, and (D74)
  // when a saved team names a model its build was not checked for. The page only words
  // what the server reports and keeps asking until it is over.
  function readmissions(states) {
    return ((caps && caps.tools) || []).filter(function (t) { return t.readmission && states.indexOf(t.readmission.state) >= 0; });
  }
  function readmitText() {
    var running = readmissions(['pending', 'running']), failed = readmissions(['failed']);
    if (running.length) return running.map(function (t) {
      return t.readmission.cause === 'team' ?
        toolName(t.tool) + ' ' + t.readmission.to + ' 还没有验证过团队新用的 ' + t.readmission.models.join('、') :
        toolName(t.tool) + ' 已从 ' + t.readmission.from + ' 升级到 ' + t.readmission.to;
    }).join('；') + '，正在自动重新验证（会发起少量真实调用，通常需要几分钟）';
    if (failed.length && !caps.can_create) return failed.map(function (t) { return toolName(t.tool); }).join('、') +
      (failed.every(function (t) { return t.readmission.cause === 'team'; }) ? ' 更换团队后' : ' 升级后') +
      '自动重新验证没有通过，需要在终端验证';
    return '';
  }
  var readmitTimer = null;
  function watchReadmission(config) {
    clearTimeout(readmitTimer);
    if (!readmissions(['pending', 'running']).length) return;
    readmitTimer = setTimeout(function () {
      if (!session || view === 'settings') return;
      api('GET', '/api/delegate/capabilities').then(function (res) {
        if (res.status !== 200) return watchReadmission(config);
        caps = res.data; updateTeam(config);
      }, function () { watchReadmission(config); });
    }, 3000);
  }
  function updateTeam(config) {
    watchReadmission(config);
    var btn = $('btn-new');
    $('test-banner').hidden = $('test-label').hidden = !caps.test_mode;
    btn.disabled = !caps.can_create;
    btn.setAttribute('aria-disabled', String(btn.disabled));
    btn.title = caps.can_create ? '' : readmitText() || '当前团队有工具未通过验证，暂不能新建委派';
    $('f-review-box').hidden = !(caps.review_modes && caps.review_modes.length > 1);
    renderReviewNote();
    var select = $('f-pattern'), previous = select.value;
    select.replaceChildren();
    caps.patterns.forEach(function (p) {
      var o = el('option', PATTERN_NAMES[p.id] + (p.available ? '' : '（' + (REASONS[p.reason] || p.reason) + '）'));
      o.value = p.id; o.disabled = !p.available; select.appendChild(o);
    });
    if (caps.patterns.some(function (p) { return p.id === previous && p.available; })) select.value = previous;
    $('map-pattern').replaceChildren(...Array.from(select.options, function (o) { return o.cloneNode(true); }));
    $('map-pattern').value = select.value;
    mapRoles = rolesOf(config.roles);
    var modeSel = $('f-read-mode');
    var prevMode = modeSel.value;
    modeSel.replaceChildren();
    var allowedModes = caps.read_modes || [];
    ['copy', 'text'].forEach(function (m) {
      var ok = allowedModes.indexOf(m) >= 0;
      var loose = ok && ((caps.unverified_by_mode || {})[m] || []).length;
      var o = el('option', READ_MODES[m] + (ok ? (loose ? '（未做准入验证）' : '') : '（当前团队未验证）'));
      o.value = m; o.disabled = !ok; modeSel.appendChild(o);
    });
    if (allowedModes.indexOf(prevMode) >= 0) modeSel.value = prevMode;
    else if (allowedModes.length) modeSel.value = allowedModes[0];
    renderReadModeHint();
    if (!$('new').hidden) {
      if (previous !== select.value || prevMode !== modeSel.value) invalidatePre();
      renderDraftMap();
    }
    $('f-scarce-box').hidden = !config.verification.some(function (v) { return v.reason === 'scarce'; });
    if (view !== 'console') return;
    var tools = uniq(caps.unmet.map(function (u) { return toolName(u.tool); }));
    var disconnected = missingAdapters();
    // v5.25: without --require-admission an unchecked tool does not block; say so instead of "verified"
    var unchecked = caps.can_create ? uniq((caps.unverified || []).map(function (u) { return toolName(u.tool); })) : [];
    $('admission').classList.toggle('passed', caps.can_create && !unchecked.length);
    $('admission-text').textContent = caps.can_create ?
      (unchecked.length ? unchecked.join('、') + (caps.unverified.some(function (u) { return u.state === 'failed'; }) ?
        ' 未做准入验证或准入未通过，仍可新建委派' : ' 未做准入验证，仍可新建委派') : '团队工具已通过验证') :
      disconnected.length ? disconnected.join('、') + ' 未接入，暂不能新建委派' :
      readmitText() || (tools.join('、') || '团队工具') + ' 尚未通过验证';
    $('verify').firstChild.textContent = caps.can_create || disconnected.length ? '查看工具' : '去验证';
    if (disconnected.length) btn.title = $('admission-text').textContent;
    $('team-note').textContent = (config.saved ? '已保存团队' : '默认团队') + ' · ' + config.roles.Subagents.length + ' 个执行智能体';
    renderTeamMap();
  }
  function statusChip(status, label) {
    var kind = status === 'done' ? 'ok' : status === 'failed' ? 'bad' :
      ['interrupted','needs_attention','awaiting_approval','blocked'].includes(status) ? 'warn' :
      ['canceled','skipped','pending'].includes(status) ? 'plain' : 'run';
    return chip(label,kind);
  }
  function listView() {
    stopPolling(); clearDetail(); current = null;
    var id = ++loadId;
    if (view === 'settings') return settingsView();
    clearTimeout(settingsTimer);
    show('console');
    var home = view === 'console', budget = view === 'budget', history = view === 'history';
    $('console').querySelector('h1').textContent = { console: '智能体控制台', history: '委派历史', budget: '调用与预算' }[view];
    $('queue-title').textContent = home ? '进行中的委派' : budget ? '委派调用量' : '委派记录';
    $('filter-box').hidden = !history;
    $('see-history').hidden = !home;
    $('studio').hidden = !home;
    $('btn-new').disabled = true;
    $('btn-new').setAttribute('aria-disabled','true');
    $('queue').setAttribute('aria-busy','true');
    $('count').textContent = '';
    $('list').hidden = true;
    var empty = $('empty').querySelector('span');
    $('empty').hidden = false;
    empty.textContent = '正在读取委派…';
    var head = $('list').querySelector('thead tr'); head.replaceChildren();
    (budget ? ['目标', '已用', '已预留', '硬上限', '状态'] : ['目标', '状态', '编排模式', '调用'])
      .forEach(function (t) { head.appendChild(el('th', t)); });
    // The console asks for unfinished delegations only. Taking the newest page and filtering it
    // here hid a running delegation once enough newer ones had finished.
    var q = home ? '?active=1' : history && $('filter').value ? '?status=' + $('filter').value : '';
    $('more').hidden = true;
    Promise.all([api('GET','/api/delegate/capabilities'), api('GET','/api/delegate/config')]).then(function (all) {
      if (id !== loadId || !session) return;
      if (all.some(function (r) { return codeOf(r) === 'CONFIG_CORRUPT'; })) return offerReset();
      if (all.some(function (r) { return r.status !== 200; })) throw Error();
      conn('已连接'); caps = all[0].data; updateTeam(all[1].data); refreshUsage(false);
    }).catch(function () {
      if (id !== loadId || !session) return;
      conn('团队信息读取失败，请刷新');
      $('studio').hidden = true;
    });
    var total = 0, body = $('list').querySelector('tbody');
    body.replaceChildren();
    var page = function (cursor) {
      return api('GET', '/api/delegations' + q + (cursor ? (q ? '&' : '?') + 'before=' + encodeURIComponent(cursor) : '')).then(function (res) {
      if (id !== loadId || !session) return;
      if (res.status !== 200) throw Error();
      var items = res.data.items || [], next = res.data.next;
      total += items.length;
      $('count').textContent = total + (next ? '+' : '');
      $('empty').hidden = total > 0;
      empty.textContent = home ? '暂无进行中的委派' : budget ? '暂无调用记录' : $('filter').value ? '没有符合该状态的委派' : '暂无委派记录';
      $('list').hidden = total === 0;
      $('more').hidden = !next;
      $('more').disabled = false;
      $('more').onclick = function () {                             // older ones, from where this page ended
        $('more').disabled = true;
        page(next).catch(function () { if (id === loadId) { $('more').disabled = false; conn('更早的委派读取失败，请再试一次'); } });
      };
      items.forEach(function (d) {
        var tr = el('tr'); tr.tabIndex = 0;
        var state = el('td'); state.appendChild(statusChip(d.status, STATUS[d.status] || d.status));
        var goalCell = el('td',d.title || d.goal);
        if (history) {
          var summary = el('span',d.title || d.goal);
          summary.className = 'history-title';
          goalCell.replaceChildren(summary,el('small',new Date(d.created_at*1000).toLocaleString('zh-CN',{hour12:false}) + '  ·  ' + d.id));
          goalCell.title = d.goal;
        }
        tr.appendChild(goalCell);
        if (budget) {
          var used = el('td',d.used), meter = el('progress');
          meter.max = d.call_limit; meter.value = d.used; meter.setAttribute('aria-label','已用调用次数');
          used.appendChild(meter);
          tr.append(used,el('td',d.reserved),el('td',d.call_limit),state);
        }
        else {
          var usage = el('td',d.used + ' / ' + d.call_limit);
          var bar = el('progress'); bar.max = d.call_limit; bar.value = d.used; bar.setAttribute('aria-label','已用调用次数');
          usage.appendChild(bar);
          tr.append(state,el('td',PATTERN_NAMES[d.pattern] || d.pattern),usage);
        }
        var open = function () { openDetail(d.id); };
        tr.addEventListener('click', open);
        tr.addEventListener('keydown', function (e) { if (e.key === 'Enter') open(); });
        body.appendChild(tr);
      });
      });
    };
    page(null).catch(function () {
      if (id === loadId) empty.textContent = '委派读取失败，请刷新列表重试';
    }).finally(function () {
      if (id === loadId) $('queue').setAttribute('aria-busy','false');
    });
  }

  // A coloured shell and distinct headgear identify each role throughout the app.
  var SLOT_LOOK = [['beacon', 207], ['fins', 168], ['headset', 31], ['beacon', 343],
    ['fins', 234], ['headset', 71], ['beacon', 187], ['fins', 13]];
  var portraitId = 0;
  function svg(tag, attrs) {
    var n = document.createElementNS('http://www.w3.org/2000/svg', tag);
    Object.keys(attrs).forEach(function (k) { n.setAttribute(k, attrs[k]); });
    return n;
  }
  function figure(role, width) {
    var kind = role.look[0], hue = role.look[1], id = 'bot' + (++portraitId);
    var image = svg('svg', { viewBox:'0 0 100 100', width:width, height:width, 'aria-hidden':'true', class:'figure' });
    var defs = svg('defs', {}); image.appendChild(defs);
    function tint(light) { return 'hsl(' + hue + ' 96% ' + light + '%)'; }
    function paint(name, coords, colors) {
      var g = svg(coords.r ? 'radialGradient' : 'linearGradient', Object.assign({id:id + name}, coords));
      colors.forEach(function (c) { g.appendChild(svg('stop', {offset:c[0], 'stop-color':c[1], 'stop-opacity':c[2] ?? 1})); });
      defs.appendChild(g);
      return 'url(#' + id + name + ')';
    }
    var metal = paint('metal',{cx:'.36',cy:'.14',r:'.86'},[[0,'#fff'],[.24,tint(85)],[.52,tint(67)],[.78,tint(43)],[.91,tint(27)],[1,tint(61)]]);
    var trim = paint('trim',{x2:'0',y2:'1'},[[0,'white'],[.18,tint(68)],[.7,tint(33)],[1,tint(80)]]);
    var visor = paint('glass',{cx:'.29',cy:'0',r:'1'},[[0,'#526184'],[.32,'#192039'],[.69,'#070b1b'],[.9,'#0b122c'],[1,'#28304a']]);
    var gleam = paint('glint',{x2:'1',y2:'.2'},[[0,'#fff',.1],[.38,'#fff',.85],[1,'#fff',0]]);
    var glow = paint('light',{cx:'.5',cy:'.5',r:'.5'},[[0,tint(62),.9],[1,tint(60),0]]);
    function part(tag, fill, attrs) { image.appendChild(svg(tag, Object.assign({fill:fill},attrs))); }
    function path(fill,d) { part('path',fill,{d:d}); }
    if (kind === 'beacon' || kind === 'review') {
      part('rect',trim,{x:48,y:10,width:4,height:21});
      part('circle',metal,{cx:50,cy:11,r:7});
    }
    if (kind === 'crown') {
      path(metal,'M30 30 24 9Q24 6 27 8L41 17 48 4Q50 1 52 4L60 17 74 8Q77 6 76 10L70 30Z');
      path(gleam,'M25 9 41 19 50 4 47 21 31 25Z');
    }
    if (kind === 'fins' || kind === 'wings') {
      path(metal,kind === 'fins' ? 'M14 51 11 14Q11 9 16 12L41 30H59L84 12Q89 9 89 14L86 51Z' :
        'M20 64Q4 56 2 29L28 42H72L98 29Q96 56 80 64Z');
      path(trim, kind === 'fins' ? 'M17 19 28 28 18 40M83 19 72 28 82 40':'M20 59 6 37 26 49M80 59 94 37 74 49');
    }
    if (kind === 'headset') part('path','none',{d:'M9 54C9 0 91 0 91 54',stroke:trim,'stroke-width':7});
    [3,81].forEach(function (x) {
      part('rect',trim,{x:x,y:43,width:16,height:31,rx:8,stroke:tint(30),'stroke-width':1});
      part('rect',tint(89),{x:x+6,y:51,width:3,height:14,rx:2});
    });
    path(metal,'M10 58C10 29 25 20 50 20S90 29 90 58Q90 89 50 89T10 58Z');
    path(gleam,'M16 40Q25 17 62 23Q71 24 78 31Q52 17 16 40Z');
    path(trim,'M15 59Q15 35 50 35T85 59Q85 83 50 83T15 59');
    path(visor,'M17 59Q17 37 50 37T83 59Q83 79 50 79T17 59');
    path(gleam,'M22 52Q29 35 64 40Q35 40 22 52Z');
    [37,63].forEach(function (x) {
      part('ellipse',glow,{cx:x,cy:59,rx:13,ry:17});
      part('rect',tint(76),{x:x-4,y:51,width:8,height:16,rx:4});
      part('rect',tint(96),{x:x-2.5,y:52,width:5,height:13,rx:3});
    });
    return image;
  }
  // Paths match the server's role paths, e.g. "Subagents[0]".
  function rolesOf(t) {
    return [{ path: 'Orchestrator', name: 'Orchestrator', duty: '规划与动态调度协调', look: ['crown', 255], data: t.Orchestrator }]
      .concat(t.Subagents.map(function (s, i) {
        var n = parseInt(String(s.label).replace(/\D/g, ''), 10) || i + 1;
        return { path: 'Subagents[' + i + ']', name: s.label, duty: '任务执行', look: SLOT_LOOK[(n - 1) % SLOT_LOOK.length], data: s, slot: true };
      }), [{ path: 'Coordinator', name: 'Coordinator', duty: '协调验收', look: ['review', 322], data: t.Coordinator },
           { path: 'Synthesizer', name: 'Synthesizer', duty: '综合汇总', look: ['wings', 182], data: t.Synthesizer }]);
  }

  // ---- confirmation dialog for probes and quota access
  var askDone = null;
  function ask(o, done) {
    askDone = done;
    $('ask-title').textContent = o.title; $('ask-body').textContent = o.body; $('ask-go').textContent = o.go;
    var withModel = o.model != null;
    $('ask-model-box').hidden = !withModel; $('ask-model').required = withModel && !o.optional; $('ask-model').maxLength = o.optional ? 80 : 200; $('ask-model').value = withModel ? o.model : '';
    $('ask-model-label').textContent = o.label || '要探测的模型';
    var list = $('ask-models'); list.textContent = '';
    (o.models || []).forEach(function (m) { var opt = el('option'); opt.value = m; list.appendChild(opt); });
    $('ask').showModal();
    (withModel ? $('ask-model') : $('ask-go')).focus();
  }
  $('ask-no').addEventListener('click', function () { $('ask').close(); });
  $('ask-form').addEventListener('submit', function (e) {
    e.preventDefault();
    var model = $('ask-model').value.trim(), done = askDone;
    if ($('ask-model').required && !model) return;
    $('ask').close(); done(model);
  });

  // ---- settings: team overview, capability probes, quota and patterns
  var TOOL_NAMES = { claude: 'Claude', codex: 'Codex', antigravity: 'Antigravity', grok: 'Grok', openai: 'OpenAI' };
  var ACCESS = { text_only: '纯文本', read_files: '读取文件' };
  var PROBE = { starting: '正在启动', running: '探测中', collecting: '正在收尾', succeeded: '已通过', failed: '未通过', canceled: '已终止', unknown: '退出未确认' };
  var PROBE_BUSY = ['starting', 'running', 'collecting', 'unknown'];
  var settingsTimer = null, settingsShown = '', focusVerification = false;
  function toolName(t) { return TOOL_NAMES[t] || t; }
  function accessName(a) { return ACCESS[a] || a; }
  function uniq(list) { return list.filter(function (x, i) { return list.indexOf(x) === i; }); }
  function chip(text, kind) { var n = el('span', text); n.className = 'chip ' + kind; return n; }
  function button(label, key, fn) {
    var b = el('button', label); b.type = 'button'; b.dataset.key = key; b.addEventListener('click', fn); return b;
  }
  function settingsView() {
    focusVerification = false; show('settings'); $('s-error').textContent = ''; settingsShown = '';
    loadSettings();
  }
  function loadSettings() {
    clearTimeout(settingsTimer);
    Promise.all([api('GET', '/api/delegate/capabilities'), api('GET', '/api/delegate/probes'), api('GET', '/api/delegate/config')]).then(function (all) {
      if ($('settings').hidden) return;
      if (all.some(function (r) { return r.status !== 200; })) {
        settingsFailed(all.filter(function (r) { return r.status !== 200; })[0]);
        if (all.some(function (r) { return codeOf(r) === 'CONFIG_CORRUPT'; })) offerReset();
        return;
      }
      caps = all[0].data;
      var probes = all[1].data.items || [], config = all[2].data;
      // Redraw only on change, and keep the keyboard focus where it was.
      var now = JSON.stringify([caps, probes, config]);
      if (now !== settingsShown) {
        settingsShown = now;
        var key = document.activeElement && document.activeElement.dataset.key;
        drawSettings(probes, config);
        if (focusVerification) {
          focusVerification = false;
          $('verification').focus({preventScroll:true});
          $('verification').scrollIntoView({block:'start'});
        }
        if (key) document.querySelectorAll('#settings [data-key]').forEach(function (n) { if (n.dataset.key === key) n.focus(); });
      }
      var busy = probes.some(function (p) { return PROBE_BUSY.indexOf(p.state) >= 0 && p.state !== 'unknown'; }) ||
        caps.tools.some(function (t) { return t.quota.read && t.quota.read.state !== 'unknown'; }) ||
        readmissions(['pending', 'running']).length > 0;
      if (busy) settingsTimer = setTimeout(loadSettings, 1500);
    }, function () { $('s-error').textContent = '无法连接本机服务，显示的是上一次结果。'; });
  }
  function settingsFailed(res) { $('s-error').textContent = message(res); }
  function settingsPost(path, body) {
    $('s-error').textContent = '';
    api('POST', path, body).then(function (res) { if (res.status >= 400) settingsFailed(res); loadSettings(); },
      function () { $('s-error').textContent = '无法连接本机服务，请求未确认送达。'; });
  }
  function quotaText(q) {
    if (!q.supported) return '不适用';
    if (!q.enabled) return '未开启';
    if (q.state === 'unknown') return q.read ? '正在读取' : '未知';
    if (!q.tightest) return q.expired ? '未知（已过重置时间，尚未重新读取）' : '未知（' + (q.error || q.state) + '）';
    return q.tightest.pool + ' ' + q.tightest.window + ' 剩余 ' + Math.round(q.tightest.remaining_fraction * 100) + '%' +
      (q.tightest.level === 'warning' ? '（警告）' : q.tightest.level === 'notice' ? '（提醒）' : '') + (q.stale ? '，已过期' : '') +
      (q.state === 'partial' ? '，部分额度池未知' : '') +
      (q.observed_at ? '，读取于 ' + new Date(q.observed_at * 1000).toLocaleTimeString('zh-CN', { hour12: false, hour: '2-digit', minute: '2-digit' }) : '') +
      (q.state === 'failed' ? '，之后一次读取失败（' + (q.error || '原因未知') + '）' : '');
  }
  // ---- quota beside a plan waiting for approval (§6.6). What is drawn here is what the approval
  // hands back: the credentials are kept at the moment of drawing, never fetched again on approve.
  var planQuota = { key: '', at: 0, credentials: [] };
  function drawPlanQuota(views) {
    var box = $('d-plan-quota');
    box.replaceChildren(el('span', '账号额度（仅供参考，不保证够用；额度低或未知都不阻止批准）：'));
    views.forEach(function (v, i) {
      var low = v.tightest && v.tightest.level !== 'ok';
      box.appendChild(el(low ? 'b' : 'span', toolName(v.tool) + ' ' + quotaText(v)));
      if (i < views.length - 1) box.appendChild(el('span', '；'));
    });
    box.hidden = !views.length;
    planQuota.credentials = views.filter(function (v) { return v.credential; }).map(function (v) { return v.credential; });
  }
  function loadPlanQuota(d) {
    var key = d.id + ':' + d.plan.version;
    if (planQuota.key === key && Date.now() - planQuota.at < 30000) return;
    if (planQuota.key !== key) { planQuota = { key: key, at: 0, credentials: [] }; $('d-plan-quota').hidden = true; }
    planQuota.at = Date.now();
    api('GET', '/api/delegate/' + d.id + '/quota').then(function (res) {
      if (res.status === 200 && current === d.id && planQuota.key === key) drawPlanQuota(res.data.quota_views || []);
    }, function () {});
  }
  function missingAdapters() {
    return uniq(caps.unmet.filter(function (u) {
      var info = caps.tools.find(function (t) { return t.tool === u.tool; });
      return u.reason === 'capability_unverified' && info && !info.capabilities.length && !info.probe_access.length;
    }).map(function (u) { return toolName(u.tool); }));
  }
  function drawSettings(probes, config) {
    var missingTools = missingAdapters();
    $('tool-hint').textContent = missingTools.length ? '当前服务尚未接入 ' + missingTools.join('、') + '，接入后才能验证。' : '';
    var roles = rolesOf(config.roles), unmet = caps.unmet || [];
    // ``unmet`` covers the text mode only. A cell of the matrix is one access level, so it needs
    // what either mode still lacks; without this the read-files cell said "verified" for a team
    // whose model had never been verified for reading files.
    var lacking = caps.unmet_by_mode ? caps.unmet_by_mode.copy.concat(caps.unmet_by_mode.text) : unmet;
    var modelOf = function (path) { var r = roles.filter(function (x) { return x.path === path; })[0]; return r ? r.data.model : 'default'; };

    // readiness comes from the server; the page only words it
    var ready = $('s-ready'); ready.textContent = '';
    ready.appendChild(chip(caps.can_create ? '可以新建委派' : '暂不能新建委派', caps.can_create ? 'ok' : 'warn'));
    var missing = uniq(unmet.map(function (u) {
      return toolName(u.tool) + ' ' + modelOf(u.role) + (u.access ? '（' + accessName(u.access) + '）' : '（' + (REASONS[u.reason] || u.reason) + '）');
    }));
    var uncheckedCaps = uniq((caps.unverified_by_mode ? caps.unverified_by_mode.copy.concat(caps.unverified_by_mode.text) : []).map(function (u) {
      return toolName(u.tool) + ' ' + u.model + '（' + accessName(u.access) + (u.state === 'failed' ? '，准入未通过' : '') + '）';
    }));
    ready.appendChild(el('span', caps.can_create ? (uncheckedCaps.length ?
        '未做准入验证、仍会被派发：' + uncheckedCaps.join('、') + '。隔离与运行时检查照常生效，可在下方「工具验证」里验证' :
        '团队用到的能力都已通过验证') :
      readmitText() ? readmitText() + (missing.length ? '。还差：' + missing.join('、') : '') :
      missing.length ? '还差：' + missing.join('、') : '团队用到的工具还有能力未通过验证'));

    $('s-team-note').textContent = config.saved ? '已保存的团队' : '默认团队，尚未保存';
    drawFlow(roles,$('flow'),$('s-parked'));

    var body = $('tools'); body.textContent = '';
    caps.tools.forEach(function (t) {
      var tr = el('tr'), q = t.quota, users = roles.filter(function (r) { return r.data.tool === t.tool; });
      var th = el('th', toolName(t.tool)); th.scope = 'row'; tr.appendChild(th);
      if (t.test_only) th.appendChild(el('small', '测试适配器'));
      var used = el('td'), box = el('div'); box.className = 'users';
      users.forEach(function (r) { box.appendChild(figure(r, 28)); });
      if (users.length) { box.setAttribute('role', 'img'); box.setAttribute('aria-label', users.map(function (r) { return r.name; }).join('、')); }
      else { box.textContent = '未使用'; box.className = 'quiet'; }
      used.appendChild(box); tr.appendChild(used);

      Object.keys(ACCESS).forEach(function (a) { tr.appendChild(capabilityCell(t, a, probes, lacking, modelOf, users)); });

      var cell = el('td'), line = el('div'); line.className = 'cell';
      if (q.supported) {
        var sw = button('', 'quota-' + t.tool, function () {
          var set = function () { settingsPost('/api/delegate/config', { version: config.version, quota: { tool: t.tool, enabled: !q.enabled } }); };
          if (q.enabled) return set();
          ask({ title: '开启 ' + toolName(t.tool) + ' 额度读取', body: '将使用当前账号的现有登录访问供应商读取额度，不发送任务材料。', go: '开启' }, set);
        });
        sw.className = 'switch'; sw.setAttribute('role', 'switch'); sw.setAttribute('aria-checked', String(q.enabled));
        sw.setAttribute('aria-label', toolName(t.tool) + ' 额度读取'); line.appendChild(sw);
      }
      var text = el('span', quotaText(q)); if (!q.supported) text.className = 'quiet'; line.appendChild(text);
      if (q.supported && q.enabled) line.appendChild(button('刷新', 'refresh-' + t.tool, function () { settingsPost('/api/delegate/quota/refresh', { tool: t.tool }); }));
      cell.appendChild(line); tr.appendChild(cell); body.appendChild(tr);
    });

    var probeable = caps.tools.some(function (t) { return t.probe_access.length && !t.admission_only; });
    $('tool-note').textContent = probeable ? '每次探测会发起一次真实调用，单独计数，不占任何委派的上限。' : '工具在终端验证，通过后才能用于委派。';
    // One line per tool and tier that the team still lacks: the text tier first, because
    // every role needs it, then the read tier (M5241-001), which only Subagent slots use.
    var todo = [];
    caps.tools.forEach(function (t) {
      [['text_only', t.admission_command], ['read_files', t.admission_command_read]].forEach(function (pair) {
        if (pair[1] && lacking.some(function (u) { return u.tool === t.tool && u.access === pair[0]; }))
          todo.push({ tool: t.tool, access: pair[0], command: pair[1] });
      });
    });
    $('admit').hidden = !todo.length;
    var cmds = $('admit-commands'); cmds.textContent = '';
    todo.forEach(function (c) {
      var li = el('li'); li.append(el('b', toolName(c.tool) + ' · ' + accessName(c.access)), el('code', c.command)); cmds.appendChild(li);
    });

    var usable = caps.patterns.filter(function (p) { return p.available; });
    $('s-pattern-note').textContent = '当前团队可用 ' + usable.length + ' 种，新建委派时选择。';
    var list = $('patterns'); list.textContent = '';
    usable.concat(caps.patterns.filter(function (p) { return !p.available; })).forEach(function (p) {
      var li = el('li'), names = PATTERN_NAMES[p.id].split(' · ');
      if (!p.available) li.className = 'off';
      li.appendChild(el('b', names[0])); li.appendChild(el('span', names[1]));
      li.appendChild(el('em', p.available ? '可用' : (REASONS[p.reason] || p.reason)));
      list.appendChild(li);
    });

    $('probes-empty').hidden = probes.length > 0; $('probes-box').hidden = probes.length === 0;
    var log = $('probes'); log.textContent = '';
    probes.forEach(function (p) {
      var tr = el('tr'), th = el('th', toolName(p.tool)); th.scope = 'row'; tr.appendChild(th);
      [accessName(p.access), p.requested_model].forEach(function (x) {
        tr.appendChild(el('td', x || ''));
      });
      var cell = el('td'), line = el('div'); line.className = 'cell';
      line.appendChild(chip(PROBE[p.state] || p.state, p.state === 'succeeded' ? 'ok' : p.state === 'canceled' ? 'plain' :
        p.state === 'failed' || p.state === 'unknown' ? 'warn' : 'run'));
      p.allowed_actions.forEach(function (a) {
        line.appendChild(button(a === 'cancel' ? '终止' : '核验退出', a + '-' + p.id, function () { settingsPost('/api/delegate/probes/' + p.id + '/' + a, {}); }));
      });
      cell.appendChild(line); tr.appendChild(cell); log.appendChild(tr);
    });
  }
  // A probe covers one model. The cell names the models that passed, and stays
  // open for probing while the server still lists a team model as unmet.
  function capabilityCell(t, access, probes, unmet, modelOf, users) {
    var cell = el('td'), line = el('div'); line.className = 'cell'; cell.appendChild(line);
    var mine = probes.filter(function (p) { return p.tool === t.tool && p.access === access; });
    var need = uniq(unmet.filter(function (u) { return u.tool === t.tool && u.access === access; }).map(function (u) { return modelOf(u.role); }));
    var verified = t.capabilities.indexOf(access) >= 0, canProbe = t.probe_access.indexOf(access) >= 0;
    var active = mine.filter(function (p) { return PROBE_BUSY.indexOf(p.state) >= 0; })[0];
    if (verified) {
      line.appendChild(chip(need.length ? '部分验证' : '已验证', need.length ? 'warn' : 'ok'));
      var passed = uniq(mine.filter(function (p) { return p.state === 'succeeded'; }).map(function (p) { return p.requested_model; }));
      if (passed.length) line.title = '已通过的模型：' + passed.join('、');
    }
    if (active) line.appendChild(chip(PROBE[active.state], active.state === 'unknown' ? 'warn' : 'run'));
    else if (canProbe && t.admission_only) {        // real tools are verified in the terminal, never from the page
      if (need.length) line.appendChild(chip('需在终端验证', 'warn'));
      else if (!verified) { line.textContent = '未验证'; line.className = 'quiet'; }
    } else if (canProbe && (!verified || need.length)) {
      var models = uniq(need.concat(users.map(function (r) { return r.data.model; })));
      var b = button('探测', 'probe-' + t.tool + '-' + access, function () {
        ask({ title: '探测 ' + toolName(t.tool) + ' 的' + accessName(access) + '能力', go: '开始探测', model: models[0] || 'default', models: models,
              body: '会发起一次真实调用并单独计数，不占任何委派的上限。结果只对所填的模型有效。' + (need.length > 1 ? '团队还需要：' + need.join('、') + '。' : '') },
          function (model) { settingsPost('/api/delegate/probes', { tool: t.tool, access: access, model: model, purpose: 'admission', confirm: true }); });
      });
      b.setAttribute('aria-label', '探测 ' + toolName(t.tool) + ' 的' + accessName(access) + '能力'); line.appendChild(b);
    } else if (!verified) { line.textContent = t.probe_access.length ? '不支持' : '未接入'; line.className = 'quiet'; }
    return cell;
  }
  function roleButton(r, parked) {
    var b = button('', 'role-' + r.path, function () { openTeam(r.path); });
    b.className = parked ? 'standby' : 'role';
    b.style.setProperty('--hue', r.look[1]);
    b.title = '配置 ' + r.name + ' · ' + toolName(r.data.tool) + ' / ' + r.data.model;
    b.appendChild(figure(r, parked ? 28 : r.slot ? 58 : 90));
    if (parked) {
      b.append(el('span', 'Coordinator · 协调验收'), el('small', 'P1 不调用'));
      return b;
    }
    var copy = el('span'), info = el('small'), tool = el('span',toolName(r.data.tool));
    copy.className = 'role-copy'; tool.className = 'provider';
    var icon = svg('svg',{viewBox:'0 0 24 24',width:16,height:16,'aria-hidden':'true'});
    if (r.data.tool === 'claude') {
      for (var j = 0; j < 12; j++) icon.appendChild(svg('path',{d:'M10.8 1h2.4l-.4 12h-1.6Z',fill:'#ed936f',transform:'rotate(' + (j*30) + ' 12 12)'}));
    } else {
      icon.appendChild(svg('path',{d:r.data.tool === 'codex' ? 'M5 7l5 5-5 5m7 0h7M5 2h14q3 0 3 3v14q0 3-3 3H5q-3 0-3-3V5q0-3 3-3' : 'M12 2Q13 11 22 12Q13 13 12 22Q11 13 2 12Q11 11 12 2Z',fill:'none',stroke:'currentColor','stroke-width':1.8,'stroke-linejoin':'round'}));
    }
    tool.prepend(icon);
    info.append(tool, el('i',r.data.model));
    copy.append(el('b',r.name), el('span', r.data.tag || r.duty));
    b.append(copy,info);
    return b;
  }
  // Connect actual card centres, including long role labels and uneven rows.
  function connect(flow) {
    var lines = flow.querySelector('.wires');
    if (!lines || !lines.clientWidth) return;
    if (flow.classList.contains('pattern-flow')) { connectPattern(flow,lines); return; }
    var rect = lines.getBoundingClientRect(), stages = flow.querySelectorAll('.stage');
    lines.replaceChildren();
    function join(from, to) {
      var a = from.getBoundingClientRect(), b = to.getBoundingClientRect();
      var x = a.right - rect.left, y = a.top + a.height/2 - rect.top;
      var end = b.left - rect.left, ey = b.top + b.height/2 - rect.top, delta = (end-x)*.53;
      var d = 'M' + x + ' ' + y + 'C' + (x+delta) + ' ' + y + ' ' + (end-delta) + ' ' + ey + ' ' + end + ' ' + ey;
      var accent = from.closest('.slots') ? to : from;
      var edge = svg('g', {});
      edge.style.setProperty('--hue', accent.style.getPropertyValue('--hue'));
      edge.append(svg('path',{d:d,class:'halo'}), svg('path',{d:d}), svg('path',{d:d,class:'pulse'}));
      lines.appendChild(edge);
    }
    stages.forEach(function (col, i) {
      if (i) for (var a of stages[i-1].children) for (var b of col.children) join(a,b);
    });
  }
  var wireObserver = new ResizeObserver(function (entries) {
    var flows = new Set(entries.map(function (entry) { return entry.target.closest('.flow'); }));
    flows.forEach(function (flow) { if (flow) connect(flow); });
  });
  function drawFlow(roles, flow, parked) {
    resetFlow(flow);
    parked.replaceChildren();
    var stages = [[roles[0]],roles.filter(function (r) { return r.slot; })];
    var coordinator = roles.find(function (r) { return r.path === 'Coordinator'; });
    if (caps.phase === 'P1') parked.appendChild(roleButton(coordinator,true));
    else stages.push([coordinator]);
    stages.push([roles[roles.length-1]]);
    flow.classList.toggle('four',stages.length === 4);
    stages.forEach(function (list,i) {
      var col = el('div'); col.className = 'stage' + (i === 1 ? ' slots' : '');
      list.forEach(function (r) {
        var node = roleButton(r,false); col.appendChild(node); wireObserver.observe(node);
      });
      flow.appendChild(col);
    });
    wireObserver.observe(flow);
    connect(flow);
  }

  // Both selectors edit the same draft. The diagram is a shape example, never a run snapshot.
  var mapRoles = [];
  var patternNotes = {
    pipeline: '上一步的产物放行后，下一步才能开始。',
    parallel: '各分支独立处理同一个目标，最后统一汇总。实际并发数受槽位和调用上限约束。',
    routing: '每个请求只分给一个匹配的智能体。实线为示例路径，虚线为其他候选。',
    supervisor: 'Coordinator 逐项验收。未通过的任务可返工，通过后再汇报。',
    handoff: '先执行一项任务。到达检查点后，须经你批准才能交给另一位智能体。',
    group_chat: '三位成员分两轮讨论。第二轮每人都先读完第一轮的全部发言。',
    blackboard: '智能体通过共享产物板协作。依赖的产物全部放行后，下游任务才会启动。',
    magentic: '检查点触发重新评估。可按原计划继续，或经你批准后追加、改派任务。'
  };
  function resetFlow(flow) {
    flow.querySelectorAll('.role,.pattern-hub,.lane').forEach(function (node) { wireObserver.unobserve(node); });
    flow.classList.remove('pattern-flow','four');
    flow.removeAttribute('data-pattern');
    flow.replaceChildren(svg('svg', {class:'wires', 'aria-hidden':'true'}));
  }
  function explain(target, pattern) {
    target.hidden = !patternNotes[pattern];
    target.replaceChildren();
    if (target.hidden) return;
    var note = patternNotes[pattern];
    if (mapRoles.filter(r => r.slot).length === 1) {
      note = ({
        parallel:'两项任务互不依赖。当前只有一位执行者，两个分支将依次执行。',
        routing:'每个请求交给一位匹配的智能体。当前团队只有一位候选。',
        pipeline:'同一位智能体依次执行两步，上一步产物放行后再开始下一步。',
        blackboard:'同一位智能体承担两项任务，第二项只读取产物板中已放行的依赖。'
      })[pattern] || note;
    }
    target.append(el('b', '拓扑示例'),el('span',note));
  }
  function renderTeamMap() {
    if (!mapRoles.length) return;
    var flow = $('team-map'), parked = $('parked'), pattern = $('f-pattern').value;
    var diagram = patternNotes[pattern] && !flow.classList.contains('compact');
    explain($('pattern-summary'),diagram ? pattern : null);
    if (!diagram) { drawFlow(mapRoles,flow,parked); return; }
    parked.replaceChildren();
    if (caps.phase === 'P1') parked.appendChild(roleButton(mapRoles.find(r => r.path === 'Coordinator'),true));
    drawPattern(flow,pattern,false);
  }
  function syncGroupChatFields() {
    var on = $('f-pattern').value === 'group_chat' && !($('f-pattern').selectedOptions[0] && $('f-pattern').selectedOptions[0].disabled);
    var slots = mapRoles.filter(function (r) { return r.slot; }).length || 2;
    $('f-participants-box').hidden = !on;
    $('f-rounds-box').hidden = !on;
    $('f-group-hint').hidden = !on;
    if (!on) return;
    $('f-participants').max = String(Math.min(4, Math.max(2, slots)));
    var p = Number($('f-participants').value), r = Number($('f-rounds').value);
    var bad = !Number.isInteger(p) || !Number.isInteger(r) || p < 2 || p > slots || r < 1 || p * r > 8;
    $('f-group-hint').textContent = bad
      ? '圆桌讨论要求 2 ≤ 参与槽位数 ≤ 当前团队槽位数（' + slots + '）、轮次 ≥ 1，且 参与槽位数 × 轮次 ≤ 8（当前 ' + (p * r) + '）。'
      : '圆桌讨论将按 ' + p + ' 个槽位 × ' + r + ' 轮生成 ' + (p * r) + ' 项任务（上限 8 项），基础最少需要 ' + (p * r + 2) + ' 次调用。';
    $('f-group-hint').className = bad ? 'hint pre-warn' : 'hint';
  }
  function renderDraftMap() {
    syncGroupChatFields();
    DelegateComposer.refresh();
  }
  $('map-pattern').addEventListener('change',function () {
    $('f-pattern').value = this.value;
    invalidatePre();
    if ($('team-map').classList.contains('compact')) $('map-mode').click();
    else renderTeamMap();
  });
  $('f-pattern').addEventListener('change',function () {
    $('map-pattern').value = this.value;
    if ($('team-map').classList.contains('compact')) $('map-mode').click();
    invalidatePre();
    renderDraftMap();
  });

  // Stages describe data dependencies. CSS turns the same stages vertically on small screens.
  var hubArt = {
    routing: 'M4 12h5m0 0c5 0 1-7 7-7h5M9 12h12M9 12c5 0 1 7 7 7h5M19 3l2 2-2 2m0 3 2 2-2 2m0 3 2 2-2 2',
    handoff: 'M12 2l9 4v6c-1 5-4 8-9 10-5-2-8-5-9-10V6zM8 12l3 3 5-6',
    group_chat: 'M4 4h12a2 2 0 0 1 2 2v7a2 2 0 0 1-2 2H9l-5 4v-4a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2zm4 4h5m-5 3h3m10-3v10h-3v3l-4-3h-3',
    blackboard: 'M3 4h18v13H3zM8 21l2-4m6 4-2-4M7 8h4M7 12h9',
    magentic: 'M3 12a9 9 0 1 1 3 6.7M3 18v-6h6m3-5v5l4 2'
  };
  function drawPattern(flow,pattern,readonly) {
    resetFlow(flow);
    flow.classList.add('pattern-flow');
    flow.dataset.pattern = pattern;
    var slots = mapRoles.filter(r => r.slot);
    var planner = mapRoles[0], writer = mapRoles[mapRoles.length-1];
    function card(r, duty, style) {
      var node = roleButton(r,false);
      node.classList.add(style || 'tall');
      node.querySelector('.role-copy>span').textContent = duty;
      if (r.data.tag) node.title += ' · ' + r.data.tag;
      if (readonly) {
        var box = el('div');
        box.className = node.className;
        box.style.setProperty('--hue',r.look[1]);
        box.title = node.title;
        box.append(...node.children);
        node = box;
      }
      return node;
    }
    function lane(nodes, weight, caption) {
      var col = el('div');
      col.className = 'lane';
      col.style.flexGrow = weight;
      if (caption) col.dataset.caption = caption;
      col.append(...nodes);
      flow.appendChild(col);
      return col;
    }
    function hub(title,subtitle,hue,items) {
      var node = el('div'), icon = svg('svg',{viewBox:'0 0 24 24',class:'icon','aria-hidden':'true'});
      node.className = 'pattern-hub';
      node.style.setProperty('--hue',hue);
      icon.appendChild(svg('path',{d:hubArt[pattern]}));
      node.append(icon,el('b',title),el('span',subtitle));
      if (items) items.forEach(function (t) { node.appendChild(el('small',t)); });
      return node;
    }
    function workers(list,duty) {
      return list.map((r,i) => card(r,typeof duty === 'string' ? duty : duty(i),'wide'));
    }
    function endpoint(r,duty) { lane([card(r,duty)],1); }
    var starts = { pipeline:'规划步骤',parallel:'拆分任务',routing:'分类与指派',supervisor:'规划与分派',
      handoff:'规划首项任务',group_chat:'设定议题',blackboard:'定义任务依赖',magentic:'制定初始计划' };
    endpoint(planner,starts[pattern]);
    switch (pattern) {
      case 'pipeline':
        var steps = slots.length === 1 ? [slots[0],slots[0]] : slots;
        if (steps.length <= 3) {
          steps.forEach(function (r,i) {
            lane([card(r,['整理材料','分析材料','复核结论'][i])],1,'步骤 0' + (i+1));
          });
        } else {
          lane(workers(steps,i => '步骤 0' + (i+1)),1.6).classList.add('chain');
        }
        break;
      case 'parallel':
        lane(workers(slots.length === 1 ? [slots[0],slots[0]] : slots,
          i => '独立分支 ' + String.fromCharCode(65+i)),1.45);
        break;
      case 'routing':
        lane([hub('匹配职责','按请求选一路',257)],.72);
        var selected = Math.floor(slots.length/2);
        var routes = workers(slots,i => i === selected ? '匹配此请求' : '候选');
        routes.forEach(function (n,i) { if (i !== selected) n.classList.add('alternative'); });
        lane(routes,1.46);
        break;
      case 'supervisor':
        lane(workers(slots,'提交成果'),1.38);
        lane([card(mapRoles.find(r => r.path === 'Coordinator'),'逐项验收')],1);
        break;
      case 'handoff':
        endpoint(slots[0],'执行首项任务');
        lane([hub('交接检查点','评估后由你批准',38)],.92);
        lane(workers(slots.slice(1),'候选接手人'),1.22,'择一交接');
        break;
      case 'group_chat':
        var members = slots.slice(0,3);
        lane(workers(members,'独立发言'),1.15,'第一轮');
        lane([hub('汇集发言','全员读取',212)],.7);
        lane(workers(members,'回应全组'),1.15,'第二轮');
        break;
      case 'blackboard':
        var split = Math.max(1,Math.ceil(slots.length/2));
        lane(workers(slots.slice(0,split),'提交产物'),1.14);
        lane([hub('共享产物板','按依赖放行',174,['资料摘录','分析记录'])],1);
        lane(workers(slots.slice(split).length ? slots.slice(split) : [slots[0]],'读取后处理'),1.14);
        break;
      case 'magentic':
        lane(workers(slots,'按计划执行'),1.36);
        lane([hub('检查点','评估进度与缺口',218)],.91);
        break;
    }
    endpoint(writer,({routing:'整理转述',supervisor:'汇报验收结果',group_chat:'归纳共识与分歧',parallel:'合并各路结果'})[pattern] || '综合汇总');
    if (['supervisor','handoff','magentic'].includes(pattern)) {
      var loop = el('span',({supervisor:'未通过 · 返工',handoff:'无需交接 · 直接汇总',magentic:'重新规划 · 审批后调整'})[pattern]);
      loop.className = 'feedback';
      flow.appendChild(loop);
    }
    flow.querySelectorAll('.role,.pattern-hub,.lane').forEach(node => wireObserver.observe(node));
    wireObserver.observe(flow);
    connect(flow);
  }
  function connectPattern(flow,lines) {
    var origin = lines.getBoundingClientRect();
    var vertical = getComputedStyle(flow).flexDirection === 'column';
    var lanes = Array.from(flow.querySelectorAll('.lane'));
    var pattern = flow.dataset.pattern;
    lines.replaceChildren();
    function anchor(node,side) {
      var r = node.getBoundingClientRect();
      return [r.left-origin.left+r.width*({left:0,right:1}[side] ?? .5),
              r.top-origin.top+r.height*({top:0,bottom:1}[side] ?? .5)];
    }
    function wire(d,hue,muted,tipPosition) {
      var g = svg('g',{class:muted ? 'dashed' : 'solid'});
      g.style.setProperty('--hue',hue);
      var path = svg('path',{d:d,class:'thread'});
      if (!muted && !tipPosition) g.appendChild(svg('path',{d:d,class:'halo'}));
      g.appendChild(path);
      lines.appendChild(g);
      var len = path.getTotalLength();
      if (len < 8) return;
      var t = tipPosition === 'end' ? len-10 : tipPosition === 'start' ? 11 : len*.55;
      var p = path.getPointAtLength(t), q = path.getPointAtLength(t+1);
      g.appendChild(svg('path',{class:'tip',d:'M-4 -4L1 0L-4 4',transform:'translate('+p.x+' '+p.y+') rotate('+Math.atan2(q.y-p.y,q.x-p.x)*180/Math.PI+')'}));
      [0,len].forEach(function (t) {
        var a = path.getPointAtLength(t);
        g.appendChild(svg('circle',{cx:a.x,cy:a.y,r:3.8}));
      });
    }
    function link(a,b,down) {
      // Wide teams become a stack on small screens. Route the fan-out and return
      // along the two outside margins, keeping every card unobstructed.
      function stacked(n) { return n.parentNode.childElementCount > 3 && !n.parentNode.classList.contains('chain'); }
      if (down && (stacked(a) || stacked(b))) {
        var outgoing = stacked(b), member = outgoing ? b : a;
        var side = outgoing ? 'left' : 'right';
        var start = anchor(a, outgoing ? 'bottom' : side), end = anchor(b, outgoing ? side : 'top');
        var rail = outgoing ? end[0]-20 : start[0]+20;
        var level = outgoing ? start[1]+16 : end[1]-16;
        var via = outgoing ? [start[0],level,rail,level,rail,end[1]] : [rail,start[1],rail,level,end[0],level];
        wire('M'+start+' L'+via+' '+end,member.style.getPropertyValue('--hue'),member.classList.contains('alternative'),outgoing ? 'end' : 'start');
        return;
      }
      var p = anchor(a,down ? 'bottom' : 'right'), q = anchor(b,down ? 'top' : 'left');
      var x = (p[0]+q[0])/2, y = (p[1]+q[1])/2;
      var bend = down ? [p[0],y,q[0],y] : [x,p[1],x,q[1]];
      var hue = (b.classList.contains('wide') ? b : a).style.getPropertyValue('--hue');
      wire('M'+p+' C'+bend+' '+q,hue,a.classList.contains('alternative') || b.classList.contains('alternative'));
    }
    lanes.forEach(function (lane,i) {
      if (!i) return;
      var prev = lanes[i-1];
      if (lane.classList.contains('chain')) {
        for (var n of lane.children) link(n.previousElementSibling || prev.lastElementChild,n,n.previousElementSibling ? true : vertical);
      } else {
        var from = prev.classList.contains('chain') ? [prev.lastElementChild] : prev.children;
        for (var a of from) for (var b of lane.children) link(a,b,vertical);
      }
    });
    var feedback = flow.querySelector('.feedback');
    if (!feedback) return;
    var hand = pattern === 'handoff', review = pattern === 'supervisor';
    var source = lanes[2].lastElementChild, dest = lanes[hand ? 4 : review ? 1 : 0].lastElementChild;
    var side = vertical ? 'right' : 'bottom', start = anchor(source,side), end = anchor(dest,side);
    var rail = (vertical ? origin.width : origin.height) - 24;
    var route = vertical ? [rail,start[1],rail,end[1]] : [start[0],rail,end[0],rail];
    var mid = (start[vertical ? 1 : 0]+end[vertical ? 1 : 0])/2;
    feedback.style.left = (vertical ? rail : mid)+'px';
    feedback.style.top = (vertical ? mid : rail)+'px';
    wire('M'+start+' L'+route+' '+end,review ? 324 : hand ? 38 : 256,true,'end');
  }

  // ---- new delegation
  function formBody() {
    var pattern = $('f-pattern').value;
    var body = { goal: $('f-goal').value, success_criteria: $('f-criteria').value.trim(),
                 cwd: $('f-cwd').value.trim(), pattern: pattern,
                 read_mode: $('f-read-mode').value || 'copy',
                 call_limit: Number($('f-limit').value), scarce_limit: $('f-scarce-box').hidden ? 0 : Number($('f-scarce').value),
                 allow_repair: $('f-repair').checked,
                 allow_questions: $('f-questions').checked };
    if (!$('f-review-box').hidden) body.review_mode = $('f-review').value;
    if (pattern === 'group_chat') {
      body.pattern_params = { participants: Number($('f-participants').value), rounds: Number($('f-rounds').value) };
    }
    return body;
  }
  // What happens after a task finishes depends on the acceptance policy chosen above (M62-002).
  var REVIEW_NOTES = {
    off: '本次不做自动验收，任务结果直接放行。',
    writes_only: '只有计划里标记了「需要验收」的任务，结果要先经 Coordinator 验收通过才放行；其余任务免审。',
    strict: '每个任务的结果都要先经 Coordinator 验收通过才放行。'
  };
  function renderReviewNote() {
    var mode = $('f-review-box').hidden ? 'off' : $('f-review').value;
    $('f-review-note').textContent = '只允许只读任务。执行前需要你批准计划；' + (REVIEW_NOTES[mode] || REVIEW_NOTES.off);
  }
  // The approval card states what the plan requires. How many results actually passed is shown with
  // the tasks and in the report, never here.
  function reviewSummary(plan) {
    var r = plan.review, n = plan.body.tasks.length;
    if (!r) return n + ' 项任务';                                  // a server older than v6.2
    if (!r.required) return n + ' 项任务，全部免审（本次不做自动验收）';
    if (!r.exempt) return n + ' 项任务，全部必审';
    return n + ' 项任务，必审 ' + r.required + ' 项、免审 ' + r.exempt + ' 项';
  }
  // Three numbers the approval stands on (M64-001): what the plan needs if nothing goes wrong, the
  // most it can come to with the rework, rounds and appended tasks it allows, and the ceiling the
  // user set. Arena stops at the ceiling whatever the other two say.
  function drawPlanCalls(plan) {
    var est = plan.estimate, limit = plan.limits.call_limit, parts = [];
    if (plan.review && plan.review.required) parts.push('返工与重验');
    var set = plan.body.coordination || {};
    if (set.enabled) parts.push('协调 ' + set.max_rounds + ' 轮');
    if (est.append) parts.push('追加 ' + est.append + ' 项');
    $('d-plan-calls').textContent = '调用次数：基础 ' + est.base + ' 次 ｜ 自动上界 ' + est.upper + ' 次' +
      (parts.length ? '（含' + parts.join('、') + '）' : '（与基础相同）') + ' ｜ 硬上限 ' + limit + ' 次';
    var warn = $('d-plan-calls-warn'), short = limit < est.upper;
    warn.hidden = !short;
    warn.textContent = !short ? '' : limit < est.base ?
      '硬上限低于基础调用 ' + (est.base - limit) + ' 次：按计划正常跑完也不够，批准会被拒绝。' :
      '硬上限低于自动上界 ' + (est.upper - limit) + ' 次：按计划正常跑完够用，但返工、协调或追加都用到时会因次数用完而停下，届时可以增额。';
  }
  function renderReadModeHint() { $('f-read-mode-hint').textContent = READ_MODE_HINTS[$('f-read-mode').value] || ''; }
  var tip = null, tipFor = null, tipPinned = false, tipTimer = 0;
  function hideTip() {
    clearTimeout(tipTimer);
    if (!tipFor) return;
    tipFor.setAttribute('aria-expanded', 'false');
    tipFor = null; tipPinned = false; tip.hidden = true;
  }
  function showTip(b, pinned) {
    hideTip();
    if (!tip) {
      tip = el('div'); tip.className = 'info-tip'; tip.setAttribute('role', 'tooltip');
      document.body.appendChild(tip);
    }
    var source = $(b.getAttribute('aria-controls')), body = el(source.tagName === 'UL' ? 'ul' : 'div');
    source.childNodes.forEach(function (n) { body.appendChild(n.cloneNode(true)); });
    tip.replaceChildren(body);
    b.setAttribute('aria-describedby', source.id);
    b.setAttribute('aria-expanded', 'true');
    tipFor = b; tipPinned = pinned; tip.hidden = false;
    placeTip();
  }
  function placeTip() {
    if (!tipFor) return;
    var r = tipFor.getBoundingClientRect(), wide = document.documentElement.clientWidth;
    if (!r.width || r.bottom < 0 || r.top > window.innerHeight) { hideTip(); return; }
    var w = tip.offsetWidth, h = tip.offsetHeight, x = r.left + r.width / 2;
    var left = Math.max(8, Math.min(x - 24, wide - w - 8)), below = r.top - h - 12 < 8;
    tip.classList.toggle('below', below);
    tip.style.left = left + 'px';
    tip.style.top = (below ? r.bottom + 12 : r.top - h - 12) + 'px';
    tip.style.setProperty('--tip-x', Math.max(14, Math.min(x - left, w - 14)) + 'px');
  }
  var preRevision = 0;
  function invalidatePre() { preRevision++; hideTip(); pre = null; $('pre').hidden = true; }
  function preflight() {
    $('new-error').textContent = ''; invalidatePre();
    var submitted = formBody(), revision = preRevision;
    api('POST', '/api/delegate/preflight', submitted).then(function (res) {
      if (revision !== preRevision || $('new').hidden || submitted.pattern !== $('f-pattern').value) return;
      if (res.status !== 200) {
        $('new-error').textContent = message(res);
        $('new-error').scrollIntoView({block: 'nearest'});
        return;
      }
      pre = res.data;
      var box = $('pre-body'); box.textContent = '';
      var dl = el('dl'); dl.className = 'kv';
      var hintN = 0;
      var term = function (k, hint) {
        var dt = el('dt', k);
        if (!hint) return [dt];
        var id = 'pre-hint-' + (++hintN), b = el('button', ''), dd = el('dd', hint);
        b.type = 'button'; b.className = 'info'; b.setAttribute('aria-controls', id);
        b.setAttribute('aria-expanded', 'false'); b.setAttribute('aria-label', k + '的说明');
        dt.appendChild(b); dd.id = id; dd.className = 'hint pre-hint'; dd.hidden = true;
        return [dt, dd];
      };
      var row = function (k, v, hint) { var t = term(k, hint); dl.appendChild(t[0]); dl.appendChild(el('dd', v)); if (t[1]) dl.appendChild(t[1]); };
      var g = pre.groups[0];
      var modeNote = pre.read_mode === 'text'
        ? '纯文本内联，按预检版本提取' + (pre.text_truncated ? '（将按 ' + pre.text_budget_bytes + ' 字节截断）' : '')
        : '只读副本，按预检版本固定';
      row('材料', g.files + ' 个文件，' + g.bytes + ' 字节（' + modeNote + '）', '本次会提供给执行者的文件数量和总大小，括号里是读取方式。文件内容按预检这一刻的版本固定，之后修改原文件不会影响这次委派。');
      var warn = function (k, v, hint) { var t = term(k, hint), dd = el('dd', v); dd.className = 'pre-warn'; dl.appendChild(t[0]); dl.appendChild(dd); if (t[1]) dl.appendChild(t[1]); };
      if (pre.materials_empty) warn('材料为空', '所选工作目录里没有可提供的文件。执行者读不到任何材料，只能依据目标文字作答。', '工作目录里没有可提供的文件，可能是目录为空、文件都被排除，或 Git 项目里的文件还没有被跟踪。');
      if (pre.goal_paths_outside && pre.goal_paths_outside.length) warn('路径不在工作区内', pre.goal_paths_outside.join('，') + '。目标只作为文字传递，执行者读不到这些位置的内容。需要分析它们时，请把工作目录改到该位置。', '目标里提到的这些路径不在工作目录内。需要分析它们时，请把工作目录改成包含它们的上级文件夹。');
      if (pre.excluded_over_budget) warn('材料超出上限', '有 ' + pre.excluded_over_budget + ' 个文件因为超出总量上限（' + pre.max_files + ' 个文件、合计 ' + Math.round(pre.max_total_bytes / 1048576) + ' MiB）没有提供给执行者。文件按路径顺序取用，排在后面的被排除。需要它们时，请把工作目录缩小到相关的子文件夹。', '材料的文件数或总大小超过了上限。超出的文件不会提供给执行者，原因记为 over_budget。把工作目录改成更小的子文件夹，可以让需要的文件进入材料。');
      row('已排除', pre.excluded_total + ' 项' + (pre.excluded.length ? '：' + pre.excluded.slice(0, 6).map(function (e) { return e.path + '（' + e.reason + '）'; }).join('，') : ''), '不会提供给执行者的文件和原因，例如疑似凭据、二进制（binary）、不是 UTF-8 编码的文本（not_utf8）、超过 4 MiB（too_large）、超出材料总量上限（over_budget）或受保护的文件。这里最多列出 6 项。');
      row('材料去向', pre.flows.map(function (f) { return f.recipient + ' → ' + f.tool + ' / ' + f.model; }).join('；'), '每个角色使用的工具和模型。Orchestrator 只收到目标和目录清单；执行者收到材料；Synthesizer 只收到已放行的结果和证据。');
      row('编排模式', PATTERN_NAMES[pre.pattern] + (pre.pattern_params ? '（' + pre.pattern_params.participants + ' 槽位 × ' + pre.pattern_params.rounds + ' 轮）' : ''), '本次使用的任务分配方式。选“自动”时，由 Orchestrator 在规划时决定具体形状。');
      if (pre.review_mode && pre.review_mode !== 'off') row('验收策略', pre.review_mode === 'strict' ? '每个任务都验收' : '只验收计划标记的任务', '验收由 Coordinator 逐个判定执行结果，通过后才交给下游和汇总。每个要验收的任务多占用一次调用，被要求返工时再多两次。这是试验功能。');
      if (pre.allow_questions === false) row('任务提问', '已关闭：任务不会停下来问你，拿不准的事项记入未决项', '任务遇到需要你决定的事时不会暂停，拿不准的事项写进报告的未决项。');
      row('调用硬上限', pre.call_limit + ' 次' + (pre.call_limit_low ? '（偏低：本模式已知最少需要 ' + pre.known_minimum_calls + ' 次）' : ''), '本次委派最多调用模型的总次数。标为“偏低”时，可能还没完成就用完次数，建议调高后重新预检。');
      row('实际模型核验', pre.verification.some(function (v) { return v.required; }) ? '部分角色要求核验' : '本次不核验实际模型', '确认工具实际使用的模型与团队配置一致。使用稀缺额度的工具，以及按模型系列筛选时，需要核验。');
      if (pre.unmet.length) row('未满足条件', pre.unmet.map(function (u) { return (u.role ? u.role + '：' : '') + (REASONS[u.reason] || u.reason); }).join('；'), '创建前必须解决的问题，有这一项时“确认并创建”不可用。通常需要先验证团队工具或调整设置。');
      box.appendChild(dl);
      $('btn-create').disabled = pre.unmet.length > 0;
      $('pre').hidden = false;
      DelegateComposer.preflightReady(submitted.cwd);
    }, function () { if (revision === preRevision) $('new-error').textContent = '无法连接本机服务，预检失败。'; });
  }
  function create() {
    if (!pre || creating) return;
    var mine = pre;
    // One key for this preflight. If the answer is lost, clicking again sends the same request
    // and gets the delegation that was already created, not a second one.
    mine.key = mine.key || crypto.randomUUID();
    creating = true; $('btn-create').disabled = true; $('new-error').textContent = '';
    api('POST', '/api/delegate', { preflight_id: mine.preflight_id, preflight_digest: mine.preflight_digest,
                                   call_limit: mine.call_limit, scarce_limit: mine.scarce_limit }, mine.key)
      .then(function (res) {
        creating = false;
        if (res.status !== 202) { $('new-error').textContent = message(res); invalidatePre(); return; }
        invalidatePre(); openDetail(res.data.id);
      }, function () {
        creating = false;
        if (pre === mine) $('btn-create').disabled = false;
        $('new-error').textContent = '无法连接本机服务，创建请求未确认送达。再点一次「创建」会重发同一请求，不会建出第二个委派。';
      });
  }

  // ---- detail
  var historyTrace = createDelegateHistory({api, el, figure, toolName, chip, STATUS, TASK, SLOT_LOOK});
  // ---- activity log of the calls in flight (§10.1). One line per event the tool printed:
  // time since the call began, kind of event, size. Read by byte range and merged by offset, so
  // a repeated or late notice adds nothing. The log is ASCII: a character is a byte.
  var activity = {};                                  // artifact id -> { text, want, busy, meta }
  function drawActivity() {
    var box = $('d-activity'), ids = Object.keys(activity);
    box.hidden = !ids.length;
    if (box.hidden) { box.replaceChildren(); return; }
    var blocks = [el('p', '运行中的调用每输出一个事件记一行：用时、事件类型、字节数。不含模型的文字。')];
    blocks[0].className = 'hint';
    ids.forEach(function (aid) {
      var a = activity[aid], m = a.meta;
      var who = m.purpose === 'execute' ? m.task_id + (m.attempt > 1 ? '（第 ' + m.attempt + ' 次）' : '') :
        m.purpose === 'synthesize' ? 'Synthesizer 汇总' : 'Orchestrator 规划';
      var lines = a.text.split('\n').filter(Boolean), pre = el('pre', lines.slice(-40).join('\n') || '等待输出');
      pre.setAttribute('aria-label', who + ' 的活动日志');
      blocks.push(el('h4', who + ' · 活动 ' + lines.length + ' 条'), pre);
    });
    box.replaceChildren.apply(box, blocks);
    box.querySelectorAll('pre').forEach(function (p) { p.scrollTop = p.scrollHeight; });
  }
  function pullActivity(id, aid) {
    var a = activity[aid];
    if (!a || a.busy || a.want <= a.text.length) return;
    var from = a.text.length;
    a.busy = true;
    api('GET', '/api/delegate/' + id + '/artifacts/' + aid + '?start=' + from + '&end=' + a.want).then(function (res) {
      a.busy = false;
      if (current !== id || activity[aid] !== a) return;
      if (res.status !== 200 || res.data.start !== from || res.data.end <= from) { a.want = a.text.length; return; }
      a.text += res.data.text; drawActivity(); pullActivity(id, aid);
    }, function () { a.busy = false; });
  }
  function noteActivity(id, aid, bytes) {
    var a = activity[aid];
    if (!a || !(bytes > a.want)) return;               // unknown log, or a notice already acted on
    a.want = bytes; pullActivity(id, aid);
  }
  function syncActivity(d) {
    var live = {};
    (d.streams || []).forEach(function (s) {
      var a = activity[s.artifact_id] || { text: '', want: 0, busy: false, meta: s };
      live[s.artifact_id] = a; a.meta = s;
      if (s.published_bytes > a.want) a.want = s.published_bytes;
    });
    activity = live; drawActivity();
    Object.keys(live).forEach(function (aid) { pullActivity(d.id, aid); });
  }
  function clearDetail() {
    activity = {}; drawActivity();
    historyTrace.clear();
    reportText = '';
    $('d-report').hidden = true;
    $('d-report-text').textContent = '';
    $('d-readable').replaceChildren();
    hideTip();
  }
  // A finished delegation has no stream. So that one deleted from somewhere else does not stay
  // on the page with its actions, the page looks at it every ENDED_WATCH ms while it is in view.
  var ENDED_WATCH = 30000, watch = null;
  function watchEnded(id) {
    if (watch) clearInterval(watch);
    var mine = gen;
    watch = setInterval(function () {
      if (mine !== gen || id !== current) { clearInterval(watch); watch = null; return; }
      if (document.hidden) return;
      refresh().then(function (state) { if (mine === gen && state === 'gone') gone(); });
    }, window.DELEGATE_ENDED_WATCH_MS || ENDED_WATCH);
  }
  function stopPolling() {
    gen++;                                                          // whatever was pending belongs to the old page
    if (watch) { clearInterval(watch); watch = null; }
    if (timer) { clearTimeout(timer); timer = null; }
    if (stream) { stream.abort(); stream = null; }
  }
  function busy(on) { sending = on; $('detail').setAttribute('aria-busy', on ? 'true' : 'false'); }
  function gone() {
    stopPolling();
    document.querySelectorAll('#detail [data-action], #d-plan, #d-tasks, #d-wait').forEach(function (n) { n.hidden = true; });
    // Nothing of a deleted delegation can be acted on or read any more. The role bindings and
    // the call history carry no action mark, and left in place they only lead to requests that fail.
    $('d-team').hidden = true; $('d-team').open = false;
    historyTrace.clear();
    $('d-report').hidden = true;
    if (!snap) $('d-goal').textContent = '这次委派已不存在';
    $('d-error').textContent = '这次委派已被删除，页面不再更新。请返回列表。';
    conn('已连接');
  }
  function openDetail(id) {
    stopPolling(); clearDetail(); current = id; planDirty = false; snap = null; shown = ''; retries = 0;
    busy(false); $('d-error').textContent = '';
    $('d-goal').textContent = '正在读取委派…';
    $('d-meta').replaceChildren();
    $('d-unknown').replaceChildren();
    document.querySelectorAll('#detail [data-action], #d-plan, #d-tasks, #d-wait').forEach(function (n) { n.hidden = true; });
    show('detail');
    var mine = gen;
    refresh().then(function (state) {
      if (mine !== gen) return;
      if (state === 'ok') listen(id);
      else if (state === 'gone') gone();
      else if (state === 'fail') { $('d-goal').textContent = '暂时读不到这次委派，正在重试…'; reconnect(id, mine); }
    });
  }
  // Resolves to what happened, never rejects: 'ok', 'gone' (deleted), 'auth' (login took
  // over), 'stale' (the page moved on) or 'fail'. An unchanged snapshot is not drawn again.
  function refresh() {
    if (!current) return Promise.resolve('stale');
    var id = current;
    return api('GET', '/api/delegate/' + id).then(function (res) {
      if (id !== current) return 'stale';
      if (res.status === 200 && res.data.id === id) {
        if (JSON.stringify(res.data) !== shown) render(res.data);
        return 'ok';
      }
      return res.status === 404 ? 'gone' : res.status === 401 ? 'auth' : 'fail';
    }, function () { return 'fail'; });
  }
  // After a dropped stream or a failed read: snapshot first, then listen again. Waits 1, 2, 4 ...
  // 30 seconds while it keeps failing and says so; a stream that delivers anything resets the wait.
  function reconnect(id, mine, now) {
    var wait = now ? 0 : Math.min(30000, 1000 * Math.pow(2, retries));
    if (wait) conn(retries ? '连接已断开，' + Math.round(wait / 1000) + ' 秒后重试' : '连接已断开，正在重连');
    timer = setTimeout(function () {
      timer = null;
      if (mine !== gen) return;
      refresh().then(function (state) {
        if (mine !== gen) return;
        if (state === 'ok') { if (!snap || !stream) listen(id); }
        else if (state === 'gone') gone();
        else if (state === 'fail') { retries++; reconnect(id, mine); }
      });
    }, wait);
  }
  // State events arrive on one stream. An event frame means "take a new snapshot"; a comment
  // frame is only the keep-alive and means nothing. One page never holds two streams.
  function listen(id) {
    if (id !== current || !snap || snap.id !== id) return;
    if (['done', 'failed', 'canceled'].indexOf(snap.status) >= 0) return;      // render() has set the slow watch
    if (timer) { clearTimeout(timer); timer = null; }
    if (stream) stream.abort();
    var ctl = new AbortController(), mine = gen; stream = ctl;
    var live = function () { return mine === gen && stream === ctl; }, got = false;
    var dropped = function () { if (!live()) return; stream = null; ctl.abort(); reconnect(id, mine); };
    // The service ends a stream itself after the last event of a finished delegation and after a
    // reset. That is not a lost connection: take the snapshot at once. Twice within two seconds
    // is treated as a failure, so a stream that keeps closing cannot turn into a busy loop.
    var ended = function () {
      if (!live()) return;
      if (!got || Date.now() - lastQuick < 2000) { retries++; return dropped(); }
      lastQuick = Date.now(); stream = null; ctl.abort(); reconnect(id, mine, true);
    };
    fetch('/api/delegate/stream/' + id + '?after=' + encodeURIComponent(snap.cursor),
          { headers: { Authorization: 'Bearer ' + session }, credentials: 'omit', signal: ctl.signal })
      .then(function (r) {
        if (!live()) return;
        if (r.status === 404) return gone();
        if (r.status === 401) { if (session) { session = null; login(true); } return; }
        if (r.status !== 200) { retries++; return dropped(); }
        conn('已连接');
        var reader = r.body.getReader(), text = new TextDecoder(), buffer = '', pending = false;
        (function pump() {
          reader.read().then(function (chunk) {
            if (!live()) return;
            if (chunk.done) return ended();
            buffer += text.decode(chunk.value, { stream: true });
            var frames = buffer.split('\n\n'); buffer = frames.pop();
            var events = frames.filter(function (f) {
              return f.split('\n').some(function (line) { return line && line.charAt(0) !== ':'; });
            });
            // A progress notice says how much of a log may be read: fetch that range and leave
            // the snapshot alone. Any other event still means "take a new snapshot".
            var other = events.filter(function (f) {
              if (!/^event: output_progress$/m.test(f)) return true;
              var data = (f.split('\n').filter(function (line) { return line.indexOf('data: ') === 0; })[0] || '').slice(6);
              try { var p = JSON.parse(data); noteActivity(id, p.artifact_id, p.published_bytes); } catch (e) { return true; }
              return false;
            });
            if (events.length) { retries = 0; got = true; }
            if (other.length) {
              if (!pending) { pending = true; setTimeout(function () { pending = false; if (live()) refresh().then(function (state) { if (state === 'gone' && live()) gone(); }); }, 120); }
            }
            pump();
          }, dropped);
        })();
      }, function () { retries++; dropped(); });
  }
  function drawPlan(tasks, materials) {
    var list = $('plan-steps');
    list.replaceChildren();
    $('plan-summary').textContent = planDirty ? '已编辑，请重新预览任务分配' : '任务分配';
    if (planDirty) return;
    tasks.forEach(function (t) {
      var item = el('li'), desc = el('div');
      var m = materials && materials[t.id], note = '';
      if (m) {
        note = '  ·  ' + (!m.selected ? '全部材料，' + m.files + ' 个文件' : m.files ? '材料 ' + m.files + ' 个文件' : '不带材料');
        if (m.files) note += '，' + (m.bytes < 1024 ? m.bytes + ' 字节' : Math.round(m.bytes / 1024) + ' KiB');
      }
      desc.append(el('b',t.title),el('small', t.slot_id + '  ·  ' + (t.depends_on.length ? '依赖 ' + t.depends_on.join('、') : '无前置任务') + note));
      if (m && m.not_full) { var cut = el('small', m.not_full + ' 个文件超出文本预算，不会完整提供。可在计划中用 material_paths 缩小该任务的材料。'); cut.className = 'pre-warn'; desc.appendChild(cut); }
      item.append(el('code', t.id), desc);
      list.appendChild(item);
    });
  }
  var ACTION_HINTS = {
    'd-rename': '改名：只改列表和详情里显示的名称，委派目标原文不变；留空则恢复自动提取的标题。',
    'd-clone': '复制为新委派：用原委派的目标、成功标准、目录、编排模式和提问开关预填新建表单；授权和预算不继承，需要重新预检。',
    'd-purge': '清理中间文件：删除只读副本、调用目录和中间产物，保留最终报告；清理后中间产物不能再查看。',
    'd-delete': '删除委派：删除本次委派的全部记录和文件，不可恢复。',
    'd-resume': '续跑：为未完成的任务新建调用继续执行，会计入调用次数。',
    'd-budget': '增额：调高调用硬上限（只能调高）；使用稀缺额度时也可一起调高稀缺上限。',
    'd-synthesize': '提前汇总：终止并跳过未完成的任务，只用已放行的结果生成部分报告。',
    'd-retry-synthesis': '重试汇总：重新生成最终报告，新增一次调用。',
    'd-finish': '标记失败并结束：没有可用结果时结束本次委派，结束后不可续跑。',
    'd-interrupt': '中止：终止进行中的调用，它们已计入已用次数；之后可以续跑或永久取消。',
    'd-cancel': '永久取消：结束本次委派且不可续跑，已用的调用不会退回。'
  };
  function renderActionHints() {
    var list = $('d-actions-hint');
    list.replaceChildren();
    Object.keys(ACTION_HINTS).forEach(function (id) { if (!$(id).hidden) list.appendChild(el('li', ACTION_HINTS[id])); });
    if (!list.children.length) list.appendChild(el('li', '当前状态下没有可用的操作，只能返回列表。'));
  }
  function render(d) {
    snap = d; shown = JSON.stringify(d);
    var can = function (a) { return d.allowed_actions.indexOf(a) >= 0; };
    document.querySelectorAll('#detail [data-action]').forEach(function (b) { b.hidden = !can(b.dataset.action); });
    renderActionHints();
    var unknown = $('d-unknown'); unknown.textContent = '';
    d.unknown_calls.forEach(function (u) {
      var p = el('p', '调用 ' + u.id + (u.task_id ? '（' + u.task_id + '）' : '') + ' 的退出尚未确认，仍占用并发名额和槽位。 ');
      p.className = 'banner';
      var b = el('button', '核验退出');
      b.addEventListener('click', function () {
        b.disabled = true;
        api('POST', '/api/delegate/' + d.id + '/recheck', { invocation_id: u.id, epoch: u.epoch }).then(function (res) {
          if (d.id !== current) return;
          b.disabled = false;
          if (res.status === 200 && !res.data.cleared) $('d-error').textContent = '证据不足，保持隔离：进程或启动锁仍在。';
          else if (res.status !== 200) $('d-error').textContent = message(res);
          refresh();
        }, function () { b.disabled = false; if (d.id === current) $('d-error').textContent = '无法连接本机服务，尚未核验。'; });
      });
      p.appendChild(b); unknown.appendChild(p);
    });
    var title = d.title || d.goal;
    $('d-goal').textContent = title;
    $('d-original').hidden = title === d.goal;
    $('d-original').querySelector('p').textContent = d.goal;
    var mode = d.effective_pattern === d.pattern ? PATTERN_NAMES[d.pattern] : '自动（原选' + PATTERN_NAMES[d.pattern].split(' · ')[0] + '）';
    var meta = $('d-meta');
    meta.replaceChildren(statusChip(d.status,STATUS[d.status] || d.status),el('span',mode),
      el('span','并发 ' + d.concurrency.active + ' / ' + d.concurrency.limit),
      el('span','已用 ' + d.budget.used + ' / 上限 ' + d.budget.call_limit + (d.budget.reserved ? '（已预留 ' + d.budget.reserved + '）' : '')));
    if (d.outcome) meta.appendChild(el('span',d.outcome === 'complete' ? '完整交付 · 未经验收' : '部分交付'));
    var wait = '', round = d.coordination && d.coordination.open;
    if (d.status === 'awaiting_approval') wait = d.manual_draft ? '你追加的任务等待批准。批准或撤销之前不会派发任何任务。' :
      round ? 'Orchestrator 提出了调整建议，等待你决定。决定之前不会派发任何任务，也不能答复任务的提问。' :
      '等待你批准计划。批准前不会派发任何任务。';
    else if (d.wait && d.wait.kind === 'proposal') wait = d.wait.ready ?
      '进行中的调用已结束，仍暂停派发新任务。请在下方生成追加任务的预览，或撤销追加。' :
      '你发起了追加任务，已暂停派发新任务。等进行中的调用结束后，可以生成预览。';
    else if (d.wait && d.wait.kind === 'coordination') wait = round.state === 'consulting' ?
      '正在向 Orchestrator 征询建议（第 ' + d.coordination.rounds.used + ' / ' + d.coordination.rounds.max + ' 轮）。这一轮结束前不派发新任务，也不能答复任务的提问。' :
      '出现了需要协调的情况，已暂停派发新任务。等进行中的调用结束后，向 Orchestrator 征询一次建议。';
    else if (d.status === 'needs_attention') wait = d.reason === 'view_compromised' ? '只读材料副本完整性校验未通过，已停止派发并禁止放行与汇总。请标记失败并结束或永久取消后重新创建委派。' :
      d.reason === 'budget' ? '预算不足，剩余任务无法领取。可以增额，或用已有结果提前汇总。' :
      d.reason === 'capability' ? '部分角色的工具能力已失效，请重新验证后点击续跑，或用已有结果提前汇总。' :
      d.reason === 'coordination_failed' ? '上一轮协调没有得到可用的建议（原因见协调记录），这种编排模式靠协调安排下一步，所以没有自动汇总。可以用「追加任务」自己加上下一步，或用已有结果提前汇总。' :
      d.reason === 'approval' ? '有中止的任务等待你确认。可以单项重试，或续跑全部。' : d.tasks.some(function (t) { return t.decision; }) ? '有任务提出了需要你决定的问题，见下方任务表。选一个答复后该任务会带着它重新执行，新增一次调用。' : '有任务失败，受它阻塞的任务不会继续。可以重试失败项、换模型重试，或用已有结果提前汇总。';
    else if (d.status === 'interrupted') wait = (d.reason === 'restart' ? '服务重启后已中断，未重发任何调用。' : '已中止。') + '续跑会为未完成的任务新建调用。';
    else if (d.status === 'stopping' || d.status === 'draining' || d.status === 'canceling') wait = '正在回收进行中的调用，回收完成前不会进入下一状态。';
    else if (d.status === 'failed' && d.error) wait = '失败：' + d.error.code + (d.error.details && d.error.details.message ? '，' + d.error.details.message : '');
    $('d-wait').hidden = !wait; $('d-wait').textContent = wait;
    syncActivity(d);

    renderCoord(d);
    renderAppend(d);
    renderDeps(d);
    var planBox = $('d-plan');
    planBox.hidden = !(d.plan && can('approve')) || !!round || !!d.manual_draft;      // those have their own cards
    if (!planBox.hidden) {
      drawCoordSettings(d);
      planBox.dataset.revision = d.revision; planBox.dataset.version = d.plan.version; planBox.dataset.digest = d.plan.digest;
      planBox.dataset.limit = d.plan.limits.call_limit; planBox.dataset.scarce = d.plan.limits.scarce_limit;
      $('d-plan-meta').textContent = '版本 ' + d.plan.version + ' ｜ ' + reviewSummary(d.plan) +       // the calls have their own line below
        (d.plan.shape ? ' ｜ 形状：' + PATTERN_NAMES[d.plan.shape].split(' · ')[0] : '');
      drawPlanCalls(d.plan);
      drawPlan(d.plan.body.tasks, d.plan.materials);
      loadPlanQuota(d);
      if (planDraft && planDraft.id === d.id) {                   // typed before the session ran out
        $('d-plan-json').value = planDraft.text; planDirty = true; drawPlan([]);
        $('d-error').textContent = '已恢复登录到期前尚未预览的计划修改，请重新预览。';
      }
      if (!planDirty) {
        var json = JSON.stringify({ schema_version: 3, tasks: d.plan.body.tasks }, null, 1);
        if ($('d-plan-json').value !== json) $('d-plan-json').value = json;      // keeps the caret when nothing changed
      }
      $('d-approve').textContent = '批准并开始 · 上限 ' + d.plan.limits.call_limit + ' 次';
      $('d-approve').disabled = planDirty;
      approveWhy();
    }
    if (planDraft && planDraft.id === d.id) planDraft = null;
    var roles = d.roles || [], teamBox = $('d-team'), teamList = teamBox.querySelector('ul');
    teamBox.hidden = !roles.some(function (r) { return r.allowed_actions.indexOf('rebind') >= 0; });
    if (teamBox.hidden) teamBox.open = false;
    teamList.textContent = '';
    roles.filter(function (r) { return r.role === 'Subagents'; }).concat(roles.filter(function (r) { return r.role !== 'Subagents'; })).forEach(function (r) {
      // the plan is made, so Orchestrator is not called again; P1 never calls Coordinator
      if (r.role === 'Orchestrator' || (r.role === 'Coordinator' && caps && caps.phase === 'P1')) return;
      var li = el('li'); li.appendChild(el('b', r.label)); li.appendChild(el('span', bindingText(r)));
      if (r.allowed_actions.indexOf('rebind') >= 0) {
        var change = el('button', '更换'); change.type = 'button'; change.setAttribute('aria-label', '更换 ' + r.label + ' 的工具和模型');
        change.addEventListener('click', function () { openRebind(r, null); });
        li.appendChild(change);
      } else if (d.allowed_actions.indexOf('rebind') >= 0) li.appendChild(chip('调用进行中', 'plain'));
      teamList.appendChild(li);
    });
    var rows = d.tasks;
    $('d-tasks').hidden = rows.length === 0;
    var body = $('d-tasks').querySelector('tbody');
    // The table is rebuilt on every snapshot. A note being typed is kept, with the caret, across that.
    var typing = document.activeElement && body.contains(document.activeElement) ? document.activeElement.getAttribute('data-note') : null;
    var caret = typing ? document.activeElement.selectionStart : 0;
    body.textContent = '';
    rows.forEach(function (t) {
      var tr = el('tr');
      var note = t.status === 'done' ? verdictNote(t) : t.status === 'failed' ? (t.decision ? '需要你决定：' + t.decision.question : t.reason === 'needs_decision' ? '提出过一个问题，现在无法作答' : t.reason === 'decision_disabled' ? '任务提了问题，但这次委派已关闭提问（已拒收），可重试或换模型' : t.reason === 'decision_limit' ? '提问次数已用完（每个任务最多 2 次），可重试' : t.reason === 'quota_exhausted' ? '额度已用完，重试无效，请换模型' : t.reason === 'auth_failed' ? '工具报告登录未通过；连不上网络时它也是这样报的，从输出分不出是哪一种。请先确认网络正常再重试，仍失败请在终端重新登录该工具，或换模型' : t.reason === 'result_invalid' ? '模型返回内容不符合 JSON 格式约定（已拒收），可重试或换模型' : t.reason === 'prompt_too_large' ? '提示词超过该工具命令行能接受的长度，原样重试无效。请减少该任务的材料，或换模型重试' : t.reason === 'cli_option_rejected' ? '工具拒绝了一个命令行参数，多半是它升级后不再接受。原样重试无效；参数名见执行过程，需要更新适配器并重新准入，或换模型' : t.reason || '') : t.status === 'blocked' ?
        '受 ' + t.blockers.map(function (b) { return b.task; }).join('、') + ' 阻塞' : t.needs_confirmation ? '已中止，待确认' :
        t.status === 'skipped' ? (t.reason === 'user_skip' ? '已由你跳过' : '提前汇总时跳过') :
        t.status === 'canceled' && t.reason === 'user_cancel' ? '已由你取消，可重新执行或跳过' : (WAIT[t.wait] || '');
      if (t.cancel_pending) note = (t.cancel_pending === 'review' ? '正在取消验收' : '正在取消任务') + '，等调用结束';
      var went_without = (d.waivers || []).filter(function (w) { return w.child_task_id === t.id && w.state !== 'voided'; })
        .map(function (w) { return w.parent_task_id; });
      if (went_without.length) note += (note ? '；' : '') + '没有取得 ' + went_without.join('、') + ' 的结果（已豁免）';
      var held = t.status === 'done' && (t.verdict === 'unverified' || t.verdict === 'unapproved');
      [t.id + ' ' + t.title, t.slot_label || t.slot_id, t.depends_on.join('、') || '—',
       (t.status === 'done' && VERDICT[t.verdict]) || TASK[t.status] || t.status, note]
        .forEach(function (x, i) {
          var td = el('td');
          if (i === 1 && /^Subagent [0-9]+$/.test(x)) {
            var index = Number(x.slice(9)) - 1;
            if (index >= 0) td.appendChild(figure({look:SLOT_LOOK[index % SLOT_LOOK.length]},30));
          }
          td.append(i === 3 ? statusChip(held ? 'blocked' : t.status,x) : x || '');
          tr.appendChild(td);
        });
      var cell = el('td');
      if (t.decision && t.allowed_actions.indexOf('decide') >= 0) {
        // R06: one button per offered answer. Choosing one runs the task again with it.
        var noteKey = d.id + '/' + t.id + '/' + t.attempt;
        var noteBox = el('input'); noteBox.type = 'text'; noteBox.className = 'note';
        noteBox.maxLength = 300;                     // at most 1024 bytes in UTF-8, the service's limit
        noteBox.placeholder = '补充说明（可选），随所选答复一起交给任务';
        noteBox.setAttribute('aria-label', t.id + ' 的补充说明');
        noteBox.setAttribute('data-note', noteKey);
        noteBox.value = decisionNotes[noteKey] || '';
        noteBox.addEventListener('input', function () { decisionNotes[noteKey] = noteBox.value; });
        cell.appendChild(noteBox);
        if (typing === noteKey) setTimeout(function () { noteBox.focus(); noteBox.setSelectionRange(caret, caret); }, 0);
        t.decision.options.forEach(function (text, index) {
          var pick = el('button', text); pick.className = 'decide';
          pick.setAttribute('aria-label', t.id + ' 选择：' + text);
          pick.addEventListener('click', function () {
            var note = noteBox.value.trim();
            if (!confirm('问题：' + t.decision.question + '\n选择：' + text + (note ? '\n补充说明：' + note : '') + '\n\n' + t.id + ' 会带着这个答复重新执行，新增一次调用。继续吗？')) return;
            var answer = { expected_revision: d.revision, attempt: t.attempt, option: index };
            if (note) answer.note = note;
            command('/task/' + t.id + '/decide', answer);
          });
          cell.appendChild(pick);
        });
      } else if (t.decision && round) {
        // §3.5.1: the question stays on the page; its answers are off until the round is over
        t.decision.options.forEach(function (text) {
          var off = el('button', text); off.className = 'decide'; off.disabled = true;
          cell.appendChild(off);
        });
        cell.appendChild(el('small', '协调进行中，结束后才能答复'));
      }
      // P2 single-task commands. Each one says what it costs or gives up before it is sent.
      [['cancel_review', '取消验收', '取消 ' + t.id + ' 的这次验收。执行结果保留，记为未验证，之后可以仅重验。继续吗？', { scope: 'review' }],
       ['cancel', '取消任务', '取消 ' + t.id + '。正在进行的调用会被终止，已用的调用不退回；之后可以重新执行或跳过。继续吗？', { scope: 'task' }],
       ['skip', '跳过', '跳过 ' + t.id + ' 后它不会再执行，依赖它的任务会一直受阻，报告只能是部分交付。这一步不能撤销。继续吗？', { confirm: true }]
      ].forEach(function (a) {
        if (t.allowed_actions.indexOf(a[0]) < 0) return;
        var b2 = el('button', a[1]); b2.setAttribute('aria-label', a[1] + ' ' + t.id);
        b2.addEventListener('click', function () {
          if (!confirm(a[2])) return;
          var body = { expected_revision: d.revision, attempt: t.attempt };
          Object.keys(a[3]).forEach(function (k) { body[k] = a[3][k]; });
          command('/task/' + t.id + '/' + (a[0] === 'skip' ? 'skip' : 'cancel'), body);
        });
        cell.appendChild(b2);
      });
      (t.waivable || []).forEach(function (parentId) {
        var parent = rows.filter(function (x) { return x.id === parentId; })[0];
        if (!parent) return;
        var wv = el('button', '不等 ' + parentId); wv.setAttribute('aria-label', t.id + ' 不等 ' + parentId + ' 的结果继续');
        wv.addEventListener('click', function () {
          if (!confirm('让 ' + t.id + ' 在没有 ' + parentId + ' 结果的情况下继续。' + parentId + ' 的内容不会交给它，这次委派的报告只能是部分交付，之后即使 ' + parentId + ' 通过也不会改变。继续吗？')) return;
          command('/task/' + t.id + '/waive-edge', { expected_revision: d.revision, attempt: t.attempt, parent: parentId,
                                                     parent_attempt: parent.attempt, acknowledge: true });
        });
        cell.appendChild(wv);
      });
      if (t.allowed_actions.indexOf('review_again') >= 0) {
        var again = el('button', '仅重验'); again.setAttribute('aria-label', '仅重验 ' + t.id);
        again.addEventListener('click', function () {
          if (!confirm('把 ' + t.id + ' 的同一份结果再交给 Coordinator 验收一次。不重新执行，新增一次调用。继续吗？')) return;
          command('/task/' + t.id + '/review-again', { expected_revision: d.revision, attempt: t.attempt,
                                                       artifact_sha256: t.artifact_sha256 });
        });
        cell.appendChild(again);
      }
      if (t.allowed_actions.indexOf('retry') >= 0) {
        var b = el('button', held ? '重新执行' : '重试'); b.setAttribute('aria-label', (held ? '重新执行 ' : '重试 ') + t.id);
        b.addEventListener('click', function () {
          if (!confirm(held ? '重新执行 ' + t.id + ' 会放弃现有的结果，新增一次执行和一次验收，共两次调用。继续吗？'
                            : '重试 ' + t.id + ' 会新增' + (t.must_review ? '一次执行和一次验收，共两次调用' : '一次调用') + '，并恢复整单调度，从未启动的任务会随之派发。继续吗？')) return;
          command('/task/' + t.id + '/retry', { expected_revision: d.revision, attempt: t.attempt });
        });
        cell.appendChild(b);
        var slot = roles.filter(function (r) { return r.role === 'Subagents' && r.slot_id === t.slot_id; })[0];
        if (slot && slot.allowed_actions.indexOf('rebind') >= 0) {
          var swap = el('button', '换模型重试'); swap.setAttribute('aria-label', '换模型重试 ' + t.id);
          swap.addEventListener('click', function () { openRebind(slot, t); });
          cell.appendChild(swap);
        }
      }
      tr.appendChild(cell);
      body.appendChild(tr);
    });
    historyTrace.update(d);
    if (d.final_artifact_id && $('d-report').hidden) {
      api('GET', '/api/delegate/' + d.id + '/artifacts/' + d.final_artifact_id).then(function (res) {
        if (d.id !== current || !session) return;
        if (res.status === 200) {
          reportText = res.data.text;
          historyTrace.report(reportText);
        } else $('d-error').textContent = '最终报告无法读取。';
      }).catch(function () {
        if (d.id === current) $('d-error').textContent = '最终报告读取失败，请返回列表重新打开。';
      });
    }
    if (['done', 'failed', 'canceled'].indexOf(d.status) >= 0) { stopPolling(); watchEnded(d.id); if (session) conn('已连接'); }
  }
  // ---- P2 coordination (§3.5): settings on the approval card, and the card of a suggestion that waits
  var COORD_KIND = { failure: '任务失败或验收未通过', checkpoint: '到达里程碑', escalation: '验收上报计划有问题', convergence: '无法继续且仍有缺口' };
  var COORD_REFUSED = { task_started: '任务已经开始，不能改派', recipient_changes: '目标槽位的工具或计费档不同，等于更换接收方', unknown_task: '任务不存在',
    unknown_slot: '槽位不存在', same_slot: '目标槽位与原槽位相同', slot_mismatch: '原槽位与当前不符', capability: '目标槽位未通过所需能力的验证',
    task_limit: '任务数已到上限 8 项', append_limit: '本次委派的追加额度已用完', append_off: '本次委派批准时关闭了追加', invalid: '不符合计划规则', duplicate: '与同一答复里的另一项重复', handoff_same_slot: '交接不能回到上一步的槽位',
    no_usable_result: '还没有可用结果，不能汇总' };
  var coordPicked = {};            // trigger id -> ids the user ticked, kept across snapshots
  function roundName(d) {
    var box = d.coordination.open;
    return { trigger_id: box.trigger_id, snapshot_digest: box.snapshot_digest };
  }
  // Whether tasks may be added after approval, by a round or by hand, and how many (M63-001).
  // It is sent with coordination on or off: the user can add tasks by hand either way.
  function readAppendSettings() {
    if (!(caps && caps.append_settings)) return {};       // a service older than v6.3 refuses the keys
    var on = $('c-append').checked;
    return { allow_append: on, append_limit: on ? Number($('c-append-limit').value) : 0 };
  }
  function readCoordSettings() {
    var append = readAppendSettings();
    if (!$('c-on').checked) return Object.assign({ enabled: false, max_rounds: 0, triggers: [], checkpoint_task_ids: [] }, append);
    var kinds = [], marks = [];
    $('c-triggers').querySelectorAll('input:checked').forEach(function (i) { kinds.push(i.value); });
    $('c-mark-list').querySelectorAll('input:checked').forEach(function (i) { marks.push(i.value); });
    return Object.assign({ enabled: true, max_rounds: Number($('c-rounds').value), triggers: kinds,
             checkpoint_task_ids: kinds.indexOf('checkpoint') >= 0 ? marks : [] }, append);
  }
  // A greyed approve button said nothing about why (a user was stuck on it twice, 2026-12-27).
  function approveWhy() {
    var why = $('d-approve-why'), off = $('d-approve').disabled;
    why.hidden = !off;
    why.textContent = off ? '计划或协调设置已改动，「批准并开始」暂不可用：请先点「重新预览」，通过后再批准。' : '';
  }
  function syncCoordSettings() {
    $('c-more').hidden = !$('c-on').checked;
    var appendable = !!(caps && caps.append_settings);
    $('c-append-row').hidden = !appendable; $('c-append-hint').hidden = !appendable;
    $('c-append-more').hidden = !$('c-append').checked;
    $('c-marks').hidden = !$('c-triggers').querySelector('input[value=checkpoint]').checked;
  }
  function drawCoordSettings(d) {
    var box = $('d-coord-set');
    box.hidden = !(caps && caps.coordination) || d.plan_version !== 0;
    if (box.hidden || planDirty) return;                 // the user's unsaved choices are not overwritten
    var set = (d.plan.body.coordination) || { enabled: false, max_rounds: 0, triggers: [], checkpoint_task_ids: [] };
    $('c-on').checked = !!set.enabled;
    if (set.enabled) $('c-rounds').value = String(set.max_rounds);
    // A plan drafted before v6.3 has neither key: it allows appending, up to three.
    $('c-append').checked = set.allow_append !== false;
    $('c-append-limit').value = String(set.allow_append && set.append_limit ? set.append_limit : 3);
    $('c-triggers').querySelectorAll('input').forEach(function (i) {
      i.checked = set.enabled ? set.triggers.indexOf(i.value) >= 0 : i.value === 'failure';
    });
    var list = $('c-mark-list'); list.textContent = '';
    d.plan.body.tasks.forEach(function (t) {
      var label = el('label'), tick = el('input'); tick.type = 'checkbox'; tick.value = t.id;
      tick.checked = set.checkpoint_task_ids.indexOf(t.id) >= 0;
      label.append(tick, ' ' + t.id); list.appendChild(label);
    });
    syncCoordSettings();
  }
  var COORD_ENDED = {
    continue: 'Orchestrator 建议按原计划继续。', approved: '已按你批准的调整继续。', finalize_adopted: '你采纳了提前汇总的建议。',
    user_discard: '你放弃了建议，按原计划继续。', budget: '余额只够原计划，没有征询 Orchestrator。', scarce_budget: '稀缺额度只够原计划，没有征询 Orchestrator。',
    rounds_exhausted: '协调轮次已用完，没有再征询 Orchestrator。', trigger_disabled: '这类情况不在批准的协调范围内，没有征询 Orchestrator。',
    capability: 'Orchestrator 的工具能力未通过验证，没有征询。', exit_unconfirmed: '有调用的退出未确认，这一轮已结束。',
    review_blocked: '有结果在等验收而 Coordinator 暂时不可用，没有征询。', view_compromised: '只读材料副本的完整性校验未通过，没有征询。',
    interrupted: '因中止而作废。', restart: '因服务重启而作废。', canceled: '因永久取消而作废。', early_synthesis: '因提前汇总而作废。',
    resolved_itself: '起因已不存在，没有征询。', nothing_applicable: 'Orchestrator 的建议都不能应用，按原计划继续。',
    response_invalid: 'Orchestrator 的答复不符合约定格式，按原计划继续。', identity_mismatch: 'Orchestrator 的答复与这一轮对不上，按原计划继续。',
    snapshot_expired: '征询期间情况有变，答复已作废，按原计划继续。', stale_epoch: '答复来自中断之前，已作废。'
  };
  function renderCoord(d) {
    var box = $('d-coord'), open = d.coordination && d.coordination.open;
    var last = d.coordination && !open ? d.coordination.last : null, tail = $('d-coord-last');
    tail.hidden = !last;
    if (last) tail.textContent = '上一轮协调（' + (COORD_KIND[last.trigger_kind] || last.trigger_kind) + '）：' +
      (COORD_ENDED[last.reason] || (last.state === 'failed' ? '征询没有成功（' + last.reason + '），按原计划继续。' : '已结束（' + last.reason + '）。')) +
      (last.charged ? ' 已用 1 次调用，同一件事不会再问。' : ' 没有产生调用。') +
      ' 协调轮次 ' + d.coordination.rounds.used + ' / ' + d.coordination.rounds.max + '。';
    box.hidden = !(open && open.state === 'awaiting_approval');
    if (box.hidden) return;
    var facts = open.facts.map(function (f) { return f.task_id + '（attempt ' + f.attempt + '，' + f.reason + '）'; });
    $('d-coord-why').textContent = '起因：' + (COORD_KIND[open.kind] || open.kind) + '。涉及 ' + facts.join('、') +
      '。第 ' + d.coordination.rounds.used + ' / ' + d.coordination.rounds.max + ' 轮。';
    $('d-coord-advice').textContent = 'Orchestrator 的说明：' + (open.advice || '（无）');
    var live = open.proposals.filter(function (p) { return p.state === 'queued' || p.state === 'drafting'; });
    var picked = coordPicked[open.trigger_id];
    if (!picked) picked = coordPicked[open.trigger_id] = live.filter(function (p) { return p.state === 'drafting'; }).map(function (p) { return p.id; });
    var drafted = live.filter(function (p) { return p.state === 'drafting'; }).map(function (p) { return p.id; }).sort().join();
    var items = $('d-coord-items'); items.textContent = '';
    var finalize = live.filter(function (p) { return p.kind === 'finalize'; })[0];
    live.forEach(function (p) {
      var li = el('li');
      if (p.kind === 'finalize') {
        li.textContent = '建议现在就用已放行的结果汇总。' + (p.body.gaps.length ? '它列出的缺口：' + p.body.gaps.map(function (g) {
          return g.task_id + (g.impact ? '（' + g.impact + '）' : ''); }).join('、') : '');
      } else {
        var label = el('label'), tick = el('input'); tick.type = 'checkbox'; tick.checked = picked.indexOf(p.id) >= 0;
        tick.addEventListener('change', function () {
          var at = picked.indexOf(p.id);
          if (tick.checked && at < 0) picked.push(p.id); else if (!tick.checked && at >= 0) picked.splice(at, 1);
          syncCoordButtons(d, drafted);
        });
        var t = p.body.task;
        label.append(tick, el('span', p.kind === 'append' ?
          '追加任务 ' + t.id + '「' + t.title + '」，由 ' + t.slot_id + ' 执行' + (t.depends_on.length ? '，依赖 ' + t.depends_on.join('、') : '') + (t.verify ? '，建议验收' : '') :
          '改派 ' + p.body.task_id + '：' + p.body.from_slot_id + ' → ' + p.body.to_slot_id));
        li.appendChild(label);
      }
      items.appendChild(li);
    });
    var refused = $('d-coord-refused'); refused.textContent = '';
    open.refused.forEach(function (r) {
      refused.appendChild(el('li', '未采纳：' + (r.kind === 'append' ? '追加 ' : r.kind === 'reassign' ? '改派 ' : '') + (r.task_id || '') + '，' +
        (COORD_REFUSED[r.reason] || r.reason) + (r.message ? '（' + r.message + '）' : '')));
    });
    var adj = d.plan && d.plan.adjustment;
    $('d-coord-cost').textContent = adj ? '已预览：计划版本 ' + d.plan.version + '，新增任务 ' + (adj.added.join('、') || '无') +
      (adj.reassigned.length ? '，改派 ' + adj.reassigned.map(function (r) { return r.task_id; }).join('、') : '') + '。还需 ' + adj.calls_needed + ' 次调用' +
      (adj.shortfall ? '，当前上限差 ' + adj.shortfall + ' 次，请先增额再预览。' : '，当前上限够用。') : (finalize ? '' : '勾选要采纳的建议，预览后再批准。');
    $('d-coord-preview').hidden = !!finalize; $('d-coord-approve').hidden = !!finalize; $('d-coord-final').hidden = !finalize;
    syncCoordButtons(d, drafted);
  }
  function syncCoordButtons(d, drafted) {
    var open = d.coordination.open, picked = coordPicked[open.trigger_id] || [];
    var same = picked.slice().sort().join() === drafted;
    $('d-coord-preview').disabled = !picked.length;
    $('d-coord-approve').disabled = !(d.plan && d.plan.adjustment && same && picked.length && d.allowed_actions.indexOf('approve') >= 0);
  }
  $('d-coord-preview').addEventListener('click', function () {
    var picked = coordPicked[snap.coordination.open.trigger_id] || [];
    command('/plan/preview', Object.assign({ expected_revision: snap.revision, proposal_ids: picked.slice() }, roundName(snap)));
  });
  $('d-coord-approve').addEventListener('click', function () {
    var adj = snap.plan.adjustment;
    if (!confirm('批准后生成计划版本 ' + snap.plan.version + '，并立即派发。新增 ' + adj.calls_needed + ' 次调用。继续吗？')) return;
    command('/approve', Object.assign({ expected_revision: snap.revision, plan_version: snap.plan.version, plan_digest: snap.plan.digest,
      call_limit: snap.plan.limits.call_limit, scarce_limit: snap.plan.limits.scarce_limit, proposal_ids: adj.proposal_ids }, roundName(snap)));
  });
  $('d-coord-final').addEventListener('click', function () {
    if (!confirm(ASK.synthesize)) return;
    command('/synthesize', Object.assign({ expected_revision: snap.revision }, roundName(snap)));
  });
  $('d-coord-discard').addEventListener('click', function () {
    if (!confirm('放弃这一轮的全部建议，按原计划继续。这一轮已用的调用不退回，同一件事不会再问。确定吗？')) return;
    command('/coordination/discard', Object.assign({ expected_revision: snap.revision }, roundName(snap)));
  });
  ['c-on', 'c-rounds', 'c-triggers', 'c-mark-list', 'c-append', 'c-append-limit'].forEach(function (id) {
    $(id).addEventListener('change', function () {
      // switched on with nothing ticked is refused at preview: start from the usual trigger
      if (id === 'c-on' && $('c-on').checked && !$('c-triggers').querySelector('input:checked'))
        $('c-triggers').querySelector('input[value=failure]').checked = true;
      planDirty = true; syncCoordSettings(); $('d-approve').disabled = true; approveWhy();
    });
  });

  // ---- dependency view and attempt history (§4): real edges, what blocks what, each round of each task
  var SVG = 'http://www.w3.org/2000/svg', depsChosen = {};
  function svgEl(tag, attrs, text) {
    var n = document.createElementNS(SVG, tag);
    Object.keys(attrs || {}).forEach(function (k) { n.setAttribute(k, attrs[k]); });
    if (text != null) n.textContent = text;
    return n;
  }
  function renderDeps(d) {
    var box = $('d-deps'), svg = $('d-deps-svg'), by = {}, nodes = [];
    d.tasks.forEach(function (t) { by[t.id] = t; nodes.push(t); });
    ((d.plan && d.plan.state === 'draft' && d.plan.body.tasks) || []).forEach(function (t) {       // not approved yet
      if (!by[t.id]) { by[t.id] = { id: t.id, title: t.title, depends_on: t.depends_on, slot_id: t.slot_id, draft: true, blockers: [] }; nodes.push(by[t.id]); }
    });
    box.hidden = !nodes.length;
    if (box.hidden) return;
    var depth = {};
    function level(t) {
      if (depth[t.id] != null) return depth[t.id];
      depth[t.id] = 0;
      t.depends_on.forEach(function (x) { if (by[x]) depth[t.id] = Math.max(depth[t.id], level(by[x]) + 1); });
      return depth[t.id];
    }
    var cols = [], W = 176, H = 46, GX = 54, GY = 16, at = {};
    nodes.forEach(function (t) { var k = level(t); (cols[k] = cols[k] || []).push(t); });
    cols.forEach(function (col, k) { col.forEach(function (t, i) { at[t.id] = { x: 8 + k * (W + GX), y: 8 + i * (H + GY) }; }); });
    var rows = Math.max.apply(null, cols.map(function (c) { return c.length; }));
    svg.textContent = '';
    svg.setAttribute('width', 16 + cols.length * (W + GX) - GX); svg.setAttribute('height', 16 + rows * (H + GY) - GY);
    var waived = {};
    (d.waivers || []).forEach(function (w) { if (w.state !== 'voided') waived[w.parent_task_id + '>' + w.child_task_id] = true; });
    nodes.forEach(function (t) {
      t.depends_on.forEach(function (x) {
        if (!at[x]) return;
        var a = at[x], b = at[t.id], x1 = a.x + W, y1 = a.y + H / 2, x2 = b.x, y2 = b.y + H / 2, mid = (x1 + x2) / 2;
        var root = (t.blockers || []).some(function (r) { return r.task === x; });
        svg.appendChild(svgEl('path', { d: 'M' + x1 + ' ' + y1 + ' C' + mid + ' ' + y1 + ' ' + mid + ' ' + y2 + ' ' + x2 + ' ' + y2,
                                        class: waived[x + '>' + t.id] ? 'waived' : root ? 'root' : '' }));
      });
    });
    nodes.forEach(function (t) {
      var p = at[t.id], state = t.draft ? '待批准' : (t.status === 'done' && VERDICT[t.verdict]) || TASK[t.status] || t.status;
      var g = svgEl('g', { class: 'node ' + (t.draft ? 'draft' : t.status) + (depsChosen[d.id] === t.id ? ' on' : ''), tabindex: '0', role: 'button',
                           'aria-label': t.id + ' ' + state });
      g.appendChild(svgEl('title', {}, [t.title, t.slot_label || t.slot_id, state, t.brief].filter(Boolean).join(' · ')));
      g.appendChild(svgEl('rect', { x: p.x, y: p.y, width: W, height: H }));
      var title = (t.title || ''); if (title.length > 14) title = title.slice(0, 13) + '…';
      g.appendChild(svgEl('text', { x: p.x + 10, y: p.y + 19 }, t.id + ' ' + title));
      g.appendChild(svgEl('text', { x: p.x + 10, y: p.y + 36, class: 'sub' }, state + ' · ' + (t.slot_label || t.slot_id) + (t.attempt > 1 ? ' · 第 ' + t.attempt + ' 次' : '')));
      if (!t.draft) {
        var pick = function () { depsChosen[d.id] = t.id; renderDeps(d); showRounds(d, t); };
        g.addEventListener('click', pick);
        g.addEventListener('keydown', function (ev) { if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); pick(); } });
      }
      svg.appendChild(g);
    });
    var note = $('d-deps-note'), used = {};
    nodes.forEach(function (t) { used[t.slot_id] = true; });
    var idle = d.effective_pattern === 'routing' ? (d.roles || []).filter(function (r) { return r.role === 'Subagents' && !used[r.slot_id]; }).map(function (r) { return r.label; }) : [];
    note.hidden = !idle.length; note.textContent = idle.length ? '本次未指派的槽位：' + idle.join('、') : '';
    if (!depsChosen[d.id]) $('d-deps-history').hidden = true;
  }
  function showRounds(d, t) {
    var box = $('d-deps-history'), id = d.id;
    box.hidden = false; box.textContent = '正在读取 ' + t.id + ' 的各次调用…';
    api('GET', '/api/delegate/' + id + '/trace').then(function (res) {
      if (id !== current || depsChosen[id] !== t.id) return;
      box.textContent = '';
      if (res.status !== 200) { box.textContent = '读取失败：' + message(res); return; }
      var calls = res.data.calls.filter(function (c) { return c.task_id === t.id; });
      var line = function (c) {
        var secs = c.started_at && c.ended_at ? '，' + (c.ended_at - c.started_at).toFixed(1) + ' 秒' : '';
        var end = c.purpose === 'review' ? (c.decision ? ({ pass: '通过', redo: '要求返工', reject: '拒绝' })[c.decision] || c.decision : '没有得出判定（' + c.state + '）') :
          c.state === 'succeeded' && c.attempt_state === 'succeeded' ? '已产出结果' : (c.error || c.attempt_state || c.state);
        return el('li', '第 ' + c.attempt + ' 次 · ' + c.tool + ' · ' + (c.actual_model || c.requested_model) + ' · ' + end + secs);
      };
      [['执行轮次', 'execute'], ['验收轮次', 'review']].forEach(function (pair) {
        var some = calls.filter(function (c) { return c.purpose === pair[1]; });
        box.appendChild(el('h4', t.id + ' 的' + pair[0] + '（' + some.length + '）'));
        var ul = el('ul'); some.forEach(function (c) { ul.appendChild(line(c)); });
        if (!some.length) ul.appendChild(el('li', pair[1] === 'review' ? '没有验收调用（免审，或尚未轮到）' : '尚未执行'));
        box.appendChild(ul);
      });
    }, function () { if (id === current) box.textContent = '无法连接本机服务。'; });
  }

  // ---- P2 manual append (§9): tasks the user adds to a plan that is already running
  var appendOpen = {}, appendText = {};
  function appendTemplate(d) {
    var slot = (d.roles.filter(function (r) { return r.role === 'Subagents'; })[0] || {}).slot_id || 'slot-1';
    return JSON.stringify([{ id: 'A01', title: '', brief: '', depends_on: [], slot_id: slot, requested_access: ['read_files'], verify: false,
                             acceptance_criteria: [''], deliverable: '' }], null, 1);
  }
  function renderAppend(d) {
    var box = $('d-append'), hold = d.dispatch_hold, adj = d.manual_draft && d.plan && d.plan.adjustment;
    var room = d.plan && d.plan.append;                    // absent on a server older than v6.3
    var may = !(room && !room.left) && !!d.coordination && d.plan_version > 0 && d.allowed_actions.indexOf('plan_preview') >= 0 && !d.coordination.open &&
      (d.status === 'running' || d.status === 'needs_attention');
    $('d-append-open').hidden = !may || !!hold || !!appendOpen[d.id];
    box.hidden = !(hold || adj || (may && appendOpen[d.id]));
    if (box.hidden) return;
    var area = $('d-append-json');
    if (area.dataset.id !== d.id) { area.value = appendText[d.id] || appendTemplate(d); area.dataset.id = d.id; }
    var ready = !hold || hold.ready || d.status === 'interrupted';
    $('d-append-note').textContent = adj ? '已生成计划版本 ' + d.plan.version + ' 的草稿：新增 ' + adj.added.join('、') + '。还需 ' + adj.calls_needed + ' 次调用' +
        (adj.shortfall ? '，当前上限差 ' + adj.shortfall + ' 次，请先增额再预览。' : '，当前上限够用。') :
      hold ? (d.status === 'interrupted' ? '委派已中断，追加请求仍保留。续跑后可以生成预览，也可以现在撤销。' :
              hold.ready ? '进行中的调用已结束。点「预览」生成草稿，或撤销追加。' : '已暂停派发新任务，等进行中的调用结束后再点「预览」。') :
      '填写要追加的任务，预览后再批准。';
    $('d-append-preview').textContent = adj ? '重新预览' : '预览';
    $('d-append-preview').disabled = !!hold && (!hold.ready || d.status === 'interrupted');
    $('d-append-approve').hidden = !adj; $('d-append-approve').disabled = !adj || !!adj.shortfall || !!adj.scarce_shortfall;
    $('d-append-withdraw').hidden = !(hold || adj);
    $('d-append-close').hidden = !!(hold || adj);
  }
  $('d-append-open').addEventListener('click', function () { appendOpen[current] = true; if (snap) renderAppend(snap); });
  $('d-append-close').addEventListener('click', function () { delete appendOpen[current]; if (snap) renderAppend(snap); });
  $('d-append-json').addEventListener('input', function () { appendText[current] = $('d-append-json').value; });
  $('d-append-preview').addEventListener('click', function () {
    var tasks, id = current;
    try { tasks = JSON.parse($('d-append-json').value); } catch (e) { $('d-error').textContent = '追加的任务不是合法的 JSON'; return; }
    if (!Array.isArray(tasks)) { $('d-error').textContent = '追加的任务须是一个 JSON 数组'; return; }
    if (!id || sending) return;
    $('d-error').textContent = ''; busy(true);
    send('/api/delegate/' + id + '/plan/preview', { expected_revision: snap.revision, source: 'manual', tasks: tasks }).then(function (res) {
      busy(false);
      if (id !== current) return;
      if (res.status === 200 || res.status === 202) { render(res.data); if (!stream) listen(id); } else refused(res);
    }, function () { busy(false); if (id === current) $('d-error').textContent = OFFLINE; });
  });
  $('d-append-approve').addEventListener('click', function () {
    var adj = snap.plan.adjustment;
    if (!confirm('批准后生成计划版本 ' + snap.plan.version + '，并立即派发。新增 ' + adj.calls_needed + ' 次调用。继续吗？')) return;
    delete appendOpen[current]; delete appendText[current];
    command('/approve', { expected_revision: snap.revision, plan_version: snap.plan.version, plan_digest: snap.plan.digest,
                          call_limit: snap.plan.limits.call_limit, scarce_limit: snap.plan.limits.scarce_limit });
  });
  $('d-append-withdraw').addEventListener('click', function () {
    if (!confirm('撤销这次追加，按原计划继续。确定吗？')) return;
    delete appendOpen[current];
    command('/reject', { expected_revision: snap.revision });
  });

  // What every command on the open delegation shares: one at a time, the answer is used only
  // if this delegation is still the page, and a refusal that means "it changed" refreshes it.
  function refused(res) {
    var e = res.data.error || {}, d = e.details || {};
    $('d-error').textContent = message(res) + (d.shortfall ? '（缺 ' + d.shortfall + ' 次）' : '');
    if (['REVISION_CONFLICT', 'PLAN_DIGEST_STALE', 'STATE_NOT_ALLOWED'].indexOf(e.code) >= 0) refresh();
    if (e.code === 'NOT_FOUND') gone();
  }
  function planAction(path, extra) {
    var box = $('d-plan'), id = current;
    if (!id || sending) return Promise.resolve(null);
    $('d-error').textContent = '';
    var body = Object.assign({ expected_revision: Number(box.dataset.revision) }, extra || {});
    busy(true);
    return send('/api/delegate/' + id + path, body).then(function (res) {
      busy(false);
      if (id !== current) return null;
      if (res.status !== 200) { refused(res); return null; }
      planDirty = false; render(res.data); if (!stream) listen(id); return res.data;
    }, function () { busy(false); if (id === current) $('d-error').textContent = OFFLINE; return null; });
  }

  // ---- team drawer (editable; saved teams apply to later delegations only)
  var teamCells = [], teamFocus = '', teamPending = false;
  function roleRow(r) {
    var role = r.data, row = el('div'); row.className = 'team-row' + (r.path === teamFocus ? ' on' : '');
    var who = el('div'); who.className = 'who'; who.appendChild(figure(r, 40));
    var names = el('span'); names.appendChild(el('b', r.name)); names.appendChild(el('small', r.duty + (r.path === 'Coordinator' && caps.phase === 'P1' ? ' · P1 不调用' : ''))); who.appendChild(names); row.appendChild(who);
    var add = function (node, label, cls) { node.setAttribute('aria-label', r.name + ' 的' + label); node.className = cls; row.appendChild(node); return node; };
    var tool = add(el('select'), '工具', 'tool');
    TOOLS.forEach(function (t) { var o = el('option', toolName(t)); o.value = t; tool.appendChild(o); });
    tool.value = role.tool;
    var model = add(el('select'), '模型', 'model');
    var fill = function () {
      model.textContent = '';
      modelOptions(role).forEach(function (m) { var o = el('option', m.label); o.value = m.id; model.appendChild(o); });
      var other = el('option', '自定义模型 ID…'); other.value = CUSTOM_MODEL; model.appendChild(other);
      model.value = role.model;
    };
    fill();
    var cost = add(el('select'), '档位', 'cost');
    [['standard', '标准'], ['scarce', '稀缺']].forEach(function (c) { var o = el('option', c[1]); o.value = c[0]; cost.appendChild(o); });
    cost.value = role.cost_class;
    var hint = el('p'); hint.className = 'error'; hint.hidden = true;
    // the server requires one class per tool and model, so follow the roles already using it
    var adoptClass = function () {
      var peer = teamCells.filter(function (c) { return c.role !== role && c.role.tool === role.tool && c.role.model === role.model; })[0];
      if (peer) role.cost_class = cost.value = peer.role.cost_class;
    };
    tool.addEventListener('change', function () {
      role.tool = tool.value; role.model = defaultModel(tool.value); role.effort = 'default'; fill(); adoptClass(); teamEdited();
    });
    model.addEventListener('change', function () {
      if (model.value !== CUSTOM_MODEL) { role.model = model.value; adoptClass(); teamEdited(); return; }
      model.value = role.model;   // the role keeps its model unless an id is confirmed
      ask({ title: '自定义 ' + toolName(role.tool) + ' 模型', body: '填写 ' + toolName(role.tool) + ' 接受的模型 ID。', go: '使用', model: '', label: '模型 ID' }, function (id) {
        var mine = customModels[role.tool] = customModels[role.tool] || [];
        if (mine.indexOf(id) < 0) mine.push(id);
        role.model = id; teamCells.forEach(function (c) { c.fill(); }); adoptClass(); teamEdited(); model.focus();
      });
    });
    cost.addEventListener('change', function () {
      teamCells.forEach(function (c) {
        if (c.role.tool === role.tool && c.role.model === role.model) { c.role.cost_class = cost.value; c.cost.value = cost.value; }
      });
      teamEdited();
    });
    if (r.slot) {
      var tag = add(el('input'), '职责标签', 'tag'); tag.type = 'text'; tag.value = role.tag || ''; tag.placeholder = '职责标签，例如：接口梳理';
      tag.addEventListener('input', function () { role.tag = tag.value; teamEdited(); });
      var rm = el('button', '移除'); rm.type = 'button'; rm.className = 'rm'; rm.setAttribute('aria-label', '移除 ' + r.name);
      rm.disabled = team.Subagents.length < 2;
      rm.addEventListener('click', function () { team.Subagents.splice(team.Subagents.indexOf(role), 1); teamFocus = ''; renderTeam(); teamEdited(); $('team-add').focus(); });
      row.appendChild(rm);
    }
    row.appendChild(hint);
    teamCells.push({ role: role, cost: cost, hint: hint, fill: fill });
    return row;
  }
  // One role's choices: the tool default, the models the server lists for the tool, then any
  // other id this team already uses. The role's own model is always among them.
  var CUSTOM_MODEL = '__custom';
  var DEFAULT_LABELS = { claude: '默认（账号默认模型）', codex: '默认（推荐模型）', antigravity: '默认（自动选择）' };
  function modelOptions(role) {
    var tool = role.tool, out = [], seen = {}, gemini = tool === 'antigravity' && geminiOnly();
    var push = function (id, label) { if (id && !seen[id]) { seen[id] = true; out.push({ id: id, label: id === 'default' ? DEFAULT_LABELS[tool] || '默认' : label || id }); } };
    var offer = function (id, label) { if (!gemini || id.indexOf('gemini-') === 0) push(id, label); };
    offer('default');
    (catalog[tool] || []).forEach(function (m) { offer(m.id, m.label); });
    rolesOf(team).forEach(function (r) { if (r.data.tool === tool) offer(r.data.model); });
    (customModels[tool] || []).forEach(function (id) { offer(id); });
    push(role.model);
    return out;
  }
  function defaultModel(tool) { var p = presets['all_' + tool]; return p ? p.Subagents[0].model : 'default'; }
  function geminiOnly() { return !!(team.tool_options && team.tool_options.antigravity && team.tool_options.antigravity.gemini_only); }
  function teamEdited() { $('team-preset').value = ''; $('team-error').textContent = ''; checkTeam(); }
  function checkTeam() {
    var bad = false;
    teamCells.forEach(function (c) {
      var text = !c.role.model ? '请填写模型' : geminiOnly() && c.role.tool === 'antigravity' && c.role.model.indexOf('gemini-') !== 0 ?
        '已限定 Gemini 系列，请改用 gemini- 开头的模型' : '';
      c.hint.textContent = text; c.hint.hidden = !text; bad = bad || !!text;
    });
    $('team-save').disabled = bad || teamPending;
  }
  function renderTeam() {
    var rows = $('team-rows'), addButton = $('team-add'); rows.textContent = ''; teamCells = [];
    rolesOf(team).forEach(function (r) {
      if (r.path === 'Coordinator') rows.appendChild(addButton);
      rows.appendChild(roleRow(r));
    });
    $('team-add').disabled = team.Subagents.length >= 8;
    $('team-add').textContent = '＋ 添加 Subagent（' + team.Subagents.length + ' / 8）';
    $('team-gemini').setAttribute('aria-checked', String(geminiOnly()));
    checkTeam();
  }
  function nextSlot() {
    var used = team.Subagents.map(function (s) { return Number(s.slot_id.replace('slot-', '')) || 0; });
    var n = Math.max.apply(null, used.concat([Number(sessionSlotHigh) || 0])) + 1; sessionSlotHigh = n;
    var free = 1; while (team.Subagents.some(function (s) { return s.label === 'Subagent 0' + free; })) free++;
    var cls = teamCells.filter(function (c) { return c.role.tool === 'claude' && c.role.model === 'opus'; })[0];
    return { slot_id: 'slot-' + n, label: 'Subagent 0' + free, tool: 'claude', model: 'opus', effort: 'default', cost_class: cls ? cls.role.cost_class : 'standard', tag: '' };
  }
  var sessionSlotHigh = 0, presets = {}, catalog = {}, customModels = {};
  function openTeam(path) {
    teamFocus = typeof path === 'string' ? path : '';
    $('team-error').textContent = '';
    api('GET', '/api/delegate/config').then(function (res) {
      if (codeOf(res) === 'CONFIG_CORRUPT') { askedReset = false; return offerReset(); }
      if (res.status !== 200) { conn('团队配置读取失败：' + message(res)); return; }
      var config = res.data; team = config.roles; teamVersion = config.version; presets = config.presets; catalog = config.models || {};
      team.Subagents.forEach(function (s) { sessionSlotHigh = Math.max(sessionSlotHigh, Number(s.slot_id.replace('slot-', '')) || 0); });
      fillPresets('');
      renderTeam();
      if (!$('team').open) $('team').showModal();
      var row = $('team-rows').querySelector('.team-row.on');
      if (row) { row.scrollIntoView({ block: 'nearest' }); row.querySelector('select').focus(); } else $('team-close').focus();
    });
  }
  function presetName(k) { return PRESETS[k] || (k.indexOf('custom:') === 0 ? k.slice(7) + '（自己保存的）' : k); }
  function fillPresets(chosen) {
    var sel = $('team-preset'); sel.textContent = '';
    var none = el('option', '不套用'); none.value = ''; sel.appendChild(none);
    Object.keys(presets).forEach(function (k) { var o = el('option', presetName(k)); o.value = k; sel.appendChild(o); });
    sel.value = presets[chosen] ? chosen : '';
    $('team-preset-delete').hidden = sel.value.indexOf('custom:') !== 0;
  }
  function presetCall(preset, chosen) {
    $('team-error').textContent = '';
    api('POST', '/api/delegate/config', { version: teamVersion, preset: preset }).then(function (res) {
      if (res.status !== 200) {
        var e = res.data.error || {};
        $('team-error').textContent = e.code === 'PRESET_LIMIT' ? '最多保存 12 个预设，请先删除一个。' :
          e.code === 'REVISION_CONFLICT' ? '团队配置已在别处修改，预设没有保存。请关闭后重新打开。' : message(res);
        return;
      }
      teamVersion = res.data.version; presets = res.data.presets; fillPresets(chosen);
    }, function () { $('team-error').textContent = '无法连接本机服务，预设没有保存。'; });
  }
  $('team-preset-save').addEventListener('click', function () {
    var name = prompt('预设的名称（最多 40 字）。只保存各角色的工具、模型等取值，不保存当前团队本身。同名的预设会被替换。');
    if (name === null) return;
    name = name.replace(/\s+/g, ' ').trim();
    if (!name || name.length > 40) { $('team-error').textContent = '预设名称须为 1 到 40 个字。'; return; }
    presetCall({ action: 'save', name: name, roles: team }, 'custom:' + name);
  });
  $('team-preset-delete').addEventListener('click', function () {
    var key = $('team-preset').value;
    if (key.indexOf('custom:') !== 0 || !confirm('删除预设「' + key.slice(7) + '」？当前团队不受影响。')) return;
    presetCall({ action: 'delete', name: key.slice(7) }, '');
  });
  $('team-preset').addEventListener('change', function () {
    $('team-preset-delete').hidden = $('team-preset').value.indexOf('custom:') !== 0;
    var p = presets[$('team-preset').value]; if (!p) return;
    var copy = JSON.parse(JSON.stringify(p));
    // presets carry values only: slots get fresh ids, removed ids are never reused
    copy.Subagents = copy.Subagents.map(function (s, i) { sessionSlotHigh += 1; return Object.assign({ slot_id: 'slot-' + sessionSlotHigh, label: 'Subagent 0' + (i + 1) }, s); });
    if (team.Subagents.length === copy.Subagents.length) copy.Subagents.forEach(function (s, i) { s.slot_id = team.Subagents[i].slot_id; });
    team = copy; teamFocus = ''; $('team-error').textContent = ''; renderTeam();
  });
  $('team-gemini').addEventListener('click', function () {
    if (geminiOnly()) delete team.tool_options; else team.tool_options = { antigravity: { gemini_only: true } };
    $('team-gemini').setAttribute('aria-checked', String(geminiOnly())); teamCells.forEach(function (c) { c.fill(); }); teamEdited();
  });
  $('team-add').addEventListener('click', function () {
    team.Subagents.push(nextSlot()); teamFocus = 'Subagents[' + (team.Subagents.length - 1) + ']'; renderTeam(); teamEdited();
    $('team-rows').querySelector('.team-row.on select').focus();
  });
  $('team-save').addEventListener('click', function () {
    $('team-error').textContent = ''; teamPending = true; checkTeam();
    api('POST', '/api/delegate/config', { version: teamVersion, roles: team }).then(function (res) {
      teamPending = false; checkTeam();
      if (res.status !== 200) {
        var e = res.data.error || {}, d = e.details || {};
        $('team-error').textContent = e.code === 'REVISION_CONFLICT' ? '团队配置已在别处修改，本次未保存。请关闭后重新打开，再改一次。' : message(res) + (d.field ? '（' + d.field + '）' : '');
        return;
      }
      $('team').close(); start();
    }, function () { teamPending = false; checkTeam(); $('team-error').textContent = '无法连接本机服务，尚未确认保存。'; });
  });

  $('login-retry').addEventListener('click', login);
  $('btn-team').addEventListener('click', openTeam);
  $('s-team').addEventListener('click', openTeam);
  ['team-close', 'team-cancel'].forEach(function (id) { $(id).addEventListener('click', function () { $('team').close(); }); });
  $('btn-new').addEventListener('click', function () { $('new-error').textContent = ''; invalidatePre(); show('new'); renderDraftMap(); $('f-goal').focus({preventScroll:true}); });
  $('new-close').addEventListener('click', listView);
  ['f-goal', 'f-criteria', 'f-cwd', 'f-pattern', 'f-read-mode', 'f-limit', 'f-scarce', 'f-participants', 'f-rounds', 'f-repair', 'f-questions'].forEach(function (id) { $(id).addEventListener('input', invalidatePre); });
  ['f-participants', 'f-rounds'].forEach(function (id) { $(id).addEventListener('input', syncGroupChatFields); });
  $('f-read-mode').addEventListener('change', renderReadModeHint);
  $('f-review').addEventListener('change', renderReviewNote);
  // Info icons: hover or keyboard focus shows the bubble, a click pins it. The hint elements stay
  // hidden; the bubble shows a copy of their content.
  document.addEventListener('mouseover', function (e) {
    var b = e.target.closest('button.info');
    if (b) { if (b !== tipFor) showTip(b, false); else clearTimeout(tipTimer); }
    else if (tip && tip.contains(e.target)) clearTimeout(tipTimer);
    else if (tipFor && !tipPinned) { clearTimeout(tipTimer); tipTimer = setTimeout(hideTip, 150); }
  });
  document.addEventListener('focusin', function (e) {
    var b = e.target.closest('button.info');
    if (b && b !== tipFor && b.matches(':focus-visible')) showTip(b, false);
  });
  document.addEventListener('focusout', function (e) { if (e.target === tipFor) hideTip(); });
  document.addEventListener('click', function (e) {
    var b = e.target.closest('button.info');
    if (!b) { if (tipFor && !tip.contains(e.target)) hideTip(); return; }
    e.preventDefault();
    if (b === tipFor && tipPinned) hideTip(); else showTip(b, true);
  });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && tipFor) { e.stopImmediatePropagation(); e.preventDefault(); hideTip(); }
  }, true);
  window.addEventListener('scroll', placeTip, true);
  window.addEventListener('resize', placeTip);
  $('btn-preflight').addEventListener('click', preflight);
  $('btn-create').addEventListener('click', create);
  $('d-back').addEventListener('click', listView);
  $('d-plan-json').addEventListener('input', function () { planDirty = true; drawPlan([]); $('d-approve').disabled = true; approveWhy(); });
  $('d-preview').addEventListener('click', function () {
    var plan;
    try { plan = JSON.parse($('d-plan-json').value); } catch (e) { $('d-error').textContent = '计划不是合法的 JSON'; return; }
    if (caps && caps.coordination && plan && typeof plan === 'object') plan.coordination = readCoordSettings();
    planAction('/plan/preview', { plan: plan });
  });
  $('d-approve').addEventListener('click', function () {
    var box = $('d-plan');
    planAction('/approve', { plan_version: Number(box.dataset.version), plan_digest: box.dataset.digest,
                             call_limit: Number(box.dataset.limit), scarce_limit: Number(box.dataset.scarce),
                             quota_view: planQuota.key === current + ':' + box.dataset.version ? planQuota.credentials : [] });
  });
  $('d-reject').addEventListener('click', function () {
    if (confirm('拒绝初始计划会永久取消本次委派，已用的调用不会退回。确定吗？')) planAction('/reject');
  });
  // ---- display title and service restart
  $('d-rename').addEventListener('click', function () {
    ask({ title: '修改委派标题', body: '只改列表和详情里显示的名称，委派目标原文不变。留空则恢复为从目标自动提取的标题。', go: '保存',
          model: snap.title_custom ? snap.title : '', label: '标题（最多 80 字）', optional: true },
      function (text) { command('/title', { title: text }); });
  });
  $('s-restart').addEventListener('click', function () {
    if (!confirm('重启服务会重新加载程序，页面需要重新确认登录。有调用进行中时不会重启。继续吗？')) return;
    $('s-error').textContent = '';
    api('POST', '/api/service/restart', {}).then(function (res) {
      if (res.status !== 202) {
        $('s-error').textContent = res.data.error && res.data.error.code === 'STATE_NOT_ALLOWED' ?
          '有 ' + ((res.data.error.details || {}).active || '') + ' 个调用或探测正在进行，未重启。请等它们结束，或先中止委派。' : message(res);
        return;
      }
      var old = res.data.boot, deadline = Date.now() + 60000;
      clearTimeout(settingsTimer); stopPolling(); conn('正在重启'); $('s-restart').disabled = true;
      (function wait() {
        fetch('/api/status', { credentials: 'omit' }).then(function (r) { return r.json(); }).then(function (s) {
          if (s.ready && s.boot !== old) { $('s-restart').disabled = false; session = null; login(); }
          else again();
        }, again);
        function again() {
          if (Date.now() > deadline) { $('s-restart').disabled = false; conn('断开'); $('s-error').textContent = '服务在 60 秒内没有恢复，请重新打开 Delegate。'; }
          else setTimeout(wait, 500);
        }
      })();
    }, function () { $('s-error').textContent = '无法连接本机服务，请求未确认送达。'; });
  });

  // ---- change one role's tool and model on an approved delegation
  var rebindFor = null;
  function bindingText(r) { return toolName(r.tool) + ' · ' + (r.model === 'default' ? '默认模型' : r.model) + (r.cost_class === 'scarce' ? ' · 稀缺' : ''); }
  function rebindModels(tool, keep) {
    var select = $('rebind-model'), seen = {}; select.textContent = '';
    var push = function (id, label) {
      if (!id || seen[id]) return;
      seen[id] = true; var o = el('option', id === 'default' ? DEFAULT_LABELS[tool] || '默认' : label || id); o.value = id; select.appendChild(o);
    };
    (catalog[tool] || []).forEach(function (m) { push(m.id, m.label); });
    if (team) rolesOf(team).forEach(function (r) { if (r.data.tool === tool) push(r.data.model); });
    (snap.roles || []).forEach(function (r) { if (r.tool === tool) push(r.model); });
    (customModels[tool] || []).forEach(function (id) { push(id); });
    push(keep); push('default');
    var other = el('option', '自定义模型 ID…'); other.value = CUSTOM_MODEL; select.appendChild(other);
    select.value = keep && seen[keep] ? keep : select.options[0].value;
    $('rebind-custom-box').hidden = select.value !== CUSTOM_MODEL;
  }
  function openRebind(r, t) {
    rebindFor = { role: r, task: t };
    $('rebind-error').textContent = '';
    $('rebind-title').textContent = t ? '换模型重试 ' + t.id : '更换 ' + r.label + ' 的模型';
    $('rebind-body').textContent = r.label + ' 当前使用 ' + bindingText(r) + '。更换只对本次委派生效，' +
      (r.role === 'Subagents' ? '之后分给它的任务都会用新模型，' : '') + '已完成的调用不变。';
    $('rebind-go').textContent = t ? '更换并重试' : '更换';
    var id = current;
    api('GET', '/api/delegate/config').catch(function () { return { status: 0, data: {} }; }).then(function (res) {
      if (id !== current) return;
      if (res.status === 200) { team = res.data.roles; teamVersion = res.data.version; presets = res.data.presets; catalog = res.data.models || {}; }
      else if (!team) { $('d-error').textContent = res.status ? '团队配置读取失败：' + message(res) : '无法连接本机服务，暂时不能更换模型。'; return; }
      // start from what the saved team now says for this role, when it differs
      var mine = team && (r.role === 'Subagents' ? team.Subagents.filter(function (s) { return s.slot_id === r.slot_id; })[0] : team[r.role]);
      var start = mine && (mine.tool !== r.tool || mine.model !== r.model) ? mine : r;
      var tool = $('rebind-tool'); tool.textContent = '';
      TOOLS.forEach(function (x) { var o = el('option', toolName(x)); o.value = x; tool.appendChild(o); });
      tool.value = start.tool; rebindModels(start.tool, start.model);
      rebindNote();
      $('rebind').showModal(); tool.focus();
    });
  }
  function rebindChoice() {
    var model = $('rebind-model').value === CUSTOM_MODEL ? $('rebind-custom').value.trim() : $('rebind-model').value;
    return { tool: $('rebind-tool').value, model: model };
  }
  function rebindNote() {
    var c = rebindChoice(), r = rebindFor.role, same = c.tool === r.tool && c.model === r.model;
    $('rebind-note').textContent = same ? '与当前相同，请选择另一个工具或模型。' :
      (c.tool !== r.tool ? '本次委派的材料会发送给 ' + toolName(c.tool) + ' 对应的供应商。' : '') +
      (rebindFor.task ? '重试会新增一次调用，并恢复整单调度。' : '');
    $('rebind-go').disabled = same || !c.model;
  }
  $('rebind-tool').addEventListener('change', function () {
    var tool = $('rebind-tool').value, using = (snap.roles || []).filter(function (r) { return r.tool === tool; });
    var peer = using.filter(function (r) { return r.role === rebindFor.role.role; })[0] || using[0];   // prefer what its own kind runs
    rebindModels(tool, peer ? peer.model : defaultModel(tool)); rebindNote();
  });
  $('rebind-model').addEventListener('change', function () {
    $('rebind-custom-box').hidden = $('rebind-model').value !== CUSTOM_MODEL;
    if (!$('rebind-custom-box').hidden) $('rebind-custom').focus();
    rebindNote();
  });
  $('rebind-custom').addEventListener('input', rebindNote);
  $('rebind-no').addEventListener('click', function () { $('rebind').close(); });
  $('rebind-form').addEventListener('submit', function (e) {
    e.preventDefault();
    var c = rebindChoice(), r = rebindFor.role, t = rebindFor.task;
    if (!c.model) return;
    // one class per tool and model: follow the saved team when it already marks this pair
    var known = team ? rolesOf(team).filter(function (x) { return x.data.tool === c.tool && x.data.model === c.model; })[0] : null;
    var binding = { tool: c.tool, model: c.model };
    if (known) binding.cost_class = known.data.cost_class;
    var body = t ? { expected_revision: snap.revision, attempt: t.attempt, binding: binding } :
      { expected_revision: snap.revision, role: r.role, binding: binding };
    if (!t && r.slot_id) body.slot_id = r.slot_id;
    var id = current;
    $('rebind-go').disabled = true; $('rebind-error').textContent = '';
    send('/api/delegate/' + id + (t ? '/task/' + t.id + '/retry' : '/rebind'), body).then(function (res) {
      $('rebind-go').disabled = false;
      if (id !== current) return;                                   // the page moved on while this was out
      if (res.status === 200) { $('rebind').close(); $('d-error').textContent = ''; render(res.data); if (!stream) listen(id); return; }
      var err = res.data.error || {};
      $('rebind-error').textContent = err.code === 'CAPABILITY_UNVERIFIED' ?
        toolName(c.tool) + ' · ' + c.model + ' 尚未通过「' + accessName((err.details || {}).access || 'read_files') + '」能力验证，未作更换。请先到编排设置验证，或换一个已验证的模型。' :
        err.code === 'REVISION_CONFLICT' ? '委派状态已变化，未作更换。请关闭后重试。' : message(res);
      if (err.code === 'REVISION_CONFLICT') refresh();
    }, function () { $('rebind-go').disabled = false; $('rebind-error').textContent = OFFLINE; });
  });

  function command(path, body) {
    var id = current;
    if (!id || sending) return Promise.resolve();
    $('d-error').textContent = '';
    busy(true);
    return send('/api/delegate/' + id + path, body || {}).then(function (res) {
      busy(false);
      if (id !== current) return;           // answered after the user left: it belongs to another page
      if (res.status === 200) { render(res.data); if (!stream) listen(id); }
      else refused(res);
    }, function () {
      busy(false);
      if (id === current) $('d-error').textContent = OFFLINE;
    });
  }
  var ASK = {
    cancel: '永久取消后不可续跑，已用的调用不会退回。确定吗？',
    interrupt: '中止会终止进行中的调用，它们已计入已用次数。之后可以续跑或永久取消。确定吗？',
    synthesize: '提前汇总会终止并跳过未完成的任务，只用已放行的结果生成部分报告。确定吗？',
    finish_failed: '没有可用结果。标记失败后本次委派结束，不可续跑。确定吗？',
    resume: '续跑会为未完成的任务新建调用。确定吗？', retry_synthesis: '重试汇总会新增一次调用。确定吗？'
  };
  var PATHS = { cancel: '/cancel', interrupt: '/interrupt', synthesize: '/synthesize', finish_failed: '/finish-failed',
                resume: '/resume', retry_synthesis: '/retry-synthesis' };
  Object.keys(PATHS).forEach(function (a) {
    document.querySelector('#detail [data-action="' + a + '"]').addEventListener('click', function () {
      if (!confirm(ASK[a])) return;
      var body = {};
      if (['resume', 'synthesize', 'finish_failed', 'retry_synthesis'].indexOf(a) >= 0 && snap) {
        body.expected_revision = snap.revision;
      }
      if (a === 'retry_synthesis' && snap && snap.frozen_inputs_digest) {
        body.frozen_inputs_digest = snap.frozen_inputs_digest;
      }
      if (a === 'synthesize' && snap && snap.coordination && snap.coordination.open) Object.assign(body, roundName(snap));
      command(PATHS[a], body);
    });
  });
  $('d-budget').addEventListener('click', function () {
    var value = prompt('新的调用硬上限（只能调高，当前 ' + snap.budget.call_limit + '）', String(snap.budget.call_limit + 1));
    if (value === null) return;
    var whole = function (text, least) { var n = Number(text); return text.trim() !== '' && Number.isInteger(n) && n >= least; };
    if (!whole(value, snap.budget.call_limit)) { $('d-error').textContent = '调用硬上限须为不小于当前值（' + snap.budget.call_limit + '）的整数，未作修改。'; return; }
    var body = { expected_revision: snap.revision, call_limit: Number(value) };
    if (snap.budget.scarce_limit > 0 || snap.budget.scarce_used > 0) {
      var sVal = prompt('新的稀缺调用上限（只能调高，当前 ' + snap.budget.scarce_limit + '，留空保持不变）', String(snap.budget.scarce_limit));
      if (sVal === null) return;
      if (sVal.trim() !== '' && !whole(sVal, snap.budget.scarce_limit)) { $('d-error').textContent = '稀缺调用上限须为不小于当前值（' + snap.budget.scarce_limit + '）的整数，未作修改。'; return; }
      if (sVal.trim() !== '') body.scarce_limit = Number(sVal);
    }
    command('/budget', body);
  });
  $('d-clone').addEventListener('click', function () {
    var id = current;
    api('POST', '/api/delegate/' + id + '/clone', {}).then(function (res) {
      if (id !== current) return;
      if (res.status !== 200) { $('d-error').textContent = message(res); return; }
      DelegateComposer.beforeClone();
      stopPolling(); clearDetail(); current = null; invalidatePre(); show('new');
      $('f-goal').value = res.data.goal; $('f-criteria').value = res.data.success_criteria || '';
      $('f-cwd').value = res.data.cwd;
      var notes = [];
      var pOpt = Array.from($('f-pattern').options).find(function (o) { return o.value === res.data.pattern && !o.disabled; });
      if (pOpt) {
        $('f-pattern').value = res.data.pattern;
      } else {
        $('f-pattern').value = 'auto';
        notes.push('原编排模式在当前团队配置下不可用，已回退为「自动」');
      }
      $('map-pattern').value = $('f-pattern').value;
      if (res.data.pattern_params) {
        if (res.data.pattern_params.participants) $('f-participants').value = String(res.data.pattern_params.participants);
        if (res.data.pattern_params.rounds) $('f-rounds').value = String(res.data.pattern_params.rounds);
      }
      if (res.data.read_mode) {
        var rOpt = Array.from($('f-read-mode').options).find(function (o) { return o.value === res.data.read_mode && !o.disabled; });
        if (rOpt) $('f-read-mode').value = res.data.read_mode;
        else notes.push('原读取方式当前未通过验证，已改选当前可用方式');
        renderReadModeHint();
      }
      $('f-repair').checked = Boolean(res.data.allow_repair);
      $('f-questions').checked = res.data.allow_questions !== false;
      renderDraftMap();
      $('new-error').textContent = (notes.length ? notes.join('；') + '。' : '') + '已预填原委派的目标、目录、编排模式与参数、读取方式和提问开关。原授权与预算不继承，须重新预检。';
    }, function () { if (id === current) $('d-error').textContent = '无法连接本机服务，未能复制。'; });
  });
  function remove(mode, ask) {
    var id = current, offline = function () { if (id === current) $('d-error').textContent = '无法连接本机服务，删除请求未确认送达。'; };
    api('GET', '/api/delegate/' + id + '/delete-preview?mode=' + mode).then(function (pre) {
      if (id !== current) return;
      if (pre.status !== 200) { $('d-error').textContent = message(pre); return; }
      if (!confirm(ask + '\n将删除 ' + pre.data.paths.length + ' 项，约 ' + pre.data.bytes + ' 字节。')) return;
      send('/api/delegate/' + id + '/delete', { mode: mode, delete_digest: pre.data.delete_digest }).then(function (res) {
        if (id !== current) return;
        if (res.status >= 400) { $('d-error').textContent = message(res); return; }
        if (mode === 'delete_all') { setView('history'); listView(); } else { clearDetail(); shown = ''; refresh(); }
      }, offline);
    }, offline);
  }
  $('d-purge').addEventListener('click', function () { remove('purge_files', '清理只读副本、调用目录和中间产物，保留最终报告。清理后中间产物不可再读取。'); });
  $('d-delete').addEventListener('click', function () { remove('delete_all', '删除本次委派的全部记录和文件，不可恢复。'); });
  document.querySelectorAll('nav .nav').forEach(function (b) {
    b.addEventListener('click', function () {
      if (!session) return;
      setView(b.dataset.view); listView();
    });
  });
  $('filter').addEventListener('change', listView);
  $('d-export').addEventListener('click', function () {
    var a = document.createElement('a');
    a.href = URL.createObjectURL(new Blob([reportText], { type: 'text/markdown' }));
    a.download = 'delegate-report-' + current + '.md'; a.click();
    setTimeout(function () { URL.revokeObjectURL(a.href); }, 1000);  // after the download has taken it
  });
  loadDocs();
  login();
})();
