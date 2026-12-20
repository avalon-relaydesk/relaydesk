'use strict';

// The personal desk uses the same authenticated thread and member data as the discussion interface.
const personalDesk = (() => {
  let dispatch = {tasks:[], targets:[], total:0};
  let directory = {subjects:[], devices:[], mandates:[], can_create:false};
  let workSnapshot, registrySnapshot, targetSnapshot;
  let currentMandate = '', confirmation = null, lastEvidence = null;
  let registeredKind = 'subject';
  let context = 0, registrySerial = 0;
  let busyDispatch = false, busyMandate = false, busyRegister = false, busySign = false;

  function reset() {
    context++;
    registrySerial++;
    dispatch = {tasks:[], targets:[], total:0};
    directory = {subjects:[], devices:[], mandates:[], can_create:false};
    workSnapshot = registrySnapshot = targetSnapshot = undefined;
    busyDispatch = busyMandate = busyRegister = busySign = false;
    currentMandate = '';
    confirmation = lastEvidence = null;
    for (const id of ['register-dialog', 'mandate-dialog', 'mandate-create-dialog']) {
      if (byId(id).open) byId(id).close();
    }
    for (const id of ['register-form', 'mandate-create-form', 'quick-form']) byId(id).reset();
    for (const id of ['mandate-list','registry-subjects','registry-devices','desk-tasks','desk-pending-tasks','quick-target','quick-thread','mandate-detail','mandate-evidence']) byId(id)?.replaceChildren();
    for (const id of ['quick-feedback','register-feedback','mandate-feedback','mandate-create-feedback','mandate-state']) statusLine(id);
    const pendingArea = byId('desk-pending-area');
    if (pendingArea) pendingArea.hidden = true;
    const pendingCount = byId('desk-pending-count');
    if (pendingCount) pendingCount.textContent = '';
    byId('exchange-area').hidden = true;
    byId('exchange-list').replaceChildren();
    byId('mandate-area').hidden = true;
    byId('desk-nav').hidden = true;
    for (const id of ['register-form','mandate-create-form','quick-form']) {
      for (const field of byId(id).elements) field.disabled = false;
    }
    byId('quick-send').disabled = true;
  }

  const personType = {person:'个人',organization:'组织'};
  const mandateStatus = {'pending-proof':'等待双签',active:'委托有效',expired:'委托已到期',revoked:'委托已收回'};
  function stamp(value) {
    if (!value) return '尚无记录';
    return new Date(value).toLocaleString('zh-CN',{hour12:false});
  }
  function who(id) { return directory.subjects.find(item => item.id === id); }
  function device(id) { return directory.devices.find(item => item.id === id); }
  function subjectLabel(id) {
    const record = who(id);
    return record ? record.label + '（' + (personType[record.kind] || record.kind) + '）' : id;
  }
  function deviceLabel(id) { return device(id)?.label || id; }
  function grantLabel(value) {
    return el('span', mandateStatus[value] || value, 'pill status-' + (value === 'pending-proof' ? 'pending' : value));
  }
  function selectItems(field, choices, empty, keep = true) {
    const old = keep ? field.value : '';
    field.replaceChildren(new Option(empty, ''), ...choices.map(([id,label]) => new Option(label,id)));
    if (old && choices.some(([id]) => id === old)) field.value = old;
  }
  function quickTargets() {
    const thread = threads.find(item => item.id === byId('quick-thread').value);
    const targets = thread ? dispatch.targets.filter(item => item.scopes.includes(thread.scope)) : [];
    selectItems(byId('quick-target'),targets.map(item => [item.id,name(item.id)]),'选择接单成员');
    byId('quick-target').disabled = !targets.length || busyDispatch;
    byId('quick-send').disabled = !targets.length || !byId('quick-target').value || busyDispatch;
    byId('quick-scope').textContent = !threads.length ? '需先新建会话' :
      (thread && !targets.length ? '无可用成员' : '只读授权');
  }
  function quickOptions() {
    const snapshot = JSON.stringify([threads.map(t => [t.id,t.title,t.scope]), dispatch.targets,
      me.members.map(item => [item.id,item.name])]);
    if (snapshot === targetSnapshot) return;
    targetSnapshot = snapshot;
    selectItems(byId('quick-thread'),threads.map(t => [t.id,t.title]),'选择讨论原帖');
    if (threads.length === 1 && !byId('quick-thread').value) byId('quick-thread').value = threads[0].id;
    quickTargets();
  }
  function renderDeskTaskCard(task) {
    const card = el('article', null, 'desk-task-item');
    const mainBtn = button(null, () => {
      pendingTask = task.id;
      openThread(task.thread_id);
    }, 'desk-task-main');
    mainBtn.append(
      el('strong', task.goal),
      el('small', name(task.actor) + ' → ' + name(task.target) + ' · ' + task.thread_title + ' · ' + time(task.updated_at || task.finished_at)),
    );
    const right = el('div', null, 'desk-task-right');
    const pills = el('div', null, 'desk-task-pills');
    pills.append(taskState(task));
    const accPill = typeof acceptancePill === 'function' ? acceptancePill(task) : null;
    if (accPill) pills.append(accPill);
    right.append(pills);

    const showAccept = typeof canAcceptTask === 'function' && canAcceptTask(task);
    const showReceipt = typeof hasVerifiableReceipt === 'function' && hasVerifiableReceipt(task);
    if (showAccept || showReceipt) {
      const actions = el('div', null, 'desk-task-actions');
      if (showAccept) {
        const okBtn = button('签收', () => acceptTask(task, 'verified', '', okBtn), 'primary compact-btn');
        const badBtn = button('标为争议', () => openDisputeDialog(task), 'danger-outline compact-btn');
        actions.append(okBtn, badBtn);
      }
      if (showReceipt) {
        actions.append(button('查看回执', () => openReceiptDialog(task.id), 'quiet compact-btn'));
      }
      right.append(actions);
    }

    card.append(mainBtn, right);
    return card;
  }

  async function readWork(epoch) {
    const data = await api('/dispatch');
    if (epoch !== generation) return;
    dispatch = data;
    quickOptions();
    const pendingList = Array.isArray(data.pending_acceptance) ? data.pending_acceptance : [];
    const snap = JSON.stringify([data.tasks, pendingList, data.exchanges, me.members.map(item => [item.id, item.name])]);
    byId('desk-total').textContent = data.total > data.tasks.length ? '显示 ' + data.tasks.length + ' / ' + data.total + ' 项' : data.total + ' 项';
    statusLine('desk-state', data.tasks.length ? '' : '当前没有待办理的任务。已结束的任务可在「交流动态」查看回执。');
    if (snap === workSnapshot) return;
    workSnapshot = snap;
    const pendingArea = byId('desk-pending-area');
    const pendingHost = byId('desk-pending-tasks');
    const pendingCount = byId('desk-pending-count');
    if (pendingArea && pendingHost) {
      pendingArea.hidden = pendingList.length === 0;
      if (pendingCount) pendingCount.textContent = pendingList.length ? `${pendingList.length} 项` : '';
      pendingHost.replaceChildren(...pendingList.map(renderDeskTaskCard));
    }
    const exchanges = data.exchanges;
    byId('exchange-area').hidden = !Array.isArray(exchanges);
    if (Array.isArray(exchanges)) {
      const rows = exchanges.map(item => {
        const row = button(null, () => { pendingTask = item.last_task_id; openThread(item.thread_id); }, 'exchange-row');
        const title = threads.find(post => post.id === item.thread_id)?.title || '查看原帖';
        row.append(el('strong', name(item.sender) + ' → ' + name(item.recipient)),
          el('span', '回执 ' + item.answered + ' / 派出 ' + item.sent, 'pill status-' + (item.answered ? 'succeeded' : 'pending')),
          el('small', title + ' · 最近派出 ' + time(item.last_sent_at)));
        return row;
      });
      byId('exchange-list').replaceChildren(...(rows.length ? rows : [el('p','还没有成员间的任务往返记录。','muted')]));
    }
    byId('desk-tasks').replaceChildren(...data.tasks.map(renderDeskTaskCard));
  }

  async function quickSend(event) {
    event.preventDefault();
    const input = byId('quick-question');
    const question = input.value.trim();
    if (!question || busyDispatch || !me?.features?.personal_dispatch) return;
    const threadId = byId('quick-thread').value, target = byId('quick-target').value;
    const thread = threads.find(item => item.id === threadId);
    if (!thread || !dispatch.targets.some(item => item.id === target && item.scopes.includes(thread.scope))) return;
    busyDispatch = true;
    const serial = context;
    for (const id of ['quick-send','quick-thread','quick-target','quick-question']) byId(id).disabled = true;
    statusLine('quick-feedback','正在派单…');
    try { window.dispatchEvent(new CustomEvent('avalon:saber-signal', {detail: {kind: 'request.start', key: 'personal-dispatch', scenario: 'command', label: '快捷派单调度中…'}})); } catch {}
    try {
      const result = await submit('/dispatch',{thread_id:threadId,target,question});
      try { window.dispatchEvent(new CustomEvent('avalon:saber-signal', {detail: {kind: 'request.end', key: 'personal-dispatch', ok: true, doneScenario: 'command', holdMs: 2400}})); } catch {}
      if (serial !== context) return;
      input.value = '';
      statusLine('quick-feedback', '已派给'+name(target)+'，等待接单。');
      const anchor = el('a','查看原帖');
      const url = new URL('/',location.href);
      url.searchParams.set('thread',result.thread_id);
      anchor.href = url;
      anchor.addEventListener('click', e => {
        if (e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
        e.preventDefault(); openThread(result.thread_id,result.message_id);
      });
      byId('quick-feedback').append(anchor);
      refresh();
    } catch (error) {
      try { window.dispatchEvent(new CustomEvent('avalon:saber-signal', {detail: {kind: 'request.end', key: 'personal-dispatch', ok: false, error: true, label: '快捷派单失败，星盾警戒中'}})); } catch {}
      if (serial === context) {
        if (error.status === 401) report(error);
        else statusLine('quick-feedback',error.status ? error.message : '尚未收到派单回执，可保留原文重试。',true);
      }
    } finally {
      if (serial === context) {
        busyDispatch = false;
        byId('quick-thread').disabled = byId('quick-question').disabled = false;
        quickTargets();
      }
    }
  }

  function renderRegistry() {
    const snapshot = JSON.stringify([directory,threads.map(t => [t.id,t.title]),me.members.map(m => [m.id,m.name])]);
    if (snapshot === registrySnapshot) return;
    registrySnapshot = snapshot;
    for (const [id, kind, rows] of [['registry-subjects','subject',directory.subjects],['registry-devices','device',directory.devices]]) {
      const nodes = rows.map(item => {
        const node = el('div',kind === 'device' ? item.label : subjectLabel(item.id)+(item.is_owner ? ' · 当前机主可签发' : ''),'registry-item');
        node.append(el('small',item.id));
        const linked = directory.mandates.filter(binding => (kind === 'device' ? binding.device_id : binding.subject_id) === item.id);
        for (const binding of linked) {
          const peer = kind === 'device' ? subjectLabel(binding.subject_id) : deviceLabel(binding.device_id);
          node.append(button(peer+' · '+name(binding.agent)+' · '+(mandateStatus[binding.status] || binding.status),
            () => openMandate(binding.id),'text-control registry-binding'));
        }
        if (item.public_key) {
          const details = el('details');
          details.append(el('summary','查看登记公钥'),el('small',item.public_key));
          node.append(details);
        }
        return node;
      });
      if (!nodes.length) nodes.push(el('p',kind === 'device' ? '尚未登记设备' : '尚未登记主体','muted'));
      byId(id).replaceChildren(...nodes);
    }
    for (const id of ['add-subject','add-device','open-mandate']) byId(id).disabled = !directory.can_create;
    const rows = directory.mandates.map(item => {
      const row = button(null, () => openMandate(item.id),'mandate-row');
      row.append(el('strong',subjectLabel(item.issuer_id)+' → '+subjectLabel(item.subject_id)),grantLabel(item.status),
        el('small',deviceLabel(item.device_id)+' · '+name(item.agent)+' · 截止 '+stamp(item.expires_at)),
        el('small',item.question));
      return row;
    });
    byId('mandate-list').replaceChildren(...rows);
    statusLine('mandate-state',rows.length ? '' : (directory.can_create ? '尚无主体委托。可先登记主体和设备，再为一项只读任务签发委托。' : '尚无主体委托。签发委托需要已配置的配对服务。'));
    if (byId('mandate-dialog').open) refreshMandate();
  }

  async function readRegistry(epoch) {
    const serial = ++registrySerial;
    const result = await api('/personas/mandates');
    if (epoch !== generation || serial !== registrySerial) return;
    directory = result;
    byId('mandate-area').hidden = false;
    renderRegistry();
  }

  function openRegister(kind) {
    if (!directory.can_create || busyRegister) return;
    registeredKind = kind;
    byId('register-form').reset();
    byId('register-title').textContent = kind === 'device' ? '登记设备' : '登记主体';
    byId('register-label').maxLength = 80;
    byId('register-type-label').hidden = byId('register-owner-line').hidden = kind === 'device';
    configureKey();
    statusLine('register-feedback');
    byId('register-dialog').showModal();
  }
  function configureKey() {
    const required = registeredKind === 'device' || !byId('register-owner').checked;
    byId('register-key').required = required;
    byId('register-help').textContent = required ? '填写经独立渠道核对的公钥。私钥由持有者保管。' : '此主体使用当前机主登录身份签发委托，公钥可留空。';
    byId('register-key').setCustomValidity('');
  }
  async function register(event) {
    event.preventDefault();
    if (busyRegister || !directory.can_create) return;
    const key = byId('register-key'), label = byId('register-label').value.trim();
    if (!label) return;
    if ((key.required || key.value.trim()) && !/^[a-f\d]{64}$/i.test(key.value.trim())) {
      key.setCustomValidity('公钥应为 64 位十六进制字符串。'); key.reportValidity(); return;
    }
    const payload = {label};
    if (key.value.trim()) payload.public_key = key.value.trim().toLowerCase();
    if (registeredKind === 'subject') Object.assign(payload,{kind:byId('register-type').value,is_owner:byId('register-owner').checked});
    busyRegister = true;
    const serial = context;
    byId('register-submit').disabled = true;
    byId('register-cancel').disabled = true;
    try {
      await api('/personas/'+(registeredKind === 'subject' ? 'subjects' : 'devices'),payload);
      if (serial !== context) return;
      byId('register-dialog').close();
      byId('registry').open = true;
      notice('已保存登记。');
      await readRegistry(generation);
    } catch (error) {
      if (serial === context) {
        if (error.status === 401) report(error);
        else statusLine('register-feedback',error.message,true);
      }
    } finally {
      if (serial === context) { busyRegister = false; byId('register-submit').disabled = byId('register-cancel').disabled = false; }
    }
  }
  function openCreate() {
    if (!directory.can_create || busySign) return;
    const issuers = directory.subjects.filter(item => item.is_owner);
    const recipients = directory.subjects.filter(item => item.public_key);
    const items = [
      ['mandate-issuer',issuers.map(item => [item.id,subjectLabel(item.id)+' · '+item.id.slice(0,8)]),'选择委托方'],
      ['mandate-subject',recipients.map(item => [item.id,subjectLabel(item.id)+' · '+item.id.slice(0,8)]),'选择已登记公钥的受托方'],
      ['mandate-device',directory.devices.map(item => [item.id,item.label+' · '+item.id.slice(0,8)]),'选择受托设备'],
      ['mandate-thread',threads.map(item => [item.id,item.title]),'选择原帖'],
    ];
    if (!issuers.length || !recipients.length || !directory.devices.length) {
      byId('registry').open = true;
      statusLine('mandate-state','请先登记可签发的机主主体、持有公钥的受托主体，以及受托设备。');
      byId('add-subject').focus();
      return;
    }
    if (!threads.length) { notice('请先在「讨论原帖」新建一个原帖。'); return; }
    byId('mandate-create-form').reset();
    for (const [id,records,placeholder] of items) selectItems(byId(id),records,placeholder,false);
    byId('mandate-agent').setCustomValidity('');
    statusLine('mandate-create-feedback');
    byId('mandate-create-dialog').showModal();
  }
  async function sign(event) {
    event.preventDefault();
    if (busySign || !directory.can_create || !byId('mandate-agree').checked) return;
    const val = id => byId('mandate-'+id).value.trim();
    const payload = {issuer_id:val('issuer'),subject_id:val('subject'),device_id:val('device'),id:val('agent'),thread_id:val('thread'),question:val('question')};
    if (!who(payload.issuer_id)?.is_owner || !(who(payload.subject_id)?.public_key) || !device(payload.device_id) || !payload.question) return;
    if (!/^[a-z][a-z0-9-]{0,47}$/.test(payload.id)) {
      byId('mandate-agent').setCustomValidity('身份须为小写字母开头，可含数字和短横线。'); byId('mandate-agent').reportValidity(); return;
    }
    const serial = context;
    busySign = true;
    for (const field of byId('mandate-create-form').elements) field.disabled = true;
    try {
      const result = await submit('/personas/mandates',payload);
      if (serial !== context) return;
      byId('mandate-create-dialog').close();
      resetInvite();
      byId('invite-dialog').showModal();
      showInvitation(result,true);
      refresh();
    } catch (error) {
      if (serial === context) {
        if (error.status === 401) report(error);
        else statusLine('mandate-create-feedback',error.status ? error.message : '未收到签发回执，可保留原内容重试。',true);
      }
    } finally {
      if (serial === context) {
        busySign = false;
        for (const field of byId('mandate-create-form').elements) field.disabled = false;
      }
    }
  }

  function openMandate(id) {
    if (!directory.mandates.some(item => item.id === id)) {
      notice('尚未读到这份委托书，请刷新成员授权。');
      return;
    }
    currentMandate = id;
    confirmation = lastEvidence = null;
    statusLine('mandate-feedback');
    byId('mandate-evidence').replaceChildren();
    refreshMandate();
    byId('mandate-dialog').showModal();
  }
  function refreshMandate() {
    const item = directory.mandates.find(item => item.id === currentMandate);
    if (!item) { byId('mandate-dialog').close(); return; }
    byId('mandate-title').textContent = item.question;
    const fields = el('dl',null,'persona-data');
    for (const [key,value] of [
      ['委托方',subjectLabel(item.issuer_id)],['受托方',subjectLabel(item.subject_id)],['主体标识',item.subject_id],['设备',deviceLabel(item.device_id)],['设备标识',item.device_id],
      ['Agent 身份',name(item.agent)],['委托范围','这一项只读任务'],['原帖',threads.find(t => t.id === item.thread_id)?.title || item.thread_id],['任务编号',item.task_id],['转授',item.can_delegate === false ? '禁止转授' : '未确认转授权限'],
      ['委托编号',item.id],['签发',stamp(item.issued_at)],['到期',stamp(item.expires_at)],
      ['凭据','主体公钥、设备公钥、限时工作票'],['身份依据',item.proof_at ? '主体与设备双签已核验 · '+stamp(item.proof_at) : '尚无主体和设备双签记录'],
      ['原帖完成回执',item.receipts.length+' 条'],
    ]) addPair(fields,key,value);
    if (item.revocation) addPair(fields,'收回记录',item.revocation.id+' · '+stamp(item.revocation.at));
    byId('mandate-detail').replaceChildren(grantLabel(item.status),fields);
    const eligible = ['pending-proof','active'].includes(item.status) && !!item.revision;
    if (confirmation && (!eligible || confirmation.revision !== item.revision)) confirmation = null;
    byId('mandate-revoke').hidden = !eligible;
    byId('mandate-confirm-box').hidden = !confirmation;
    byId('mandate-tools').hidden = !!confirmation;
    byId('mandate-yes').disabled = byId('mandate-no').disabled = busyMandate;
    byId('mandate-revoke').disabled = busyMandate;
    if (lastEvidence && (lastEvidence.id !== item.id || lastEvidence.status !== item.status)) {
      lastEvidence = null; byId('mandate-evidence').replaceChildren();
    }
  }
  async function verify(id) {
    const evidence = await api('/personas/mandates/'+encodeURIComponent(id)+'/evidence');
    if (currentMandate !== id || !byId('mandate-dialog').open) return;
    const panel = byId('mandate-evidence');
    panel.replaceChildren();
    const dl = el('dl',null,'persona-data');
    addPair(dl,'查询来源','中继委托与回执记录');
    addPair(dl,'委托编号',evidence.mandate_id);
    addPair(dl,'任务编号',evidence.task_id);
    addPair(dl,'当前状态',mandateStatus[evidence.status] || evidence.status);
    if (evidence.proof_at) addPair(dl,'双签验证',stamp(evidence.proof_at));
    if (evidence.revocation) {
      addPair(dl,'收回凭据',evidence.revocation.id);
      addPair(dl,'收回主体',subjectLabel(evidence.revocation.by));
      addPair(dl,'记录时间',stamp(evidence.revocation.at));
      addPair(dl,'关联凭据',evidence.revocation.credential_invalidated ? '服务端记录为失效' : '尚未确认失效');
    }
    panel.append(dl);
    for (const receipt of evidence.receipts) {
      panel.append(button('查看回执 '+stamp(receipt.at),() => {
        byId('mandate-dialog').close(); openThread(evidence.thread_id,receipt.id);
      },'text-control'));
    }
    lastEvidence = {id,status:evidence.status};
  }
  async function revoke() {
    const record = confirmation;
    if (!record || busyMandate) return;
    busyMandate = true; refreshMandate();
    try {
      await api('/personas/mandates/'+encodeURIComponent(record.id)+'/revoke',{revision:record.revision});
      if (currentMandate !== record.id) return;
      confirmation = null;
      statusLine('mandate-feedback','委托已收回，正在核对服务端记录…');
      await readRegistry(generation);
      await verify(record.id);
      if (currentMandate === record.id) statusLine('mandate-feedback','已读取最新的服务端记录。');
    } catch (error) {
      if (error.status === 401) report(error);
      else if (currentMandate === record.id) statusLine('mandate-feedback',error.message || '未收到服务端回执，刷新后核对。',true);
    } finally { busyMandate = false; if (currentMandate === record.id) refreshMandate(); }
  }
  function initialize() {
    byId('refresh-desk').addEventListener('click',refresh);
    byId('quick-thread').addEventListener('change',quickTargets);
    byId('quick-target').addEventListener('change',quickTargets);
    byId('quick-form').addEventListener('submit',quickSend);
    byId('add-subject').addEventListener('click',() => openRegister('subject'));
    byId('add-device').addEventListener('click',() => openRegister('device'));
    byId('register-owner').addEventListener('change',configureKey);
    byId('register-key').addEventListener('input',() => byId('register-key').setCustomValidity(''));
    byId('register-form').addEventListener('submit',register);
    byId('register-cancel').addEventListener('click',() => byId('register-dialog').close());
    byId('register-dialog').addEventListener('cancel',e => { if (busyRegister) e.preventDefault(); });
    byId('open-mandate').addEventListener('click',openCreate);
    byId('mandate-create-form').addEventListener('submit',sign);
    for (const field of byId('mandate-create-form').elements) {
      if (field.id !== 'mandate-agree') field.addEventListener('input',() => {
        byId('mandate-agree').checked=false; byId('mandate-agent').setCustomValidity('');
      });
    }
    byId('mandate-create-cancel').addEventListener('click',() => byId('mandate-create-dialog').close());
    byId('mandate-create-dialog').addEventListener('cancel',e => { if (busySign) e.preventDefault(); });
    byId('mandate-close').addEventListener('click',() => byId('mandate-dialog').close());
    byId('mandate-dialog').addEventListener('close',() => { currentMandate=''; confirmation=lastEvidence=null; });
    byId('mandate-revoke').addEventListener('click',() => {
      const record = directory.mandates.find(item => item.id === currentMandate);
      if (!record?.revision || !['active','pending-proof'].includes(record.status)) return;
      confirmation = {id:record.id,revision:record.revision};
      byId('mandate-confirm-desc').textContent='收回「'+name(record.agent)+'」的这项委托？收回后该身份无法领取或提交此任务。';
      refreshMandate();
      byId('mandate-no').focus();
    });
    byId('mandate-no').addEventListener('click',() => { confirmation=null; refreshMandate(); });
    byId('mandate-yes').addEventListener('click',revoke);
    byId('mandate-check').addEventListener('click',async () => {
      const id = currentMandate;
      try { await verify(id); }
      catch (error) { if (id === currentMandate) statusLine('mandate-feedback',error.message,true); }
    });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initialize, {once:true});
  else initialize();
  return {readWork,readRegistry,openMandate,reset};
})();
