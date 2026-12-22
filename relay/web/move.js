'use strict';

(() => {
  const dialog = $('moveDialog'), host = $('moveHost'), target = $('moveProject');
  const confirm = $('moveConfirm'), hint = $('moveHint');
  let chatKey, revision, plan, requestNumber = 0, targetsNumber = 0;

  function update() {
    confirm.disabled = sending || !plan || !!plan.missing.length || !target.value || chatKey !== key() ||
      revision !== chat?.revision || !!live.id || !!chat?.moved;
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
    } catch (error) {
      if (number === targetsNumber) $('moveLocation').textContent = error.message;
    }
  }

  $('moveChat').onclick = async () => {
    drawer(false);
    if ($('prompt').value || $('upload').files.length || contextFiles.length) {
      message('Send or clear this tab’s draft before moving the chat.');
      return;
    }
    chatKey = key();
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
        host.add(new Option(row.name + ' · ' + row.os, new URL(row.url).host));
      if (host.value) await projects();
      else $('moveLocation').textContent = 'No other computer is ready. Check Computers in the project picker.';
    } catch (error) { $('moveLocation').textContent = error.message; }
  };

  async function move(data) {
    if (sending) return;
    sending = true;
    controls();
    message();
    confirm.disabled = true;
    for (const item of dialog.querySelectorAll('input, select, button')) item.disabled = true;
    hint.textContent = 'Preparing the worktree and verifying files…';
    try {
      const result = await api('action', {action: 'move', id, ...data});
      location.assign(result.url);
    } catch (error) {
      dialog.close();
      await refresh();
      if (error instanceof TypeError) {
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
  confirm.onclick = () => {
    update();
    if (!confirm.disabled) move({revision, destination: host.value, target: target.value,
      include: selectedFiles(), fingerprint: plan.fingerprint});
    else hint.textContent = 'The conversation changed. Reopen Move to review it.';
  };
  host.onchange = projects;
  target.onchange = update;
  dialog.oncancel = event => { if (sending) event.preventDefault(); };
  $('moveClose').onclick = $('moveCancel').onclick = () => dialog.close();
})();
