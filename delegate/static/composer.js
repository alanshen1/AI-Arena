// UI state stays in this tab. The native form and server capability options remain authoritative.
const DelegateComposer = (() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const pattern = $('f-pattern'),
    goal = $('f-goal'),
    library = $('library'),
    atlas = $('atlas');
  const svgNS = 'http://www.w3.org/2000/svg';
  const drafts = new Map(),
    dirs = new Set();
  let selected = null,
    filter = '',
    inspecting = 0;
  function element(tag, text, cls) {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }
  function svg(tag, attrs) {
    const node = document.createElementNS(svgNS, tag);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
    return node;
  }
  function icon(name) {
    const art = name.startsWith('art-');
    const root = svg('svg', {
      class: art ? 'object' : 'icon',
      'aria-hidden': 'true',
      viewBox: art ? '0 0 180 140' : '0 0 24 24',
    });
    root.append(svg('use', { href: '/static/composer.svg#' + name }));
    return root;
  }
  function button(text, fn, symbol, cls) {
    const el = element('button', text, cls);
    el.type = 'button';
    if (symbol) el.prepend(icon(symbol));
    el.addEventListener('click', fn);
    return el;
  }
  for (const n of document.querySelectorAll('[data-symbol]')) n.prepend(icon(n.dataset.symbol));
  for (const b of document.querySelectorAll('[data-exit]')) b.onclick = () => b.closest('dialog').close();
  const dark = matchMedia('(prefers-color-scheme: dark)');
  let skin = 'auto';
  function setSkin(next) {
    skin = next;
    document.documentElement.classList.toggle('day', skin === 'light' || (skin === 'auto' && !dark.matches));
    for (const b of $('theme').children) b.setAttribute('aria-pressed', String(b.dataset.skin === skin));
  }
  for (const [i, b] of Array.from($('theme').children).entries()) {
    b.prepend(icon(['sun', 'moon', 'monitor'][i]));
    b.onclick = () => setSkin(b.dataset.skin);
  }
  dark.addEventListener('change', () => setSkin(skin));
  setSkin(skin);
  const modes = ['自动', '串行', '并行', '路由', '主管', '交接', '群聊', '黑板', '动态规划'];
  const patterns = [
    'auto',
    'pipeline',
    'parallel',
    'routing',
    'supervisor',
    'handoff',
    'group_chat',
    'blackboard',
    'magentic',
  ];
  const symbols = [
    'sparkles',
    'arrow-right-left',
    'git-fork',
    'workflow',
    'shield-check',
    'lock-keyhole',
    'message-square',
    'panels-top-left',
    'orbit',
  ];
  const explanations = [
    '规划者分析目标后，再决定如何分工。',
    '上一项产物放行后，下一项才会启动。',
    '两项任务独立进行，结果齐备后统一汇总。',
    '每次只选一个匹配者，虚线表示未选路径。',
    '主管逐项验收，未通过的任务退回返工。',
    '你批准交接后，下一位智能体才会接手。',
    '每轮讨论前，成员先阅读上一轮全部发言。',
    '依赖的产物全部放行后，下游才可读取。',
    '检查点重新评估，追加或改派需你批准。',
  ];
  const duties = [
    '拆解目标，选择适合任务的协作方式并提出计划。',
    '整合已放行的结果，记录分歧、依据和未决项。',
  ];
  const catalog = [
    {
      name: '代码审查',
      group: '研发质量',
      mode: 'parallel',
      why: '逻辑检查与回归风险可以分别评估。',
      goal: '检查本次提交的代码，按影响程度列出问题、复现步骤和修复建议。',
      roles: [
        ['逻辑检查', '逐项核对代码路径，定位边界条件与潜在缺陷。'],
        ['回归验证', '整理受影响的功能，列出复现步骤和回归场景。'],
      ],
      color: 0,
    },
    {
      name: '竞品分析',
      group: '产品研究',
      mode: 'parallel',
      why: '功能与定价可独立对比，最后汇总。',
      goal: '对比工作目录中的三份竞品资料，整理功能差异和定价表，并提出产品改进建议。',
      roles: [
        ['功能对比', '对照资料提取核心功能、限制和产品差异。'],
        ['定价研究', '核对价格、用量和计费口径，整理可比数据。'],
      ],
      color: 1,
    },
    {
      name: '方案评审',
      group: '产品研究',
      mode: 'parallel',
      why: '体验与技术独立评审，减少相互影响。',
      goal: '请从用户体验和技术实现两个角度，独立评审新版控制台方案，汇总分歧并给出改进优先级。',
      roles: [
        ['体验评审', '检查用户路径、操作反馈与上手成本，列出体验问题。'],
        ['技术评审', '核对实现约束、开发投入与维护风险，提出可行建议。'],
      ],
      color: 2,
    },
    {
      name: '测试设计',
      group: '研发质量',
      mode: 'pipeline',
      why: '先拆解场景，再按场景设计用例。',
      goal: '根据需求和现有流程，设计覆盖正常、异常与边界条件的测试用例。列出前置条件、操作步骤、预期结果和优先级。',
      roles: [
        ['场景拆解', '按业务流程、角色权限与边界条件拆解测试场景。'],
        ['用例设计', '编写可复现的步骤和预期结果，标注优先级。'],
      ],
      color: 3,
    },
    {
      name: '数据分析',
      group: '业务分析',
      mode: 'pipeline',
      why: '先核对数据质量，再分析趋势。',
      goal: '核对材料中的数据口径、缺失和重复记录，分析趋势与异常变化。用对比表汇总结论，标明证据和待核实的原因。',
      roles: [
        ['质量核查', '核对统计口径、缺失值和重复数据，评估数据质量。'],
        ['趋势分析', '比较各期指标，识别变化趋势和异常，并列出证据。'],
      ],
      color: 4,
    },
    {
      name: '文档整理',
      group: '内容协作',
      mode: 'pipeline',
      why: '先归类去重，再提炼和校对摘要。',
      goal: '将目录内的文档按主题归类，合并重复内容并保留来源。输出目录、关键结论、冲突信息和待办清单。',
      roles: [
        ['资料归类', '按主题整理来源和版本，标记重复与冲突。'],
        ['摘要校对', '提炼结论与待办，逐条回查原文依据。'],
      ],
      color: 5,
    },
    {
      name: '故障排查',
      group: '研发质量',
      mode: 'magentic',
      why: '根据每轮证据重新判断排查方向。',
      goal: '从日志和变更记录还原故障时间线，逐步验证可能原因。每个检查点列出证据、剩余疑点和下一步建议。',
      roles: [
        ['证据排查', '整理日志、时间戳和近期变更，确定异常范围。'],
        ['假设验证', '逐条检查候选原因，区分已有证据和待验证假设。'],
      ],
      color: 3,
      icon: 'bug',
    },
    {
      name: '需求拆解',
      group: '产品研究',
      mode: 'pipeline',
      why: '先确认范围，再拆分用户故事。',
      goal: '将需求说明拆成可实施的用户故事，先梳理业务边界，再列依赖、优先级与可验证的验收条件。',
      roles: [
        ['范围梳理', '提取目标用户、业务边界与限制条件。'],
        ['故事拆分', '拆分可交付的工作项，写明依赖和验收条件。'],
      ],
      color: 0,
      icon: 'blocks',
    },
    {
      name: '发布评估',
      group: '研发质量',
      mode: 'supervisor',
      why: '逐项验收发布条件，未通过项退回复核。',
      goal: '逐项检查发布清单、测试结果和回滚方案。列出未通过项、证据与建议负责人，给出是否具备发布条件的建议。',
      roles: [
        ['质量检查', '结合验收条件核对测试结果和遗留问题。'],
        ['回滚核验', '检查回滚触发条件、操作步骤和缺失的演练记录。'],
      ],
      color: 2,
      icon: 'rocket',
    },
    {
      name: '用户研究',
      group: '产品研究',
      mode: 'blackboard',
      why: '访谈证据集中归档，方便交叉引用。',
      goal: '分析访谈与反馈资料，按用户场景归纳痛点。为每个发现保留原文出处，合并相似问题并标明反例。',
      roles: [
        ['访谈编码', '为访谈片段标注场景、问题和材料出处。'],
        ['洞察提炼', '基于归类后的证据提炼共性需求，标出例外。'],
      ],
      color: 1,
      icon: 'users',
    },
    {
      name: '创意讨论',
      group: '产品研究',
      mode: 'group_chat',
      why: '先独立提案，再由各方互评。',
      goal: '围绕目标用户和业务限制，从产品、设计和运营三个角度开展讨论。首轮独立提案，后续轮次互评，输出三个候选方向和取舍。',
      roles: [
        ['产品构思', '给出价值假设和可验证的产品创意。'],
        ['设计评议', '从使用体验和实现成本评议候选方向。'],
      ],
      color: 5,
      icon: 'lightbulb',
    },
    {
      name: '市场调研',
      group: '业务分析',
      mode: 'parallel',
      why: '客群和市场格局可分别调查。',
      goal: '从给定资料分别分析目标客群与市场格局，核对来源和时间范围，形成机会清单并说明不确定性。',
      roles: [
        ['客群画像', '按场景归纳目标客群和需求证据。'],
        ['市场格局', '分析市场分层、替代方案及资料空白。'],
      ],
      color: 4,
      icon: 'globe',
    },
    {
      name: '会议纪要',
      group: '内容协作',
      mode: 'pipeline',
      why: '先提取决议，再整理行动清单。',
      goal: '从会议记录提取议题和结论，再整理待办、负责人和截止时间。缺失信息标为待确认，保留原文依据。',
      roles: [
        ['议题提取', '按议题整理讨论记录，区分决议和建议。'],
        ['行动清单', '逐项核对责任人、期限及尚未决定的事项。'],
      ],
      color: 5,
      icon: 'calendar-days',
    },
    {
      name: '多语翻译',
      group: '内容协作',
      mode: 'handoff',
      why: '译稿经你批准后，再交给审校者。',
      goal: '根据原文和术语表翻译成目标语言。先提交译稿，待我批准后交给另一位成员复核术语、一致性和语气，列出修订理由。',
      roles: [
        ['初稿翻译', '遵循指定术语和语气完成译稿，标记歧义。'],
        ['译文审校', '交接获批后对照原文复核遗漏、数字和术语。'],
      ],
      color: 2,
      icon: 'languages',
    },
    {
      name: '报告撰写',
      group: '内容协作',
      mode: 'blackboard',
      why: '共享来源和数据，写作时统一引用。',
      goal: '汇集目录内的材料与数据，建立带来源的证据清单，再撰写包含摘要、主要发现与建议的报告。区分事实和推断。',
      roles: [
        ['资料摘录', '登记引用段落与出处，供报告引用。'],
        ['数据核对', '检查数字与口径，登记可复用的数据表。'],
      ],
      color: 3,
      icon: 'notebook-pen',
    },
    {
      name: '客户分析',
      group: '业务分析',
      mode: 'parallel',
      why: '需求和互动记录可分开梳理。',
      goal: '独立梳理客户需求与历史互动，汇总关键联系人、潜在机会、风险和下一步跟进建议。请给出材料依据。',
      roles: [
        ['需求分析', '整理客户提出的目标、需求和约束。'],
        ['互动回顾', '按时间线核对互动记录与未完成承诺。'],
      ],
      color: 4,
      icon: 'contact',
    },
    {
      name: '工单分派',
      group: '业务分析',
      mode: 'routing',
      why: '按工单类型选一位匹配的处理者。',
      goal: '识别这条工单的类型和紧急程度，从产品支持与技术支持中选择一位匹配的处理者，给出分派理由和答复草稿。',
      roles: [
        ['产品支持', '处理使用方式和产品规则类咨询。'],
        ['技术支持', '处理异常与故障问题，列出复现所需信息。'],
      ],
      color: 0,
      icon: 'ticket',
    },
    {
      name: '综合研究',
      group: '业务分析',
      mode: 'auto',
      why: '研究路径未定，由规划者按目标选择。',
      goal: '阅读目录中的材料，围绕指定主题拟定研究步骤，按问题之间的依赖安排分工，交付带出处的结论和待核实清单。',
      roles: [
        ['材料审阅', '检查材料覆盖面与信息来源。'],
        ['结论核验', '交叉比对结论和证据，标出不确定项。'],
      ],
      color: 1,
      icon: 'telescope',
    },
  ];
  const names = Object.fromEntries(patterns.map((key, i) => [key, modes[i]]));
  const desc = [
    '按目标选择',
    '按顺序执行',
    '独立分工',
    '匹配处理者',
    '逐项验收',
    '批准后交接',
    '多轮讨论',
    '共享产物',
    '按进度调整',
  ];
  const groups = ['全部', ...new Set(catalog.map((t) => t.group))];
  const option = (key) => Array.from(pattern.options).find((o) => o.value === key);
  const enabled = (key) => Boolean(key && option(key) && !option(key).disabled);
  function saveDraft() {
    drafts.set(selected, { goal: goal.value, criteria: $('f-criteria').value, mode: pattern.value });
  }
  function beforeClone() {
    saveDraft();
    selected = null;
  }
  function setMode(key) {
    if (!enabled(key)) return;
    pattern.value = key;
    pattern.dispatchEvent(new Event('change', { bubbles: true }));
  }
  function applyTemplate(item) {
    saveDraft();
    selected = item;
    const draft = drafts.get(item);
    goal.value = draft?.goal ?? item?.goal ?? '';
    $('f-criteria').value = draft?.criteria ?? '';
    if (library.open) library.close();
    $('new-error').textContent = '';
    goal.dispatchEvent(new Event('input', { bubbles: true }));
    const choice = [draft?.mode, item?.mode, 'auto', pattern.value].find(enabled);
    if (choice) setMode(choice);
    else refresh();
    if (!item) goal.focus();
  }
  function cards(container, items) {
    container.replaceChildren();
    for (const item of items) {
      const active = selected === item,
        i = catalog.indexOf(item);
      const b = button('', () => applyTemplate(item), null, 'sample s' + item.color);
      b.setAttribute('aria-pressed', String(active));
      b.append(element('strong', item.name));
      const label = element('em', active ? '已选 · ' + names[pattern.value] : '推荐' + names[item.mode]);
      label.prepend(icon(active ? 'circle-check' : symbols[patterns.indexOf(item.mode)]));
      b.append(label);
      if (item.icon) {
        const gem = element('span', null, 'gem');
        gem.append(icon(item.icon));
        b.append(gem);
      } else b.append(icon('art-' + i));
      container.append(b);
    }
  }
  function search() {
    const q = $('query').value.trim().toLowerCase();
    const items = catalog.filter(
      (t) =>
        (!filter || filter === t.group) &&
        [t.name, t.goal, t.group, names[t.mode], t.mode, ...t.roles.map((r) => r[0])]
          .join(' ')
          .toLowerCase()
          .includes(q),
    );
    const list = $('matches');
    cards(list, items);
    if (!items.length) list.append(button('无匹配模板 · 清除筛选', resetLibrary));
    list.scrollTop = 0;
    for (const b of $('groups').children)
      b.setAttribute('aria-pressed', String((filter || '全部') === b.textContent));
  }
  for (const g of groups)
    $('groups').append(
      button(g, () => {
        filter = g === '全部' ? '' : g;
        search();
      }),
    );
  function resetLibrary() {
    filter = '';
    $('query').value = '';
    search();
  }
  $('query').oninput = search;
  $('browse').onclick = () => {
    resetLibrary();
    library.showModal();
  };
  $('blank').onclick = () => applyTemplate(null);
  $('from-history').onclick = () => document.querySelector('[data-view=history]').click();
  $('clear-goal').onclick = () => {
    goal.value = '';
    goal.dispatchEvent(new Event('input', { bubbles: true }));
    goal.focus();
  };
  function count() {
    $('goal-count').textContent = goal.value.length + ' 字';
  }
  goal.addEventListener('input', count);
  $('recent').onclick = () => {
    const box = $('path-options');
    box.replaceChildren();
    if (!dirs.size) box.append(element('p', '预检通过后，目录会出现在这里。关闭页面后清空。'));
    for (const dir of [...dirs].reverse().slice(0, 6))
      box.append(
        button(
          dir,
          () => {
            $('f-cwd').value = dir;
            $('f-cwd').dispatchEvent(new Event('input', { bubbles: true }));
            $('paths').close();
          },
          'folder-open',
        ),
      );
    $('paths').showModal();
  };
  function preflightReady(dir) {
    if (!$('btn-create').disabled && dir) {
      dirs.delete(dir);
      dirs.add(dir);
    }
    $('pre').scrollIntoView({ block: 'start' });
  }
  for (const b of document.querySelectorAll('[data-limit]'))
    b.onclick = () => {
      const input = $('f-limit');
      if (+b.dataset.limit > 0) input.stepUp();
      else input.stepDown();
      input.dispatchEvent(new Event('input', { bubbles: true }));
    };
  $('new').addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && (event.ctrlKey || event.metaKey) && !event.repeat) {
      event.preventDefault();
      $('btn-preflight').click();
    }
  });
  function refresh() {
    count();
    cards($('favorites'), catalog.slice(0, 6));
    $('chosen').textContent = selected ? '当前模板 · ' + selected.name : '空白草稿';
    const rec = selected?.mode || 'auto',
      current = pattern.value;
    if (!current) return;
    const six = [
      ...new Set([
        rec,
        'auto',
        'parallel',
        'pipeline',
        'supervisor',
        'handoff',
        'magentic',
        'group_chat',
        'routing',
        'blackboard',
      ]),
    ]
      .sort((a, b) => Number(enabled(b)) - Number(enabled(a)))
      .slice(0, 6);
    if (!six.includes(current)) six[5] = current;
    const list = $('quick-modes'),
      note = $('suggestion');
    list.replaceChildren();
    for (const key of six) {
      const i = patterns.indexOf(key),
        b = button('', () => setMode(key));
      b.setAttribute('aria-pressed', String(current === key));
      b.disabled = !enabled(key);
      b.title = option(key)?.textContent || '当前团队不可用';
      const name = element('strong', names[key]);
      name.prepend(icon(symbols[i]));
      if (current === key) name.append(icon('circle-check'));
      b.append(
        name,
        element(
          'small',
          b.disabled ? '当前团队不可用' : (selected && key === rec ? '推荐 · ' : '') + desc[i],
        ),
      );
      list.append(b);
    }
    note.replaceChildren();
    if (selected) {
      note.append(
        icon('sparkles'),
        element(
          'span',
          enabled(rec)
            ? '推荐' + names[rec] + ' · ' + selected.why
            : (option(rec)?.textContent || names[rec]) + ' 不可用，当前使用' + names[current] + '。',
        ),
      );
      if (current !== rec && enabled(rec)) note.append(button('恢复推荐', () => setMode(rec), null, 'quiet'));
    }
    if (current === 'supervisor' && $('f-review').value !== 'strict')
      note.append(element('b', '主管模式需选择「每个任务都验收」。'));
    if (current === 'routing' && $('f-review').value === 'strict')
      note.append(element('b', '路由不支持逐项验收，请调整验收策略或模式。'));
    $('current-mode').textContent = names[current];
    $('description').textContent = explanations[patterns.indexOf(current)];
    if (!$('new').hidden) draw($('diagram'), patterns.indexOf(current));
  }
  $('f-review').addEventListener('change', refresh);
  for (const id of ['f-participants', 'f-rounds']) {
    $(id).addEventListener('input', () => {
      if (pattern.value === 'group_chat') draw($('diagram'), patterns.indexOf('group_chat'));
    });
  }
  function inspect(i) {
    inspecting = i;
    const key = patterns[i];
    $('map-title').textContent = names[key] + '编排';
    $('map-note').textContent = explanations[i];
    $('availability').textContent = enabled(key)
      ? '分工示意 · 实际任务以审批计划为准'
      : option(key)?.textContent || '当前团队未开放此模式';
    $('use-mode').disabled = !enabled(key);
    $('use-mode').textContent = key === pattern.value ? '已选用 · 返回' : '使用此模式';
    for (const [j, b] of Array.from($('choices').children).entries())
      b.setAttribute('aria-pressed', String(i === j));
    $('choices').children[i].scrollIntoView({ block: 'nearest', inline: 'nearest' });
    draw($('large-net'), i);
  }
  for (const [i, name] of modes.entries()) $('choices').append(button(name, () => inspect(i), symbols[i]));
  function expand() {
    atlas.showModal();
    inspect(patterns.indexOf(pattern.value));
  }
  for (const id of ['all-modes', 'enlarge', 'current-mode']) $(id).onclick = expand;
  $('use-mode').onclick = () => {
    atlas.close();
    setMode(patterns[inspecting]);
  };
  atlas.onkeydown = (e) => {
    if (['ArrowRight', 'ArrowLeft'].includes(e.key)) {
      e.preventDefault();
      inspect((inspecting + (e.key === 'ArrowRight' ? 1 : 8)) % 9);
    }
  };
  for (const b of document.querySelectorAll('[data-step]'))
    b.onclick = () => {
      const keys = patterns.filter(enabled);
      if (keys.length)
        setMode(keys[(keys.indexOf(pattern.value) + Number(b.dataset.step) + keys.length) % keys.length]);
    };
  // Diagram data describes a proposal, never a running task. A long discussion
  // is condensed to the first and last rounds with the shared transcript between them.
  function discussion() {
    const bounded = (id) => {
      const field = $(id);
      return Math.max(+field.min, Math.min(+field.max, Math.trunc(field.valueAsNumber || +field.min)));
    };
    return { members: bounded('f-participants'), rounds: bounded('f-rounds') };
  }
  function spec(i) {
    const roles = selected?.roles || [
      ['执行者 A', '分析任务材料，给出第一份结论及依据。'],
      ['执行者 B', '补充另一角度的证据，标出风险与未决项。'],
    ];
    const [[a, first], [b, second]] = roles,
      details = [first, second];
    let nodes = [],
      edges = [];
    function n(id, x, y, label, info, color = 'a', ic = 'orbit') {
      nodes.push({ id, x, y, label, info, color, ic });
    }
    function start(x = 46, y = 100, name = '规划') {
      n('p', x, y, name, duties[0]);
    }
    function end(x = 394, y = 100) {
      n('z', x, y, '汇总', duties[1], 'green', 'files');
    }
    function worker(k, x, y) {
      n(k ? 'b' : 'a', x, y, k ? b : a, details[k], k ? 'blue' : 'purple', k ? 'code-xml' : 'scan-eye');
    }
    function e(from, to, kind = '', bend = 0) {
      edges.push({ from, to, kind, bend });
    }
    function chain(...list) {
      list.slice(1).forEach((t, k) => e(list[k], t));
    }
    switch (i) {
      case 0:
        start(49, 100, '目标');
        n(
          'q',
          197,
          100,
          '智能选型',
          '根据任务依赖、可用角色和调用上限推荐一种模式。此时未调用模型。',
          'purple',
          'sparkles',
        );
        ['串行', '并行', '其他模式'].forEach((t, j) => {
          n(
            'c' + j,
            365,
            34 + j * 66,
            t,
            [
              '前一步完成后再执行下一步。',
              '拆出互不依赖的任务同时处理。',
              '也可能选择路由、主管、交接或其他协作模式。',
            ][j],
            j === 1 ? 'blue' : 'a',
            symbols[j + 1],
          );
          e('q', 'c' + j, 'alt');
        });
        e('p', 'q');
        break;
      case 1:
        start(43, 58);
        worker(0, 157, 58);
        worker(1, 279, 142);
        end(397, 142);
        chain('p', 'a', 'b', 'z');
        break;
      case 2:
        start();
        worker(0, 220, 49);
        worker(1, 220, 151);
        end();
        chain('p', 'a', 'z');
        chain('p', 'b', 'z');
        break;
      case 3:
        start(48, 100, '路由');
        nodes[0].info = '按请求内容匹配候选人，每次只指派一位。';
        worker(0, 220, 37);
        worker(1, 220, 100);
        n('c', 220, 163, '候选 C', '备选执行者，本次不分配任务。', 'muted', 'user');
        end();
        chain('p', 'b', 'z');
        for (let k of ['a', 'c']) {
          e('p', k, 'alt');
          e(k, 'z', 'alt');
          nodes.find((n) => n.id === k).info = '本次未选中。' + nodes.find((n) => n.id === k).info;
        }
        break;
      case 4:
        worker(0, 67, 43);
        worker(1, 67, 157);
        n('q', 228, 100, '主管验收', '逐项检查输出是否达到验收标准，未通过时要求返工。', 'a', 'shield-check');
        end();
        for (let k of ['a', 'b']) {
          e(k, 'q', '', k === 'a' ? 5 : -5);
          e('q', k, 'return', k === 'a' ? 23 : -23);
        }
        e('q', 'z');
        break;
      case 5:
        worker(0, 68, 124);
        n(
          'q',
          220,
          56,
          '你来批准',
          '核对阶段结果和交接对象。未获批准时，后续智能体不会接手。',
          'amber',
          'lock-keyhole',
        );
        worker(1, 372, 124);
        chain('a', 'q', 'b');
        break;
      case 6: {
        const { members, rounds } = discussion();
        const focus = [a, b, '反例和遗漏', '证据质量'];
        for (let k = 0; k < members; k++) {
          const y = ((k + 0.5) * 200) / members;
          const name = 'ABCD'[k],
            color = ['purple', 'blue', 'green', 'amber'][k];
          n(
            'l' + k,
            70,
            y,
            '首轮 ' + name,
            '围绕' + focus[k] + '独立提出观点和证据。',
            color,
            'message-square',
          );
          e('l' + k, 'q');
          if (rounds > 1) {
            n(
              'r' + k,
              370,
              y,
              '第' + rounds + '轮 ' + name,
              '阅读上一轮全部发言，回应分歧并修订建议。',
              color,
              'message-square',
            );
            e('q', 'r' + k);
          }
        }
        n(
          'q',
          220,
          100,
          rounds > 2 ? '逐轮共享' : '共享发言',
          '本轮发言到齐后，向成员共享完整记录。',
          'a',
          'files',
        );
        if (rounds === 1) {
          end(370);
          e('q', 'z');
        }
        break;
      }
      case 7:
        worker(0, 66, 42);
        worker(1, 66, 158);
        n('q', 220, 100, '产物板', '登记产物及放行状态，只向下游提供已放行的依赖。', 'a', 'panels-top-left');
        n('z', 377, 42, '交叉核对', '读取已放行的两份产物，查验差异和冲突。', 'green', 'files');
        n('c', 377, 158, '整理证据', '从共享产物中提取依据，整理可追溯的证据清单。', 'green', 'file-text');
        e('a', 'q');
        e('b', 'q');
        e('q', 'z');
        e('q', 'c');
        break;
      case 8:
        n(
          'a',
          63,
          63,
          '按计划执行',
          '按已批准的计划处理当前任务，到达检查点时提交进展。',
          'purple',
          'workflow',
        );
        n('q', 220, 63, '检查点', '重新评估进度和剩余工作，决定继续还是提出计划调整。', 'a', 'orbit');
        n(
          'b',
          220,
          161,
          '批准调整',
          '追加任务或改派执行者前需要你批准，批准后回到执行环节。',
          'amber',
          'shield-check',
        );
        n('z', 384, 63, '继续', '沿原计划推进，完成剩余工作后再汇总。', 'green', 'arrow-right');
        chain('a', 'q', 'z');
        e('q', 'b', 'return');
        e('b', 'a', 'return', -36);
        break;
    }
    return { nodes, edges, w: 440, h: 200 };
  }
  const previous = new WeakMap();
  function hideTip() {
    $('nodeTip')?.remove();
  }
  function tip(el, n) {
    hideTip();
    const box = element('div');
    box.id = 'nodeTip';
    box.role = 'tooltip';
    box.append(element('strong', n.label), element('p', n.info));
    (atlas.open ? atlas : document.body).append(box);
    const r = el.getBoundingClientRect();
    box.style.left =
      Math.max(8, Math.min(innerWidth - box.offsetWidth - 9, r.x + r.width / 2 - box.offsetWidth / 2)) + 'px';
    box.style.top = (r.top > box.offsetHeight + 10 ? r.top - box.offsetHeight - 9 : r.bottom + 8) + 'px';
  }
  atlas.addEventListener('close', hideTip);
  addEventListener('scroll', hideTip, true);
  document.addEventListener('pointerdown', (e) => {
    if (!e.target.closest('.vertex')) hideTip();
  });
  function draw(root, index, animate = true) {
    if (!root.clientWidth || index < 0) return;
    hideTip();
    const g = spec(index),
      prev = previous.get(root);
    if (prev) cancelAnimationFrame(prev.frame);
    previous.set(root, g);
    const morph = animate && prev && !matchMedia('(prefers-reduced-motion: reduce)').matches;
    const lines = svg('svg', { viewBox: '0 0 440 200', preserveAspectRatio: 'none', 'aria-hidden': 'true' });
    const defs = svg('defs', {});
    lines.append(defs);
    root.replaceChildren(lines);
    const by = new Map();
    for (const c of ['a', 'amber', 'muted']) {
      const marker = svg('marker', {
        id: root.id + c,
        viewBox: '0 0 10 10',
        refX: 9,
        refY: 5,
        markerWidth: 5,
        markerHeight: 5,
        orient: 'auto',
      });
      marker.append(svg('path', { d: 'M0 0L10 5L0 10Z', fill: 'var(--' + c + ')' }));
      defs.append(marker);
    }
    for (const n of g.nodes) {
      const el = button(n.label, () => tip(el, n), n.ic, 'vertex');
      el.style.setProperty('--tone', 'var(--' + n.color + ')');
      el.setAttribute('aria-label', n.label + '，' + n.info);
      el.onmouseenter = el.onfocus = () => tip(el, n);
      el.onmouseleave = el.onblur = hideTip;
      root.append(el);
      const old =
        morph &&
        (prev.nodes.find((a) => a.id === n.id) || prev.nodes.find((a) => a.id === 'q') || prev.nodes[0]);
      by.set(n.id, {
        el,
        n,
        old: old || n,
        hw: (el.offsetWidth * g.w) / root.clientWidth / 2 + 3,
        hh: (el.offsetHeight * g.h) / root.clientHeight / 2 + 3,
      });
    }
    const paths = g.edges.map((e) => {
      const c = { alt: 'muted', return: 'amber' }[e.kind] || 'a';
      const p = svg('path', { stroke: 'var(--' + c + ')', 'marker-end': 'url(#' + root.id + c + ')' });
      if (e.kind) p.setAttribute('stroke-dasharray', '5 4');
      lines.append(p);
      return p;
    });
    function frame(f) {
      let u = 1 - (1 - f) ** 3;
      by.forEach((q) => {
        let { n, old, el } = q;
        q.x = old.x * (1 - u) + n.x * u;
        q.y = old.y * (1 - u) + n.y * u;
        el.style.left = (q.x / g.w) * 100 + '%';
        el.style.top = (q.y / g.h) * 100 + '%';
        el.style.opacity = 0.3 + 0.7 * u;
      });
      g.edges.forEach((e, i) => {
        let a = by.get(e.from),
          b = by.get(e.to),
          dx = b.x - a.x,
          dy = b.y - a.y,
          p = paths[i],
          d = Math.hypot(dx, dy) || 1;
        let vx = (-dy / d) * e.bend,
          vy = (dx / d) * e.bend;
        function point(q, x, y) {
          let k = 1 / Math.max(Math.abs(x) / q.hw, Math.abs(y) / q.hh, 0.001);
          return [q.x + x * k, q.y + y * k];
        }
        let [x, y] = point(a, dx + vx * 3, dy + vy * 3),
          [X, Y] = point(b, -dx + vx * 3, -dy + vy * 3);
        if (!e.bend && Math.abs(dx) > 1) {
          x = a.x + Math.sign(dx) * a.hw;
          X = b.x - Math.sign(dx) * b.hw;
          y = a.y;
          Y = b.y;
          if (Math.abs(dy) > 1) {
            y += Math.sign(dy) * a.hh * 0.32;
            Y -= Math.sign(dy) * b.hh * 0.32;
          }
        }
        let m = (x + X) / 2;
        p.setAttribute(
          'd',
          e.bend
            ? 'M' +
                x +
                ' ' +
                y +
                ' Q' +
                ((x + X) / 2 + vx * 1.7) +
                ' ' +
                ((y + Y) / 2 + vy * 1.7) +
                ' ' +
                X +
                ' ' +
                Y
            : 'M' + x + ' ' + y + ' C' + m + ' ' + y + ' ' + m + ' ' + Y + ' ' + X + ' ' + Y,
        );
        p.style.opacity = u * (e.kind === 'alt' ? 0.62 : 1);
      });
      if (f < 1) g.frame = requestAnimationFrame((t) => frame(Math.min(1, (t - start) / 510)));
    }
    let start = performance.now();
    frame(morph ? 0 : 1);
  }
  const observer = new ResizeObserver((entries) => {
    for (const { target } of entries)
      if (target.clientWidth)
        draw(target, target === $('large-net') ? inspecting : patterns.indexOf(pattern.value), false);
  });
  observer.observe($('diagram'));
  observer.observe($('large-net'));
  return { refresh, beforeClone, preflightReady };
})();
