'use strict';

(() => {
  const node = id => document.getElementById(id);
  const c = id => node('community-' + id);
  const g = id => node('guidance-' + id);
  const t = (key, params) => window.avalonI18n.t('community.' + key, params);
  const gt = (key, params) => window.avalonI18n.t('guidance.' + key, params);
  const show = (el, visible) => { el.hidden = !visible; };
  const pressed = (el, on) => el.setAttribute('aria-pressed', String(on));
  const dlg = c('dialog');
  const run = g('dialog');
  let epoch = 0, profile = {}, mode = 'feedback', busy = false, draft = null;
  let authorization, pollTimer, promptTimer, active, seq = 0, refreshTimer;
  const status = (key = '', params) => {
    c('status').textContent = key ? t(key, params) : '';
    const target = profile.repo && ['checkIssues', 'sent'].includes(key)
      ? 'https://github.com/' + profile.repo + '/issues' : '';
    setLink(c('ticket'), key === 'sent' && target ? target + '/' + params.number : target);
  };

  function setLink(anchor, destination) {
    if (destination) anchor.setAttribute('href', destination);
    else anchor.removeAttribute('href');
    show(anchor, Boolean(destination));
  }

  function render() {
    const star = mode === 'support';
    const reviewing = mode === 'review';
    const editing = mode === 'feedback';
    const sensitive = c('kind').value === 'security';
    const connected = Boolean(profile.login && profile.nonce);
    const target = profile.repo ? 'https://github.com/' + profile.repo : '';
    const pending = Boolean(authorization);
    pressed(c('support'), star);
    pressed(c('feedback'), !star);
    show(c('star'), star);
    show(c('form'), editing);
    show(c('sensitive'), sensitive);
    show(c('fields'), !sensitive);
    c('summary').disabled = c('body').disabled = sensitive;
    if (!sensitive) c('body').placeholder = t(c('kind').value + 'Hint');
    show(c('review'), reviewing);
    show(c('actions'), !editing || pending || connected);
    show(c('skip'), star);
    c('skip').textContent = profile.starred ? window.avalonI18n.t('common.done') : t('skip');
    show(c('device'), pending);
    show(c('disconnect'), pending || connected);
    c('disconnect').textContent = t(pending ? 'cancel' : 'disconnect');
    c('repo').textContent = target ? profile.repo : t('offline');
    c('web').textContent = t(star ? 'webStar' : 'webIssue');
    setLink(c('web'), target && !pending && (star || reviewing) && !(star && profile.starred)
      ? target + (star ? '' : '/issues/new/choose') : '');
    show(c('web-note'), reviewing && !c('web').hidden);
    setLink(c('advisory'), sensitive && target && profile.advisories ? target + '/security/advisories/new' : '');
    setLink(c('login'), pending ? 'https://github.com/login/device' : '');
    c('code').textContent = authorization?.code || '';
    show(c('direct-note'), profile.direct && !pending && !connected && (star || reviewing));
    show(c('direct'), profile.direct && !pending && (star || reviewing));
    c('direct').disabled = busy || (star && profile.starred);
    c('direct').textContent = connected
      ? t(star ? (profile.starred ? 'starred' : 'doStar') : 'post', {user: profile.login})
      : t('connect');
    c('edit').disabled = c('disconnect').disabled = busy;
    c('feedback').disabled = c('support').disabled = busy || pending;
    c('web').classList.toggle('av-main-link', !profile.direct);
  }

  function change(next) {
    mode = next;
    status();
    render();
  }

  function open(next) {
    clearTimeout(promptTimer);
    change(next);
    if (!dlg.open) dlg.showModal();
    if (next === 'feedback') c('kind').focus();
  }

  function clearAuthorization() {
    clearTimeout(pollTimer);
    authorization = null;
    c('code').textContent = '';
    c('login').removeAttribute('href');
  }

  async function disconnect() {
    const repo = profile.repo;
    clearAuthorization();
    profile = {...profile, login: '', nonce: '', starred: false};
    status();
    render();
    if (repo && profile.direct) {
      const current = epoch;
      try { await api('/community/cancel', {repo}); }
      catch { if (current === epoch) status('reconnect'); }
    }
  }

  function poll(auth, wait) {
    clearTimeout(pollTimer);
    pollTimer = setTimeout(async () => {
      if (authorization !== auth || !dlg.open) return;
      try {
        const result = await api('/community/poll', {repo: profile.repo, nonce: auth.nonce});
        if (authorization !== auth || !dlg.open) return;
        if (result.wait) return poll(auth, result.wait);
        if (!result.login || !result.nonce || result.repo !== profile.repo) throw new Error();
        profile = result;
        clearAuthorization();
        render();
        status('connected', {user: profile.login});
      } catch {
        if (authorization !== auth) return;
        await disconnect();
        if (dlg.open && !authorization) status('reconnect');
      }
    }, Math.max(wait, 5) * 1000);
  }

  async function action(event) {
    if (!event.isTrusted || busy || authorization || !profile.direct || !dlg.open) return;
    const current = epoch;
    const repo = profile.repo;
    const op = profile.login ? (mode === 'support' ? 'star' : 'issue') : 'connect';
    if (op === 'issue' && (!draft || mode !== 'review')) return;
    busy = true;
    status('working');
    render();
    try {
      const payload = op === 'connect' ? {repo} : {
        repo, login: profile.login, nonce: profile.nonce, confirm: op,
        ...(op === 'issue' ? draft : {}),
      };
      const res = await api('/community/' + op, payload);
      if (epoch !== current || !dlg.open) {
        if (op === 'connect') api('/community/cancel', {repo}).catch(() => {});
        return;
      }
      if (op === 'connect') {
        authorization = res;
        poll(authorization, res.wait);
        status();
      } else if (op === 'star' && res.starred === true) {
        profile.starred = true;
        status('thanks');
      } else if (op === 'issue' && Number.isSafeInteger(res.number) && res.number > 0) {
        clearDraft();
        mode = 'feedback';
        status('sent', {number: res.number});
      } else throw new Error();
    } catch (err) {
      if (current !== epoch) return;
      if (err.message === 'private_content') status('sensitiveWarning');
      else if (op === 'issue') status('checkIssues');
      else status('reconnect');
      if (err.status === 409 || op === 'connect') {
        profile = {...profile, login: '', nonce: '', starred: false};
        if (op === 'connect') api('/community/cancel', {repo}).catch(() => {});
      }
    } finally {
      if (current === epoch) {
        busy = false;
        render();
      }
    }
  }

  function clearDraft() {
    draft = null;
    c('summary').value = c('body').value = '';
    c('review-title').textContent = c('review-body').textContent = '';
    c('kind').value = 'bug';
  }

  // Clipboard and web fallback receive exactly the same reviewed text, never logs or hidden fields.
  function review(e) {
    e.preventDefault();
    if (busy || !dlg.open || mode !== 'feedback') return;
    const kind = c('kind').value;
    const title = c('summary').value.trim();
    const body = c('body').value.trim();
    if (!['bug', 'idea', 'plugin'].includes(kind)) return;
    if (!title || !body) return status('incomplete');
    const privateText = /(?:\b(?:bearer\s+|sk-|gh[pousr]_|github_pat_|[\w.-]+@[\w.-]+\.\w+|1[3-9]\d{9}\b)|\b[a-z]:[\\/]|\/(?:home|Users|root)\/|(?:password|token|cookie|authorization|secret|api[_ -]?key)\s*[:=]|\b(?:10|127|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d+\.|-----BEGIN [A-Z ]*PRIVATE KEY)/i;
    if (privateText.test(title + '\n' + body)) return status('sensitiveWarning');
    draft = {kind, title, body};
    c('review-title').textContent = '[' + kind + '] ' + title;
    c('review-body').textContent = body;
    change('review');
    c('copy').focus();
  }

  function suppressInvite() {
    const state = window.avalonI18n.getCleanMode();
    return state.hideSponsors || state.cleanModeEnv;
  }

  async function enter(user, viaThread) {
    const current = ++epoch;
    show(c('about'), true);
    try {
      const cfg = await api('/community');
      if (current !== epoch) return;
      profile = cfg;
      window.avalonI18n.setCommunityRepo?.(cfg.repo);
      if (dlg.open) return render();
      // The home view selects the most recent thread and rewrites its URL during refresh.
      // Only an incoming deep link should suppress the invitation.
      if (!cfg.repo || cfg.starred || !user || viaThread || suppressInvite()) return;
      const invitationSlot = 'avalon.starInvite.v1.' + cfg.repo.toLowerCase();
      if (localStorage.getItem(invitationSlot)) return;
      promptTimer = setTimeout(() => {
        if (current !== epoch || document.hidden || document.querySelector('dialog[open]') ||
            document.activeElement?.matches('textarea,input,select,[contenteditable=true]') ||
            suppressInvite()) return;
        try {
          if (localStorage.getItem(invitationSlot)) return;
          localStorage.setItem(invitationSlot, 'shown');
        } catch { return; }
        open('support');
      }, 650);
    } catch { /* An unconfigured or older relay still supports local feedback drafts. */ }
  }

  c('nav').addEventListener('click', () => open('feedback'));
  c('about').addEventListener('click', () => {
    window.avalonI18n.closeAboutDialog();
    open('support');
  });
  c('support').addEventListener('click', () => change('support'));
  c('feedback').addEventListener('click', () => change('feedback'));
  c('kind').addEventListener('change', () => change('feedback'));
  c('edit').addEventListener('click', () => change('feedback'));
  c('form').addEventListener('submit', review);
  c('direct').addEventListener('click', action);
  c('disconnect').addEventListener('click', disconnect);
  c('skip').addEventListener('click', () => dlg.close());
  c('copy').addEventListener('click', async () => {
    if (!draft || mode !== 'review') return;
    try {
      await navigator.clipboard.writeText(c('review-title').textContent + '\n\n' + draft.body);
      status('copied');
    } catch {
      const range = document.createRange();
      range.selectNodeContents(dlg.querySelector('.av-readback'));
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      status('manual');
    }
  });
  dlg.addEventListener('click', e => {
    const link = e.target.closest('a[href]');
    if (link) window.avalonI18n.openExternalSafely(link.href, e);
  });
  dlg.addEventListener('close', () => {
    if (authorization) disconnect();
    status();
  });

  function setKind(kind) {
    if (!active) return;
    active.kind = kind;
    show(g('rule'), kind === 'correction');
    for (const id of ['context', 'correction']) pressed(g(id), id === kind);
    g('text').placeholder = gt(kind + 'Hint');
    g('submit').textContent = gt('send', {agent: active.label});
  }

  function draw(packet) {
    if (!active || packet.id !== active.id || packet.to_actor !== active.actor ||
        packet.thread_id !== active.thread) return;
    const ended = !['open', 'taken'].includes(packet.status) || packet.archived;
    active.ended = ended;
    show(g('form'), !ended);
    g('state').textContent = gt(ended ? 'ended' : packet.status);
    g('goal').textContent = packet.goal;
    const steps = (packet.next_steps || []).join(' · ');
    g('next').textContent = steps ? gt('next', {steps}) : '';
    show(g('next'), Boolean(steps));
    const notes = packet.guidance || [];
    const fingerprint = JSON.stringify(notes);
    if (active.fingerprint === fingerprint) return;
    active.fingerprint = fingerprint;
    g('notes').replaceChildren(...notes.map(n => {
      const row = document.createElement('article');
      const title = document.createElement('strong');
      const ack = document.createElement('span');
      title.textContent = gt(n.kind);
      ack.textContent = gt(n.acknowledged_at ? 'ack' : 'waiting');
      const text = document.createElement('p');
      text.textContent = n.text;
      row.append(title, ack, text);
      return row;
    }));
    g('notes').scrollTop = g('notes').scrollHeight;
    if (ended) g('status').textContent = gt('endedNote');
  }

  async function refreshGuidance() {
    if (!active || !run.open) return;
    const current = ++seq;
    const state = active;
    clearTimeout(refreshTimer);
    try {
      const packet = await api('/handoffs/' + encodeURIComponent(state.id));
      if (active === state && seq === current) draw(packet);
    } catch (err) {
      if (active !== state || seq !== current) return;
      if ([401, 403, 404].includes(err.status)) return run.close();
      g('status').textContent = gt('retry');
    } finally {
      if (active === state && seq === current && run.open && !state.ended) {
        refreshTimer = setTimeout(refreshGuidance, 12000);
      }
    }
  }

  const threadButton = node('thread-guidance');
  const picker = node('thread-guidance-picker');
  let linked, candidates = [];
  function chooseThread() {
    linked = candidates.find(a => a.id === picker.value) || null;
    show(threadButton, Boolean(linked));
    threadButton.textContent = linked ? gt('enterAgent', {agent: name(linked.actor)}) : '';
  }
  picker.addEventListener('change', chooseThread);

  function bindThread(data) {
    const msgs = data?.messages || [];
    const items = msgs.filter(m => m.details?.via === 'structured-handoff' && m.details.handoff_id);
    const closed = new Set(items.filter(m => m.details.action === 'finish').map(m => m.details.handoff_id));
    const activeItems = me?.is_owner ? items.filter(m => !m.details.action && m.target &&
      !closed.has(m.details.handoff_id)) : [];
    const next = activeItems.map(m => ({id: m.details.handoff_id, thread: data.id,
      actor: m.target, project: m.details.project}));
    if (JSON.stringify(next) === JSON.stringify(candidates)) return;
    const previous = candidates.length > 1 ? linked?.id : '';
    candidates = next;
    picker.replaceChildren(new Option(gt('choose'), ''), ...next.map(i =>
      new Option(i.project + ' · ' + name(i.actor) + ' · ' + i.id.slice(0, 8), i.id)));
    show(picker, next.length > 1);
    picker.value = next.length === 1 ? next[0].id : (previous || '');
    chooseThread();
  }

  threadButton.addEventListener('click', async () => {
    const before = linked, current = epoch;
    if (!before || !me?.is_owner || selected !== before.thread || threadButton.disabled) return;
    threadButton.disabled = true;
    try {
      const h = await api('/handoffs/' + encodeURIComponent(before.id));
      if (epoch !== current || !me?.is_owner || selected !== before.thread || linked?.id !== before.id) return;
      if (h.id !== before.id || h.thread_id !== before.thread || h.to_actor !== before.actor) {
        return notice(gt('retry'));
      }
      if (h.archived || !['open', 'taken'].includes(h.status)) return notice(gt('endedNote'));
      openGuidance(h, name(h.to_actor));
    } catch {
      if (epoch === current) notice(gt('retry'));
    } finally {
      threadButton.disabled = false;
    }
  });

  function openGuidance(h, label) {
    if (!me?.is_owner || !h.id || !h.to_actor || !h.thread_id || run.open) return;
    active = {id: h.id, actor: h.to_actor, label, thread: h.thread_id, ended: false};
    g('route').textContent = h.project + '  /  ' + name(h.from_actor) + ' → ' + label;
    g('text').value = g('status').textContent = '';
    setKind('context');
    draw(h);
    run.showModal();
    g('text').focus();
    refreshGuidance();
  }

  for (const id of ['context', 'correction']) {
    g(id).addEventListener('click', () => {
      setKind(id);
      g('text').focus();
    });
  }
  g('thread').addEventListener('click', () => {
    const id = active?.thread;
    run.close();
    if (id) openThread(id);
  });
  g('form').addEventListener('submit', async e => {
    e.preventDefault();
    const state = active;
    const text = g('text').value.trim();
    if (!text || !state || state.ended || state.sending || !run.open) return;
    const kind = state.kind;
    const serialized = JSON.stringify({text, kind});
    if (state.retry?.serialized !== serialized) {
      const key = crypto.randomUUID?.() || Array.from(crypto.getRandomValues(new Uint8Array(16)),
        b => b.toString(16).padStart(2, '0')).join('');
      state.retry = {serialized, key};
    }
    state.sending = true;
    g('submit').disabled = true;
    g('status').textContent = gt('sending');
    try {
      const res = await api('/handoffs/' + encodeURIComponent(state.id) + '/guidance',
                            {kind, text, key: state.retry.key});
      if (state !== active) return;
      if (res.to_actor !== state.actor || res.handoff_id !== state.id) throw new Error();
      state.retry = null;
      if (g('text').value.trim() === text) g('text').value = '';
      g('status').textContent = gt('sent');
      await refreshGuidance();
    } catch (err) {
      if (active === state) {
        g('status').textContent = err.status === 400 ? gt('privacyError') : gt('retry');
        if (err.status === 409) refreshGuidance();
      }
    } finally {
      state.sending = false;
      if (active === state) g('submit').disabled = false;
    }
  });
  for (const dialog of [dlg, run]) {
    dialog.querySelector('.av-close').addEventListener('click', () => dialog.close());
  }
  run.addEventListener('close', () => {
    clearTimeout(refreshTimer);
    active = null;
    ++seq;
    g('notes').replaceChildren();
    for (const key of ['goal', 'route', 'next', 'status']) g(key).textContent = '';
    g('text').value = '';
    g('submit').disabled = false;
  });
  window.avalonI18n.onChange(() => {
    if (picker.options.length) picker.options[0].textContent = gt('choose');
    if (linked) threadButton.textContent = gt('enterAgent', {agent: name(linked.actor)});
    if (dlg.open) render();
    if (active) {
      setKind(active.kind);
      active.fingerprint = '';
      refreshGuidance();
    }
  });
  window.avalonCommunity = Object.freeze({
    enter, bindThread, openGuidance, refreshGuidance,
    reset() {
      ++epoch;
      clearTimeout(promptTimer);
      clearAuthorization();
      profile = {};
      linked = null;
      candidates = [];
      picker.replaceChildren();
      show(picker, false);
      show(threadButton, false);
      threadButton.textContent = '';
      window.avalonI18n.setCommunityRepo?.('');
      busy = false;
      clearDraft();
      status();
      show(c('about'), false);
      if (dlg.open) dlg.close();
      if (run.open) run.close();
      render();
    },
  });
})();
