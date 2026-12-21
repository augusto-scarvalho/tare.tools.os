'use strict';

// A location is always relative to a host-configured workspace.
function folderRow(name, hint, enter, folder = true) {
  const button = element('button', '', 'entry');
  const label = element('span', '', 'entry-label');
  label.append(element('b', name));
  if (hint) label.append(element('small', hint));
  button.append(element('span', '', folder ? 'folder-icon' : 'file-icon'), label, element('span', '›', 'dim'));
  button.onclick = enter;
  return button;
}

function breadcrumb(bar, labels, go) {
  bar.replaceChildren();
  labels.forEach((label, i) => {
    if (i) bar.append(element('span', '›'));
    const button = element('button', label);
    button.onclick = () => go(i);
    bar.append(button);
  });
  bar.scrollLeft = bar.scrollWidth;
}

const picker = $('picker');
let base, parts, folderTicket = 0, saving = false;

function pickNotice(text = '') {
  $('folderHint').textContent = text;
}
async function choose(action, fields) {
  if (saving) return;
  const ticket = folderTicket;
  const relevant = () => picker.open && (action !== 'mkdir' || ticket === folderTicket);
  saving = true;
  try {
    const result = await api('action', {action, ...fields});
    if (!relevant()) return;
    if (action === 'mkdir') {
      browse(fields.base, [...fields.parts, fields.name]);
    } else {
      Object.assign(config, result);
      if (action === 'favorite') places();
      else {
        picker.close();
        if (result.selected !== project) openChat('', result.selected);
      }
    }
  } catch (error) {
    if (relevant()) pickNotice(error.message);
  } finally { saving = false; }
}
function places() {
  const pane = $('places');
  pane.replaceChildren();
  const seen = new Set();
  for (const [group, title] of [['favorites', 'Favorites'], ['recent', 'Recent'], ['exact', 'Projects']]) {
    const keys = config[group].filter(k => !seen.has(k));
    if (!keys.length) continue;
    pane.append(element('div', title, 'label'));
    for (const target of keys) {
      seen.add(target);
      const row = element('div', '', 'place');
      const button = folderRow(config.projects[target], config.locations[target],
        () => choose('open-project', {target}));
      if (target === project) button.setAttribute('aria-current', 'true');
      const enabled = !config.favorites.includes(target);
      const star = element('button', enabled ? '☆' : '★', enabled ? 'star' : 'star gold');
      star.title = (enabled ? 'Favorite ' : 'Unfavorite ') + config.projects[target];
      star.setAttribute('aria-label', star.title);
      star.onclick = () => choose('favorite', {target, enabled});
      row.append(button, star);
      pane.append(row);
    }
  }
}
function browse(next, path = []) {
  base = next;
  parts = path;
  $('folderUp').hidden = !base;
  picker.classList.toggle('inside', !!base);
  $('findFolder').value = '';
  $('makeFolder').hidden = true;
  $('newFolder').hidden = $('findFolder').hidden = !base;
  $('useFolder').disabled = true;
  breadcrumb($('crumbs'), ['Computer', ...(base ? [config.workspaces[base], ...parts] : [])],
    depth => browse(depth ? base : '', parts.slice(0, depth - 1)));
  folders();
}
async function folders() {
  const ticket = ++folderTicket;
  const list = $('folders');
  list.replaceChildren();
  pickNotice();
  if (!base) {
    for (const [key, name] of Object.entries(config.workspaces))
      list.append(folderRow(name, 'Browse folders', () => browse(key)));
    if (!list.childElementCount) pickNotice('This host shares individual projects only.');
    return;
  }
  const query = $('findFolder').value;
  pickNotice('Loading…');
  try {
    const result = await api('action', {action: 'folders', base, parts, query});
    if (ticket !== folderTicket) return;
    $('useFolder').disabled = !result.selectable;
    for (const item of result.entries) {
      list.append(folderRow(item.name, item.tags.join(' · '), () => browse(base, [...parts, item.name])));
    }
    pickNotice(result.limited ? 'Partial list. Filter to narrow the results.' :
      result.entries.length ? '' : query ? 'No matching folders.' : 'No subfolders here.');
  } catch (error) {
    if (ticket === folderTicket) pickNotice(error.message);
  }
}
$('project').onclick = () => {
  drawer(false);
  $('machine').textContent = config.host;
  picker.showModal();
  places();
  browse('');
};
$('pickClose').onclick = () => picker.close();
$('folderUp').onclick = () => browse(parts.length ? base : '', parts.slice(0, -1));
$('findFolder').oninput = folders;
$('useFolder').onclick = () => choose('open-project', {base, parts});
$('newFolder').onclick = () => {
  $('makeFolder').hidden = false;
  $('folderName').value = '';
  $('folderName').focus();
};
$('cancelFolder').onclick = () => { $('makeFolder').hidden = true; };
$('makeFolder').onsubmit = event => {
  event.preventDefault();
  choose('mkdir', {base, parts, name: $('folderName').value});
};

let nodeTicket = 0;
async function machines() {
  const ticket = ++nodeTicket;
  const currentHost = folderRow(config.host, 'This computer', () => $('computers').close());
  currentHost.setAttribute('aria-current', 'true');
  $('hosts').replaceChildren(currentHost);
  $('nodeHint').textContent = 'Checking Tailscale and web availability…';
  try {
    const rows = await api('nodes');
    if (ticket !== nodeTicket) return;
    const labels = {unknown: 'Outside this account or unavailable', unavailable: 'Online · TARE unavailable',
                    offline: 'Offline', ready: 'TARE ready · Open in new tab'};
    for (const row of rows) {
      const item = folderRow(row.name, [row.os, labels[row.status]].filter(Boolean).join(' · '),
        () => window.open(row.url, '_blank', 'noopener,noreferrer'));
      item.disabled = !row.url;
      item.classList.add(row.status);
      $('hosts').append(item);
    }
    $('nodeHint').textContent = rows.length ?
      'Each computer uses its own projects and history. Your draft stays in this tab.' :
      'To add another computer, start this host with --node and its Tailscale name.';
  } catch (error) {
    if (ticket === nodeTicket) $('nodeHint').textContent = error.message;
  }
}
$('machine').onclick = () => { $('computers').showModal(); machines(); };
$('refreshNodes').onclick = machines;
$('nodesClose').onclick = () => $('computers').close();
