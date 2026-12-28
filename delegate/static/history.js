'use strict';
// Historical data belongs to a delegation, never to the currently configured team.
function createDelegateHistory({api, el, figure, toolName, chip, STATUS, TASK, SLOT_LOOK}) {
  const $ = id => document.getElementById(id);
  const root = $('history-trace'), split = root.querySelector('.trace-split');
  const list = $('trace-calls'), pane = $('trace-content'), agent = $('trace-agent');
  const events = $('trace-events'), message = $('trace-message');
  const tabs = Array.from(root.querySelectorAll('[data-part]'));
  const copy = $('trace-copy'), format = $('trace-format');
  const purposes = {plan:'规划任务', repair:'修复计划', execute:'执行任务', synthesize:'最终汇总', review:'任务验收', coordinate:'协调调度'};
  const states = {reserved:'已预留', starting:'启动中', running:'执行中', collecting:'收尾中', succeeded:'已完成',
    failed:'失败', canceled:'已取消', interrupted:'已中断', unknown:'退出未确认', ended:'已结束'};
  const looks = {Orchestrator:['crown',255], Coordinator:['review',322], Synthesizer:['wings',182]};
  const errors = {TRACE_PURGED:'中间文件已清理，无法查看此内容。', TRACE_TOO_LARGE:'此记录超过 16 MiB 显示上限。',
    TRACE_NOT_STARTED:'没有已确认的启动记录。', TRACE_UNAVAILABLE:'原始记录缺失或无法安全读取。', TRACE_NO_OUTPUT:'没有可用的成功回复。'};
  let delegation, trace, selected, part, cursor, raw, generation = 0, request = 0, timer;
  const txt = v => typeof v === 'string' ? v : JSON.stringify(v,null,2);
  const clock = n => n == null ? '—' : new Date(n*1000).toLocaleTimeString('zh-CN',{hour12:false});
  const date = n => new Date(n*1000).toLocaleDateString('zh-CN',{year:'numeric',month:'2-digit',day:'2-digit'});
  function duration(seconds) {
    if (seconds == null || seconds < 0) return '—';
    const s = Math.round(seconds * 100) / 100;
    return s < 60 ? s.toFixed(2)+' 秒' : Math.floor(s/60)+' 分 '+(s%60).toFixed(1)+' 秒';
  }
  function elapsed(c) {
    if (c.started_at == null) return c.launch_state === 'not_started' ? '未启动' : '—';
    const end = c.ended_at ?? (['running','collecting'].includes(c.state) ? Date.now()/1000 : null);
    return end == null ? '—' : duration(end-c.started_at);
  }
  function status(c) {
    const state = c.attempt_state === 'failed' ? 'failed' : c.state;
    if (c.state==='succeeded' && (c.purpose==='plan' || c.purpose==='repair')) {
      const planning = trace.calls.filter(x=>x.purpose==='plan' || x.purpose==='repair');
      if (planning[planning.length-1].id===c.id && delegation.error?.code==='PLAN_INVALID')
        return chip('计划无效','bad');
      if (planning[planning.indexOf(c)+1]?.purpose==='repair') return chip('需修复','warn');
    }
    const style = {succeeded:'ok',failed:'bad',unknown:'warn',canceled:'plain',interrupted:'warn'};
    if (state === 'failed' && retried(c)) return chip('失败 · 已重试', 'warn');
    return chip(states[state] || state, style[state] || 'run');
  }
  const reasons = {result_invalid:'结果无效', launch_failed:'启动失败', prepare_failed:'准备失败', view_changed:'工作区已变化',
    quota_exhausted:'额度已用完', rate_limited:'被限流', connection_lost:'连接中断', overloaded:'服务过载', auth_failed:'登录或网络问题', cli_option_rejected:'工具拒绝了命令行参数', error:'执行出错'};
  // A task may own several calls; each card is one attempt, never the task's current status.
  const siblings = c => c.task_id ? trace.calls.filter(x => x.task_id === c.task_id) : [c];
  const retried = c => siblings(c).some(x => x.attempt > c.attempt);
  const attemptTag = c => c.attempt && siblings(c).length > 1 ? ' · 第 '+c.attempt+' 次' : '';
  function failReason(c) {
    const e = trace.events.filter(e => e.kind === 'task_status' && e.data.task_id === c.task_id
      && e.data.attempt === c.attempt && e.data.status === 'failed').pop();
    return e?.data.reason ? reasons[e.data.reason] || e.data.reason : '';
  }
  const taskFor = c => delegation.plan?.body.tasks.find(t => t.id === c.task_id);
  const title = c => c.task_id ? c.task_id+' · '+(taskFor(c)?.title || purposes[c.purpose]) : purposes[c.purpose];
  const model = c => (c.requested_model || '未记录') + (c.effort && c.effort !== 'default' ? ' · '+c.effort : '');
  function clear() {
    generation++; request++; clearInterval(timer);
    delegation = trace = selected = cursor = null;
    raw = ''; part = 'output';
    root.hidden = split.hidden = message.hidden = $('trace-final').hidden = true;
    events.open = $('d-original').open = false;
    $('d-original').hidden = true;
    $('d-original').querySelector('p').textContent = '';
    format.onclick = null;
    $('d-source').onclick = null;
    for (const node of [list,agent,pane,events.querySelector('ol'),$('trace-total')]) node.replaceChildren();
  }
  function field(parent, label, value) {
    if (value == null || value === '') return;
    const block = el('div');
    block.className = 'trace-field';
    block.append(el('h4',label));
    if (Array.isArray(value)) {
      const ul = el('ul');
      for (const v of value) ul.append(el('li',txt(v)));
      block.append(ul);
    } else block.append(el('p',txt(value)));
    parent.append(block);
  }
  // A small, text-only report renderer. Never insert model HTML, URLs, scripts or images.
  function inline(node, line) {
    line.split(/(\*\*[^*]+\*\*|\x60[^\x60]+\x60)/g).forEach((piece,i) => {
      if (!(i%2)) node.append(piece);
      else if (piece.startsWith('**')) node.append(el('strong',piece.slice(2,-2)));
      else node.append(el('code',piece.slice(1,-1)));
    });
    return node;
  }
  function markdown(node, text) {
    const lines = text.split(/\r?\n/), cells = line => line.trim().replace(/^\||\|$/g,'').split('|').map(s=>s.trim());
    for (let i=0; i<lines.length; i++) {
      const line = lines[i].trim();
      if (!line) continue;
      if (line.startsWith('|') && lines[i+1]?.includes('|') && cells(lines[i+1]).every(x=>/^:?-+:?$/.test(x))) {
        const wrap = el('div'), table = el('table');
        wrap.className = 'scroll';
        const head = table.createTHead().insertRow();
        cells(line).forEach(x=>head.append(inline(el('th'),x)));
        const body = table.createTBody();
        i++;
        while (lines[i+1]?.trim().startsWith('|')) {
          const tr = body.insertRow();
          cells(lines[++i]).forEach(x=>tr.append(inline(el('td'),x)));
        }
        wrap.append(table); node.append(wrap);
      } else if (/^#{1,6} /.test(line)) node.append(inline(el('h4'),line.replace(/^#+ /,'')));
      else if (line === '---') node.append(el('hr'));
      else node.append(inline(el('p'),line.replace(/^- /,'• ')));
    }
  }
  function renderReply(c, text) {
    if (c.purpose === 'synthesize') { markdown(pane,text); return; }
    let obj;
    try { obj = JSON.parse(text.replace(/^\x60{3}(?:json)?\s*|\s*\x60{3}$/gi,'')); }
    catch { pane.append(el('pre',text)); return; }
    if (Array.isArray(obj?.tasks) && obj.tasks.every(t => t && typeof t === 'object')) {
      for (const t of obj.tasks) {
        const card = el('div');
        card.className = 'trace-plan';
        const h = el('h4');
        h.append(el('code',String(t.id)),el('span',String(t.title)),el('small',String(t.slot_id)));
        card.append(h,el('p',txt(t.brief)));
        if (t.depends_on?.length) card.append(el('small','依赖 '+txt(t.depends_on)));
        pane.append(card);
      }
    } else if (obj?.summary) {
      field(pane,'执行摘要',obj.summary);
      for (const [k,label] of [['evidence','逐项依据'],['checks','智能体自检'],['unresolved','待解决问题']])
        if (obj[k]?.length) field(pane,label,obj[k]);
    } else pane.append(el('pre',text));
  }
  function assignment(c) {
    const t = taskFor(c);
    if (t) {
      field(pane,'任务说明',t.brief);
      field(pane,'交付内容',t.deliverable);
      field(pane,'验收标准',t.acceptance_criteria);
      field(pane,'前置任务',t.depends_on.join('、') || '无');
      field(pane,'申请权限',t.requested_access.join('、'));
    } else {
      field(pane,'委派目标',delegation.goal);
      if (c.purpose === 'synthesize') {
        field(pane,'纳入汇总的任务',delegation.tasks.filter(t=>t.status==='done').map(t=>t.id+' · '+t.title));
        if (delegation.gaps.length) field(pane,'缺口',delegation.gaps);
      } else if (delegation.plan) {
        field(pane,'计划 v'+delegation.plan.version+' · '+(delegation.plan.state==='approved'?'已批准':'草案'),
          delegation.plan.body.tasks.map(t=>t.id+' · '+t.title+' → '+t.slot_id));
      }
    }
    field(pane,'调用编号',c.id);
  }
  function note(text) {
    const p = el('p',text); p.className = 'hint'; pane.replaceChildren(p);
  }
  function showContent() {
    const c = selected, seq = ++request, which = part;
    tabs.forEach(b=>b.setAttribute('aria-pressed',String(which===b.dataset.part)));
    format.onclick = null;
    format.hidden = copy.hidden = true; raw = ''; copy.textContent = '复制';
    pane.replaceChildren(); pane.scrollTop = 0;
    if (which === 'task') { assignment(c); return; }
    if (which === 'output' && c.state !== 'succeeded') {
      note(['running','collecting','starting','reserved'].includes(c.state) ? '调用结束后显示输出。' :
        (states[c.state] || c.state)+'，没有可展示的成功回复。'+(c.error?' 错误代码 '+c.error:''));
      return;
    }
    note('正在读取…');
    api('GET','/api/delegate/'+delegation.id+'/trace/'+c.id+'/'+which).then(res=>{
      if (seq !== request) return;
      if (res.status !== 200) {
        note(errors[res.data.error?.code] || '记录读取失败，请重新选择此项。'); return;
      }
      raw = res.data.text; copy.hidden = false;
      const source = {result:'原回复不可用，以下为已保存的任务产物。',report:'原回复不可用，以下为保留的最终报告。'}[res.data.source];
      function paint(original) {
        pane.replaceChildren(); pane.scrollTop = 0;
        if (source) pane.append(el('p',source));
        if (original) pane.append(el('pre',raw)); else renderReply(c,raw);
        format.textContent = original ? '阅读视图' : '原文';
        format.onclick = () => paint(!original);
      }
      format.hidden = which !== 'output';
      paint(which==='prompt');
    }).catch(()=>{ if (seq===request) note('暂时无法读取，请重新选择此项。'); });
  }
  copy.onclick = async () => {
    const seq = request;
    try {
      await navigator.clipboard.writeText(raw);
      if (seq===request) copy.textContent = '已复制';
    } catch { if (seq===request) copy.textContent = '请手动复制'; }
    setTimeout(()=>{ if (seq===request) copy.textContent = '复制'; },1700);
  };
  tabs.forEach(b=>b.onclick=()=>{ part=b.dataset.part; showContent(); });
  function select(c, keepContent=false) {
    selected = c;
    for (const b of list.children) b.setAttribute('aria-pressed',String(b.dataset.id===c.id));
    if (keepContent) return;
    const head = el('div'), time = el('span');
    head.className = 'trace-title';
    head.append(el('strong',title(c)),status(c),time);
    time.className = 'trace-time'; time.textContent = elapsed(c);
    const meta = el('p',c.label+'  ·  '+toolName(c.tool)+'  ·  请求模型 '+model(c)+'  ·  实际模型 '+(c.actual_model || '未返回'));
    const stamp = c.started_at ? date(c.started_at)+' '+clock(c.started_at)+' – '+
      (c.ended_at ? (date(c.started_at)===date(c.ended_at)?'':date(c.ended_at)+' ')+clock(c.ended_at) : '…') : '无开始时间';
    agent.replaceChildren(head,meta,el('p',stamp+'  ·  '+c.id+(c.attempt?'  ·  第 '+c.attempt+' 次尝试':'')+(c.error?'  ·  '+c.error+(c.error_option?'（'+c.error_option+'）':''):'')
      +(c.attempt_state==='failed' && failReason(c)?'  ·  '+failReason(c):'')+(retried(c)?'  ·  已由后续尝试替代':'')));
    showContent();
  }
  function callButton(c) {
    const b = el('button'), main = el('span'), right = el('span');
    b.type = 'button'; b.dataset.id = c.id;
    const look = looks[c.role] || SLOT_LOOK[c.slot_index%SLOT_LOOK.length] || SLOT_LOOK[0];
    main.append(el('strong',c.label),el('small',title(c)+attemptTag(c)),el('code',model(c)));
    right.append(status(c),el('small',elapsed(c)));
    b.append(figure({look},42),main,right);
    b.onclick = () => {
      if (c.id!==selected?.id) part = 'output';
      select(c);
      if (window.matchMedia('(max-width: 800px)').matches) agent.scrollIntoView({block:'nearest'});
    };
    return b;
  }
  function eventText(e, byId) {
    const x = e.data;
    switch(e.kind) {
      case 'phase': return '委派'+(STATUS[x.status] || x.status)+(x.reason?' · '+x.reason:'');
      case 'plan': return '生成计划 v'+x.version+' · '+x.tasks+' 项任务';
      case 'invocation': return (byId.get(x.id)?.label || '调用')+' · '+x.id+' · '+(states[x.state] || x.state);
      case 'task_status': return x.task_id+' · '+(TASK[x.status] || x.status)+(x.attempt?' · 第 '+x.attempt+' 次':'')+(x.reason?' · '+x.reason:'');
      case 'budget': return '调用预算 · 已用 '+x.used+' / '+x.call_limit+' · 预留 '+x.reserved;
      case 'artifact': return (x.kind==='report'?'最终报告':'任务产物')+' · '+x.id+' · '+x.bytes+' B';
      case 'role_rebound': return (x.label || x.role)+' 改用 '+(x.to?.tool || '?')+' · '+(x.to?.model || '?')+'（原 '+(x.from?.tool || '?')+' · '+(x.from?.model || '?')+'）';
      case 'final': return '汇总完成 · 纳入 '+x.inputs+' 项 · 缺口 '+x.gaps+' 项';
      default: return e.kind;
    }
  }
  function display(data) {
    trace = data;
    const calls = data.calls, byId = new Map(calls.map(c=>[c.id,c]));
    const terminal = ['done','canceled','failed'].includes(delegation.status);
    const total = terminal ? ' · 总历时 '+duration(data.updated_at-data.created_at)+'（含等待）' : '';
    $('trace-total').textContent = data.id+' · '+date(data.created_at)+' '+clock(data.created_at)+total;
    message.hidden = calls.length>0 && !data.purged;
    message.textContent = data.purged ? '中间文件已清理，仅保留调用信息和可用的最终报告。' : '尚未发起调用。';
    split.hidden = !calls.length;
    events.querySelector('summary').textContent = '执行日志 · '+data.events.length+' 条事件';
    const items = data.events.map(e=>{
      const li = el('li');
      li.append(el('code','#'+e.seq),el('time',clock(e.at)),el('span',eventText(e,byId)));
      return li;
    });
    events.querySelector('ol').replaceChildren(...items);
    events.hidden = !items.length;
    if (!calls.length) return;
    // The task table remains available for retries, blocked and non-executed tasks.
    hideCompletedTable();
    const current = byId.get(selected?.id);
    const focus = list.contains(document.activeElement) ? document.activeElement.dataset.id : null;
    list.replaceChildren(...calls.map(callButton));
    if (focus) Array.from(list.children).find(b=>b.dataset.id===focus)?.focus({preventScroll:true});
    select(current || calls[0],current && current.state===selected.state && current.attempt_state===selected.attempt_state && part!=='task');
    clearInterval(timer);
    const running = calls.filter(c=>['running','collecting'].includes(c.state));
    if (running.length) timer = setInterval(()=>{
      for (const c of running) {
        list.children[calls.indexOf(c)].lastChild.lastChild.textContent = elapsed(c);
        if (c===selected) agent.querySelector('.trace-time').textContent = elapsed(c);
      }
    },1000);
  }
  function hideCompletedTable() {
    if (trace && delegation.status==='done' && delegation.outcome==='complete'
        && delegation.tasks.every(t=>trace.calls.some(c=>c.task_id===t.id))) $('d-tasks').hidden = true;
  }
  function update(d) {
    if (cursor===d.cursor && delegation?.id===d.id) {
      hideCompletedTable();
      return;
    }
    const token = ++generation;
    delegation = d; cursor = d.cursor; root.hidden = false;
    if (!trace) { message.hidden = false; message.textContent = '正在读取执行过程…'; }
    api('GET','/api/delegate/'+d.id+'/trace').then(res=>{
      if (token!==generation) return;
      if (res.status!==200) throw Error();
      display(res.data);
    }).catch(()=>{
      if (token!==generation) return;
      cursor = null; message.hidden = false;
      const retry = el('button','重新读取'); retry.className = 'link'; retry.onclick = ()=>update(d);
      message.replaceChildren('暂时无法读取执行过程。',retry);
    });
  }
  $('trace-final').onclick = () => { $('d-report').focus({preventScroll:true}); $('d-report').scrollIntoView(); };
  function report(text) {
    const readable = $('d-readable'), source = $('d-report-text'), toggle = $('d-source');
    source.textContent = text;
    readable.replaceChildren();
    const marker = '\n---\n', i = text.indexOf(marker, text.startsWith('# '+delegation.goal) ? delegation.goal.length+2 : 0);
    const body = i<0 ? text : text.slice(i+marker.length);
    markdown(readable,body);
    if (i>=0) {
      const index = el('details');
      index.append(el('summary','查看交付说明与证据索引'));
      markdown(index,text.slice(0,i).replace('# '+delegation.goal,''));
      readable.append(index);
    }
    function view(original) {
      readable.hidden = original; source.hidden = !original;
      toggle.textContent = original ? '阅读视图' : '查看原文';
      toggle.onclick = () => view(!original);
    }
    view(false);
    $('d-report').hidden = $('trace-final').hidden = false;
  }
  return {clear,update,report};
}
