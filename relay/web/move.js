'use strict';

(() => {
  const dialog = $('moveDialog'), host = $('moveHost'), target = $('moveProject');
  const confirm = $('moveConfirm'), hint = $('moveHint');
  let chatKey, revision, plan, requestNumber = 0, targetsNumber = 0;
  const witness = $('witness');
  let protecting = false;

  function update() {
    confirm.disabled = sending || !plan || !!plan.missing.length || !target.value || chatKey !== key() ||
      revision !== chat?.revision || !!live.id || !!chat?.moved || !!chat?.protection ||
      (protecting && !witness.value);
    if (target.value) $('moveLocation').textContent = target.selectedOptions[0].dataset.path;
  }

  function selectedFiles() {
    return [...$('moveChoices').querySelectorAll('input:checked')].map(box => box.value);
  }

  async function preview(initial) {
    const number = ++requestNumber;
    plan = null;
    update();
    hint.textContent = 'Checking this conversation and the working files…';
    try {
      const response = await api('action', {action: 'move-preview', id, revision, include: selectedFiles()});
      if (number !== requestNumber || chatKey !== key()) return;
      plan = response;
      const summary = $('moveSummary');
      const count = plan.files.length;
      summary.replaceChildren(element('b', count + (count === 1 ? ' file change' : ' file changes') + ' · ' + plan.base.slice(0, 8)));
      for (const file of plan.files) summary.append(element('div', file.kind + ' · ' + file.name, 'dim'));
      if (plan.excluded) summary.append(element('p', 'Protected or unsupported files left here · ' + plan.excluded));
      if (plan.attachments) summary.append(element('p', 'Attachments stay here. Reattach needed files on arrival.'));
      if (initial && plan.choices.length) {
        $('moveChoices').append(element('b', 'Include new files'));
        for (const row of plan.choices) {
          const label = element('label'), input = element('input');
          input.type = 'checkbox';
          input.value = row.name;
          input.onchange = () => preview(false);
          label.append(input, element('span', row.name + ' · ' + row.bytes.toLocaleString() + ' B'));
          $('moveChoices').append(label);
        }
      }
      const context = $('moveContext');
      context.replaceChildren();
      for (const row of plan.context.messages)
        context.append(element('b', row.role === 'user' ? 'You' : 'tare'), element('p', row.text));
      for (const check of plan.context.checks)
        context.append(element('div', check.name + ' · exit ' + (check.exit ?? 'unknown')));
      $('moveDetails').hidden = false;
      hint.textContent = plan.missing.length ? 'Include referenced files · ' + plan.missing.join(', ') : '';
    } catch (error) {
      if (number === requestNumber) hint.textContent = error.message;
    } finally { update(); }
  }

  async function projects() {
    const number = ++targetsNumber;
    witness.replaceChildren();
    for (const item of host.options)
      if (new URL('https://' + item.value).hostname !== new URL('https://' + host.value).hostname)
        witness.add(new Option(item.text, item.value));
    target.replaceChildren();
    update();
    $('moveLocation').textContent = 'Checking the other computer…';
    try {
      const result = await api('action', {action: 'move-targets', destination: host.value});
      if (number !== targetsNumber || chatKey !== key()) return;
      for (const [key, path] of Object.entries(result.locations)) {
        const option = new Option(path.split(/[\\/]/).slice(-2).join('/'), key);
        option.dataset.path = path;
        target.add(option);
      }
      if (!target.value) $('moveLocation').textContent = 'Open a project on the other computer first.';
      update();
      if (protecting && !witness.value) hint.textContent = 'Protection needs two other computers online.';
    } catch (error) {
      if (number === targetsNumber) $('moveLocation').textContent = error.message;
    }
  }

  async function show(protect) {
    drawer(false);
    if ($('prompt').value || $('upload').files.length || contextFiles.length) {
      message('Send or clear this tab’s draft first.');
      return;
    }
    chatKey = key();
    protecting = protect;
    $('moveTitle').textContent = protect ? 'Protect this chat' : 'Move this chat';
    confirm.textContent = protect ? 'Enable protection' : 'Move chat';
    $('witnessGroup').hidden = $('protectionTerms').hidden = !protect;
    $('moveTerms').hidden = protect;
    revision = chat.revision;
    host.replaceChildren();
    target.replaceChildren();
    $('moveLocation').textContent = 'Checking available computers…';
    $('moveSummary').replaceChildren();
    $('moveChoices').replaceChildren();
    $('moveDetails').open = false;
    $('moveDetails').hidden = true;
    dialog.showModal();
    preview(true);
    const number = ++targetsNumber;
    try {
      const nodes = await api('nodes');
      if (number !== targetsNumber) return;
      for (const row of nodes) if (row.url)
        host.add(new Option([row.name, row.os].filter(Boolean).join(' · '), new URL(row.url).host));
      if (host.value) await projects();
      else $('moveLocation').textContent = 'No other computer is ready. Check Computers in the project picker.';
    } catch (error) { $('moveLocation').textContent = error.message; }
  }
  $('moveChat').onclick = () => show(false);

  async function move(data) {
    if (sending) return;
    sending = true;
    controls();
    message();
    confirm.disabled = true;
    for (const item of dialog.querySelectorAll('input, select, button')) item.disabled = true;
    hint.textContent = data.action === 'protect' ? 'Verifying the first copy…' : 'Preparing the worktree and verifying files…';
    try {
      const result = await api('action', {action: 'move', id, ...data});
      if (result.url) location.assign(result.url);
      else { dialog.close(); await refresh(); }
    } catch (error) {
      dialog.close();
      await refresh();
      if (data.action) message(error.message);
      else if (error instanceof TypeError) {
        message(chat?.moved
          ? 'Connection interrupted. Use the button below to reopen this chat on ' + chat.moved.to.split('.')[0] + '.'
          : 'Connection interrupted. Reopen the chat and check where to continue before retrying the move.');
      } else message(error.message);
    } finally {
      sending = false;
      controls();
      for (const item of dialog.querySelectorAll('input, select, button')) item.disabled = false;
      update();
    }
  }

  $('openMoved').onclick = () => move({destination: chat.moved.to, target: chat.moved.target});
  $('protectChat').onclick = () => {
    const policy = chat?.protection;
    if (!policy) return show(true);
    if (policy.opened) {
      const {project, id} = policy.opened;
      window.open('https://' + policy.to + '/#chat=' + project + '/' + id, '_blank', 'noopener,noreferrer');
    } else if (window.confirm('Stop protection and retire the unused copy on ' + policy.to.split('.')[0] + '?')) {
      drawer(false);
      move({action: 'unprotect', pair: policy.pair, revision: chat.revision});
    }
  };
  confirm.onclick = () => {
    update();
    if (!confirm.disabled) move({revision, destination: host.value, target: target.value,
      ...(protecting ? {action:'protect', witness:witness.value} : {}),
      include: selectedFiles(), fingerprint: plan.fingerprint});
    else hint.textContent = 'The conversation changed. Reopen this dialog to review it.';
  };
  host.onchange = projects;
  target.onchange = update;
  dialog.oncancel = event => { if (sending) event.preventDefault(); };
  $('moveClose').onclick = $('moveCancel').onclick = () => dialog.close();

  const stamp = policy => policy.time ? new Date(policy.time).toLocaleString() : 'No confirmed copy';
  const status = {
    'setting-up':'Copy unconfirmed · Stop protection to retry',
    ready:'Last copy', busy:'Turn unconfirmed · Recovery paused',
    blocked:'Recovery paused · Check the witness and the clean Git checkout',
    claimed:'Restoring · Original locked', opened:'Recovered · Original locked'
  };
  window.protectionControls = connected => {
    const policy = chat?.protection, button = $('protectChat');
    button.hidden = !chat?.session || !!chat?.moved;
    button.disabled = !connected || !!live.id || (!policy && (chat?.terminalDraft || chat?.pending)) ||
      policy?.phase === 'claimed';
    button.textContent = policy?.opened ? 'Continue on ' + policy.to.split('.')[0] :
      policy ? 'Stop protection' : 'Protect this chat';
    $('coverage').hidden = !policy;
    if (policy) $('coverage').textContent = status[policy.phase] + ' · ' + policy.to.split('.')[0] +
      ' · ' + stamp(policy) + (policy.omitted ? ' · ' + policy.omitted + ' files excluded' : '');
  };

  const copies = $('recoveryDialog');
  const wanted = /^#standby=([0-9a-f]{32})$/.exec(location.hash)?.[1];
  let follow = !!wanted, timer;
  function openCopy(row) {
    const saved = row.opened;
    if (!saved || !/^p[0-9a-f]{32}$/.test(saved.project) || !/^[0-9a-f]{32}$/.test(saved.id)) return;
    const url = '/#chat=' + saved.project + '/' + saved.id;
    if (follow && !sending && !retry && !$('prompt').value && !$('upload').files.length && !contextFiles.length)
      location.replace(url);
    else window.open(url, '_blank', 'noopener,noreferrer');
  }
  async function findCopies(initial = false) {
    clearTimeout(timer);
    try {
      const rows = await api('recoveries');
      $('copies').hidden = !rows.length;
      if (!rows.length) { if (copies.open) copies.close(); return; }
      if (initial && location.search === '?alternate=1' && !copies.open) copies.showModal();
      const list = $('recoveryList');
      list.replaceChildren();
      for (const row of rows.sort((a,b) => Number(b.pair === wanted) - Number(a.pair === wanted))) {
        if (!row.sender) { list.append(element('p','Unreadable recovery copy')); continue; }
        const label = row.phase === 'ready' ? 'Standby · Waiting for confirmed outage' : status[row.phase];
        list.append(element('b',row.sender.split('.')[0] + ' · ' + stamp(row)),
          element('p', label + (row.omitted ? ' · ' + row.omitted + ' files excluded' : ''),'dim'));
        if (row.opened) {
          const open = element('button','Open recovered chat','primary');
          open.onclick = () => openCopy(row);
          list.append(open);
          if (follow && copies.open && row.pair === wanted) { openCopy(row); follow = false; }
        }
      }
    } catch { if (copies.open) $('recoveryList').textContent = 'Could not check recovery. Reconnecting…'; }
    if (copies.open) timer = setTimeout(findCopies, 4000);
  }
  copies.onclose = () => { follow = false; clearTimeout(timer); };
  $('closeCopies').onclick = () => copies.close();
  window.refreshCopies = () => findCopies();
  $('copies').onclick = () => { drawer(false); copies.showModal(); findCopies(); };
  findCopies(true);
})();
