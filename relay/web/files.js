'use strict';

const fileBrowser = $('browser');
const narrow = matchMedia('(max-width: 760px)');
let treePath = [], changedOnly, selection, treeGeneration = 0, viewGeneration = 0;

function resetView() {
  viewGeneration++;
  selection = null;
  fileBrowser.classList.remove('viewing');
  $('backFiles').hidden = $('fileTools').hidden = $('fileText').hidden = true;
  $('fileEmpty').hidden = false;
  $('fileText').replaceChildren();
  markSelection();
}

function markSelection() {
  const count = contextFiles.length;
  $('selectedCount').textContent = count ? count + ' of 16 paths in this draft' : 'Add a file as a project reference';
  if (!selection) return;
  const name = selection.parts.join('/');
  const included = contextFiles.some(path => path.join('/') === name);
  $('useFile').textContent = included ? 'Remove' : 'Add to chat';
  $('useFile').disabled = !included && count >= 16;
  for (const button of $('branches').querySelectorAll('button[data-file]'))
    button.setAttribute('aria-current', String(button.dataset.file === name));
}
async function preview(item, diff) {
  const ticket = ++viewGeneration;
  selection = item;
  fileBrowser.classList.add('viewing');
  $('backFiles').hidden = $('fileTools').hidden = $('fileText').hidden = false;
  $('fileEmpty').hidden = true;
  $('filename').textContent = item.parts.join('/');
  $('asText').disabled = $('useFile').hidden = item.mark === 'D';
  $('asText').setAttribute('aria-pressed', !diff);
  $('asDiff').setAttribute('aria-pressed', diff);
  const code = $('fileText');
  code.textContent = 'Loading…';
  markSelection();
  $('useFile').disabled = true;
  try {
    const result = await api('action', {action: diff ? 'diff' : 'preview', parts: item.parts});
    if (ticket !== viewGeneration) return;
    if (diff) {
      const fragment = document.createDocumentFragment();
      for (const line of result.text.split('\n')) {
        const tag = line.startsWith('+') ? 'ins' : line.startsWith('-') ? 'del' : 'div';
        fragment.append(element(tag, line || ' '));
      }
      code.replaceChildren(fragment);
    } else code.textContent = result.text || 'Empty file.';
    code.scrollTop = code.scrollLeft = 0;
    markSelection();
  } catch (error) {
    if (ticket === viewGeneration) code.textContent = error.message;
  }
}
function renderRows(container, items, path, ticket) {
  container.replaceChildren();
  for (const item of items) {
    const location = item.parts || [...path, item.name];
    const label = {U: 'Untracked', M: 'Modified', A: 'Added', D: 'Deleted', '!': 'Conflict'}[item.mark];
    const hint = item.lines ? label + '  +' + item.lines[0] + ' −' + item.lines[1] : label;
    const branch = element('div', '', 'branch');
    const button = folderRow(item.name, hint, async () => {
      if (!item.folder) return preview({...item, parts: location}, changedOnly);
      if (changedOnly || narrow.matches) return loadTree(false, location);
      if (branch.childElementCount) {
        branch.hidden = !branch.hidden;
        button.setAttribute('aria-expanded', !branch.hidden);
        return;
      }
      button.disabled = true;
      try {
        const next = await api('action', {action: 'tree', parts: location});
        if (ticket !== treeGeneration) return;
        button.setAttribute('aria-expanded', 'true');
        renderRows(branch, next.entries, location, ticket);
        if (!next.entries.length) branch.append(element('small', 'Empty folder'));
        if (next.limited) branch.append(element('small', 'Partial list. Open the folder to filter.'));
        const focus = element('button', 'Open this folder', 'focus-folder');
        focus.onclick = () => loadTree(false, location);
        branch.prepend(focus);
      } catch (error) {
        if (ticket === treeGeneration) $('treeHint').textContent = error.message;
      } finally { button.disabled = false; }
    }, item.folder);
    button.title = location.join('/');
    if (!item.folder) button.dataset.file = location.join('/');
    else if (!narrow.matches && !changedOnly) button.setAttribute('aria-expanded', 'false');
    container.append(button);
    if (item.folder) container.append(branch);
  }
}

async function loadTree(changes, path = [], query = '') {
  const ticket = ++treeGeneration;
  resetView();
  treePath = path;
  changedOnly = changes;
  $('filterFiles').value = query;
  $('filePath').hidden = changes;
  $('filesUp').hidden = !path.length;
  $('byFolder').setAttribute('aria-pressed', !changes);
  $('byChange').setAttribute('aria-pressed', changes);
  breadcrumb($('fileCrumbs'), [config.projects[project], ...treePath],
    depth => loadTree(false, path.slice(0, depth)));
  const list = $('branches');
  list.replaceChildren();
  $('treeHint').textContent = 'Loading…';
  try {
    const result = await api('action', {action: changes ? 'changes' : 'tree', parts: path, query});
    if (ticket !== treeGeneration) return;
    const entries = changes ? result.entries.filter(r => r.name.toLowerCase().includes(query.toLowerCase()))
                            : result.entries;
    renderRows(list, entries, path, ticket);
    $('treeHint').textContent = result.git === false ? 'This folder is outside Git.' :
      result.limited ? 'Partial list. Narrow the filter.' : entries.length ? '' :
      query ? 'No matches.' : changes ? 'No visible Git changes.' : 'No visible files.';
  } catch (error) {
    if (ticket === treeGeneration) $('treeHint').textContent = error.message;
  }
}
$('openFiles').onclick = () => {
  fileBrowser.showModal();
  $('fileTitle').textContent = config.projects[project];
  loadTree(false);
};
fileBrowser.onclose = () => { treeGeneration++; resetView(); $('branches').replaceChildren(); };
$('fileClose').onclick = $('filesDone').onclick = () => fileBrowser.close();
$('byFolder').onclick = () => loadTree(false);
$('byChange').onclick = () => loadTree(true);
$('filesUp').onclick = () => loadTree(false, treePath.slice(0, -1));
$('refreshFiles').onclick = () => loadTree(changedOnly, treePath, $('filterFiles').value);
$('filterFiles').oninput = () => loadTree(changedOnly, treePath, $('filterFiles').value);
$('asText').onclick = () => preview(selection, false);
$('asDiff').onclick = () => preview(selection, true);
$('backFiles').onclick = resetView;
$('useFile').onclick = () => {
  const i = contextFiles.findIndex(path => path.join('/') === selection.parts.join('/'));
  if (i >= 0) contextFiles.splice(i, 1);
  else if (contextFiles.length < 16) contextFiles.push(selection.parts);
  retry = null;
  markSelection();
  showFiles();
};
