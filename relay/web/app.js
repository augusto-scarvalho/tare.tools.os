'use strict';
const $ = id => document.getElementById(id);
function element(tag, text = '', style = '') {
  const item = document.createElement(tag);
  item.textContent = text || '';
  item.className = style;
  return item;
}
let config, project, id = '', chat, events, live = {}, rows = [], online = false;
let sending = false, generation = 0, notified = '', retry, notify = false;
let watchTimer;
let discoveryNumber = 0;
const drafts = new Map();
let contextFiles = [];
const key = () => project + '/' + id;
const current = () => id && id === live.id;
const uuid = () => crypto.randomUUID().replaceAll('-', '');

function message(text = '') {
  $('notice').textContent = text;
  $('notice').hidden = !text;
}
async function api(path, data) {
  const lookup = !data && path === 'nodes' ? ++discoveryNumber : 0;
  const response = await fetch('/' + path, data ? {
    method: 'POST', headers: {'Content-Type': 'application/json', 'X-Tare-Token': config.token},
    body: JSON.stringify({project, ...data})
  } : lookup ? {redirect:'error', cache:'no-store'} : {});
  if (response.status === 403) throw Error('Access expired. Reload from your own Tailscale device.');
  if (response.status === 413) throw Error('Attachments are too large.');
  const result = await response.json().catch(() => null);
  if (!response.ok || !result) throw Error(result?.error || 'Request failed. Refresh the conversation.');
  if (lookup) {
    // Share the exact list checked by the picker and protection dialog with the service worker.
    // Never store the directory response, tokens, paths or drafts.
    try {
      const origins = result.filter(row => row.status === 'ready' && row.url).map(row => new URL(row.url).origin);
      const store = await caches.open('tare-access');
      if (lookup === discoveryNumber)
        await store.put('/alternate-origins', new Response(JSON.stringify(origins)));
    } catch { /* A browser without writable storage can still use the picker. */ }
  }
  return result;
}
function drawer(open) {
  document.body.classList.toggle('open', open);
  $('menu').setAttribute('aria-expanded', String(open));
}
function controls() {
  const connected = online && !!chat && !sending;
  const elsewhere = chat?.continuity === 'BUSY';
  const moved = chat?.moved;
  const protectedElsewhere = ['claimed','opened'].includes(chat?.protection?.phase);
  const busy = !!live.id || chat?.pending || chat?.terminalDraft || !!moved ||
    !!(chat?.protection && chat.protection.phase !== 'ready');
  $('moveChat').hidden = !chat?.session || !!moved || !!chat?.protection;
  $('moveChat').disabled = !connected || !!busy;
  $('openMoved').hidden = !moved;
  $('openMoved').disabled = !connected;
  if (moved) $('openMoved').textContent = 'Continue on ' + moved.to.split('.')[0] + ' →';
  $('compose').hidden = !!moved && !$('prompt').value && !$('upload').files.length && !contextFiles.length;
  const locked = !!chat?.session || !!busy;
  $('status').textContent = (config?.projects[project] || '') + ' · ' +
    (!online ? 'Reconnecting…' : current() ? live.question ? 'Needs a decision' : 'Running'
      : elsewhere ? 'Running on host' : chat?.pending ? 'Unconfirmed' : chat?.status || 'Ready');
  $('link').textContent = online ? 'Connected' : 'Reconnecting';
  $('link').className = online ? 'online' : 'offline';
  window.hostAccess?.(online);
  window.protectionControls?.(connected);
  $('hint').textContent = !online ? 'Waiting for the host. Your draft stays here.' :
    sending && $('upload').files.length ? 'Preparing attachments on the host…' :
    current() ? 'You can close this page. Work continues on the host.' :
    moved ? 'Moved · Read-only on this computer' :
    live.id ? 'Another conversation is running in this project.' :
    elsewhere ? 'Another process is working. The reply will appear here.' :
    chat?.pending ? 'No confirmed result. Check the last turn in the terminal.' :
    chat?.terminalDraft ? 'Finish the saved draft in the terminal before sending.' :
    chat?.continuity === 'RECOVERED' ? 'Recovered the saved reply without repeating the turn.' :
    chat?.session ? 'Using saved session settings' : 'Uses this project’s permissions on the host';
  $('model').hidden = $('effort').hidden = locked;
  $('model').disabled = $('effort').disabled = sending;
  $('review').hidden = !chat?.session || !!busy;
  $('resume').hidden = !chat?.session || !!busy;
  $('resume').disabled = !connected || !!$('prompt').value || !!$('upload').files.length || !!contextFiles.length;
  $('openFiles').disabled = !project || sending;
  $('stop').hidden = !current();
  $('stop').disabled = !connected;
  $('send').hidden = !!current();
  $('send').disabled = !connected || !!busy || !$('prompt').value.trim();
  $('prompt').readOnly = sending || !!moved || protectedElsewhere;
  $('project').disabled = $('attach').disabled = sending || !config;
  $('pending').hidden = !live.id || !!current();
  $('pending').textContent = live.question ? 'Decision needed · Open conversation' : 'Work in progress · View';
}
function drawList() {
  $('list').replaceChildren();
  for (const row of rows) {
    const item = element('button');
    const time = new Date(row.updated_at).toLocaleString([], {dateStyle: 'short', timeStyle: 'short'});
    item.append(element('b', row.title), element('small', live.id === row.id ? '● Running' : time));
    item.setAttribute('aria-current', String(row.id === id));
    item.onclick = () => openChat(row.id);
    $('list').append(item);
  }
  if (!rows.length) $('list').append(element('small', 'No saved chats yet.'));
  $('title').textContent = rows.find(r => r.id === id)?.title || (id ? 'Conversation' : 'New conversation');
}
function decision(question) {
  const box = element('section', '', 'review');
  const {objective, id: questionId, kind, can_allow, ...details} = question;
  const invocation = live.invocation;
  box.append(element('small', 'DECISION · ' + (kind || 'plan'), 'gold'), element('h2', objective));
  if (details.plan) {
    box.append(element('pre', details.plan, 'file'));
    delete details.plan;
  }
  for (const [key, value] of Object.entries(details)) {
    if (!value || !Object.keys(value).length) continue;
    const title = key === 'paths' ? 'Files' : key.replaceAll('_', ' ');
    const content = ['paths', 'tests'].includes(key) && Array.isArray(value) ? value.join('\n')
      : typeof value === 'string' ? value : JSON.stringify(value, null, 2);
    box.append(element('div', title, 'label'), element('pre', content, 'file'));
  }
  const buttons = element('div', '', 'row');
  for (const choice of can_allow ? ['deny', 'once'] : ['deny']) {
    const b = element('button', choice === 'once' ? 'Allow once' : 'Deny', choice === 'once' ? 'primary' : 'outline');
    b.onclick = () => control({action: 'answer', id, invocation, question: questionId, choice});
    buttons.append(b);
  }
  if (!can_allow) box.append(element('p', 'Remote approval is disabled for this action. Decline here or stop the turn.'));
  box.append(buttons);
  return box;
}
function render(force = false) {
  const panel = $('scroll'), stream = $('stream');
  const follow = force || panel.scrollHeight - panel.clientHeight - panel.scrollTop < 80;
  const history = current() ? live.messages : chat?.messages;
  const items = [];
  if (chat && !id) {
    const intro = element('div');
    intro.id = 'intro';
    intro.append(document.querySelector('.brand svg').cloneNode(true),
      element('h1', 'What are we working on?'),
      element('p', 'Start a task in ' + config.projects[project] + ' or open a conversation from the terminal.'));
    items.push(intro);
  }
  for (const row of history || []) {
    if (row.kind === 'tool-activity') {
      const action = row.operation === 'agent_run' ? ['Model'] : [row.operation, row.target];
      items.push(element('div', [...action, row.state].filter(Boolean).join(' · '), 'event'));
    } else if (row.kind === 'user') {
      items.push(element('div', row.text, 'message mine'));
    } else {
      const previous = stream.children[items.length];
      if (previous?.replyKey === key() && previous.replyText === row.text && previous.replyNotice === row.notice) {
        items.push(previous);
      } else {
        const block = element('div', '', 'message');
        Object.assign(block, {replyKey: key(), replyText: row.text, replyNotice: row.notice});
        block.append(element('b', 'tare'));
        renderReply(block, row.text || '', config.locations[project], project);
        if (row.notice) block.append(element('p', row.notice, 'dim'));
        items.push(block);
      }
    }
  }
  if (current()) {
    if (live.preview) items.push(element('div', live.preview, 'message'));
    items.push(live.question ? decision(live.question) : element('div', 'Working…', 'event green'));
  }
  // Reattaching a playing element resets native controls and playback on every event.
  items.forEach((item, index) => {
    const prior = stream.children[index];
    if (!prior) stream.append(item);
    else if (prior !== item) prior.replaceWith(item);
  });
  while (stream.children.length > items.length) stream.lastElementChild.remove();
  if (follow) panel.scrollTop = panel.scrollHeight;
  controls();
}
async function refresh(force = false, watch = 0) {
  clearTimeout(watchTimer);
  const ticket = ++generation;
  try {
    const [listing, saved] = await Promise.all([
      watch ? {rows} : api('list?project=' + project),
      id ? api('chat?project=' + project + '&id=' + id) : {revision: 0}
    ]);
    if (ticket !== generation) return;
    rows = listing.rows;
    chat = saved;
    drawList();
    render(force);
  } catch (error) {
    if (ticket === generation) message(error.message);
  } finally {
    // A writer can exit before saving a final checkpoint. Recheck its receipts
    // even when the conversation file has not changed.
    if (ticket === generation && chat?.pending && !current() &&
        (chat.continuity === 'BUSY' || watch < 3)) {
      watchTimer = setTimeout(() => {
        if (!document.hidden && online && !current()) refresh(false, watch + 1);
      }, 2000);
    }
  }
}
function openChat(next, nextProject = project) {
  if (sending) return;
  $('imageView').close();
  drawer(false);
  drafts.set(key(), [$('prompt').value, $('upload').files, retry, contextFiles]);
  const changed = project !== nextProject;
  const subscribe = changed || id !== next;
  project = nextProject;
  $('projectName').textContent = config.projects[project];
  $('project').title = config.locations[project];
  id = next;
  sessionStorage.setItem('selection', key());
  const [text, files, pending, selected] = drafts.get(key()) || [''];
  contextFiles = selected || [];
  $('prompt').value = text;
  $('upload').value = '';
  if (files?.length) $('upload').files = files;
  retry = pending;
  message();
  chat = null;
  if (changed) {
    live = {};
    rows = [];
  }
  if (subscribe) connect();
  drawList();
  showFiles();
  render();
  refresh(true);
}
function connect() {
  events?.close();
  online = false;
  const source = events = new EventSource('/events?project=' + project + (id ? '&id=' + id : ''));
  source.addEventListener('checkpoint', () => {
    if (source === events && !document.hidden && !current()) refresh();
  });
  source.onerror = () => {
    if (source !== events) return;
    online = false;
    controls();
    if (source.readyState === EventSource.CLOSED) setTimeout(() => {
      if (source === events) connect();
    }, 4000);
  };
  source.onmessage = event => {
    if (source !== events) return;
    const prior = live.id;
    const reconnect = !online;
    live = JSON.parse(event.data);
    online = true;
    if (live.question && live.question.id !== notified && notify) {
      notified = live.question.id;
      navigator.serviceWorker.ready.then(reg => reg.showNotification('tare', {
        body: 'A decision is waiting for you.', tag: 'tare', icon: '/icon.svg'
      }));
    }
    if (reconnect || prior !== live.id || !live.id) refresh();
    render();
  };
}
async function control(data) {
  if (sending) return;
  sending = true;
  controls();
  message();
  try { await api('action', data); }
  catch (error) { message(error.message); }
  finally { sending = false; controls(); }
}
function showFiles() {
  const input = $('upload');
  $('files').replaceChildren();
  for (const path of contextFiles) {
    const chip = element('button', path.at(-1) + ' ×', 'chip');
    chip.type = 'button';
    chip.title = 'Remove ' + path.join('/');
    chip.onclick = () => {
      if (sending) return;
      contextFiles = contextFiles.filter(item => item !== path);
      retry = null;
      showFiles();
    };
    $('files').append(chip);
  }
  if (input.files.length) {
    const clear = element('button', 'Remove');
    clear.type = 'button';
    clear.onclick = () => { input.value = ''; retry = null; showFiles(); };
    $('files').append(document.createTextNode(Array.from(input.files, f => f.name).join(', ')), clear);
  }
  controls();
}
function attachment(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(Error('Cannot read attachment.'));
    reader.onload = () => resolve({name: file.name, data: reader.result.split(',')[1]});
    reader.readAsDataURL(file);
  });
}
async function send(action) {
  if (!online || sending || !chat || live.id || chat.pending || chat.terminalDraft || chat.moved ||
      (chat.protection && chat.protection.phase !== 'ready')) return;
  sending = true;
  controls();
  message();
  try {
    const files = [...$('upload').files];
    if (files.length > 8 || files.reduce((n, f) => n + f.size, 0) > 8 * 1024 * 1024)
      throw Error('Select up to eight files totaling 8 MiB.');
    retry ||= {action, request: uuid(), id, revision: chat.revision, prompt: $('prompt').value, context: contextFiles,
      files: await Promise.all(files.map(attachment)), model: $('model').value, effort: $('effort').value};
    const result = await api('action', retry);
    retry = null;
    $('prompt').value = $('upload').value = '';
    contextFiles = [];
    drafts.delete(key());
    sending = false;
    openChat(result.id);
  } catch (error) {
    message(error.message);
  } finally {
    sending = false;
    controls();
  }
}
function reasoning() {
  retry = null;
  $('effort').replaceChildren(new Option('Default', 'default'));
  for (const level of config.models.find(m => m.id === $('model').value)?.efforts || [])
    $('effort').add(new Option(level, level));
}
$('review').onclick = async () => {
  const active = key();
  try {
    const result = await api('review?project=' + project + '&id=' + id);
    if (active !== key()) return;
    $('checks').textContent = result.checks || 'No recorded checks.';
    $('diff').replaceChildren();
    for (const line of (result.patch || 'No file edits recorded.').split('\n')) {
      const tag = line.startsWith('+') ? 'ins' : line.startsWith('-') ? 'del' : 'div';
      $('diff').append(element(tag, line || ' '));
    }
    $('evidence').showModal();
  } catch (error) { message(error.message); }
};
$('closeReview').onclick = () => $('evidence').close();
$('notify').hidden = !('Notification' in window && 'serviceWorker' in navigator);
$('notify').onclick = async () => {
  notify = !notify && await Notification.requestPermission() === 'granted';
  $('notify').classList.toggle('green', notify);
  $('notify').title = notify ? 'Disable notifications' : 'Enable notifications';
  drawer(false);
  message(notify ? 'Notifications enabled while this page is connected.' : 'Notifications off.');
};
$('prompt').oninput = () => { retry = null; controls(); };
$('model').onchange = reasoning;
$('effort').onchange = () => { retry = null; };
$('attach').onclick = () => $('upload').click();
$('closeImage').onclick = () => $('imageView').close();
$('imageView').onclose = () => $('largeImage').removeAttribute('src');
$('upload').onchange = () => { retry = null; showFiles(); };
$('compose').onsubmit = event => { event.preventDefault(); send('send'); };
$('resume').onclick = () => send('resume');
$('stop').onclick = () => control({action: 'stop', id, invocation: live.invocation});
$('fresh').onclick = () => openChat('');
$('pending').onclick = () => openChat(live.id);
$('menu').onclick = () => { drawer(true); window.refreshCopies?.(); };
$('close').onclick = $('shade').onclick = () => drawer(false);
document.onkeydown = event => { if (event.key === 'Escape') drawer(false); };
document.onvisibilitychange = () => { if (config && !document.hidden) refresh(); };

async function init() {
  config = await api('bootstrap');
  $('host').textContent = config.host;
  $('model').add(new Option('Host default', ''));
  for (const model of config.models) $('model').add(new Option(model.label, model.id));
  reasoning();
  const link = /^#chat=(p[0-9a-f]{32}\/[0-9a-f]{32})$/.exec(location.hash);
  const [saved, selected] = (link?.[1] || sessionStorage.getItem('selection') || '').split('/');
  if (link) history.replaceState(null, '', location.pathname);
  const known = Object.hasOwn(config.projects, saved);
  openChat(known && /^[a-f0-9]{32}$/.test(selected) ? selected : '', known ? saved : config.exact[0]);
  if ('serviceWorker' in navigator) {
    await navigator.serviceWorker.register('/sw.js');
    await navigator.serviceWorker.ready;
    api('nodes').catch(() => {}); // The picker and protection dialog refresh this same list.
  }
}
init().catch(error => message(error.message));
