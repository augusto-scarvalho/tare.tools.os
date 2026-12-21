'use strict';

function projectMediaPath(value, root) {
  let path = value.replaceAll('\\', '/');
  const prefix = root.replaceAll('\\', '/') + '/';
  const windows = /^[A-Za-z]:\//.test(prefix);
  if (windows ? path.toLowerCase().startsWith(prefix.toLowerCase()) : path.startsWith(prefix))
    path = path.slice(prefix.length);
  if (path.startsWith('./')) path = path.slice(2);
  if (!path || path.length > 2048 || /[:?#<>\x00-\x1f]/.test(path) ||
      path.split('/').some(p => !p || p === '.' || p === '..')) return null;
  const ext = path.split('.').pop().toLowerCase();
  if (!path.includes('.')) return null;
  if (['png','jpg','jpeg','webp','gif'].includes(ext)) return {path, type: 'image'};
  if (['mp4','m4v','mov','webm'].includes(ext)) return {path, type: 'video'};
  if (['wav','mp3','m4a','ogg','oga','opus','flac'].includes(ext)) return {path, type: 'audio'};
  return null;
}

function mediaCard({path, type}, project) {
  const card = element('figure', '', 'media-card ' + type);
  const label = path.split('/').at(-1);
  const caption = element('figcaption', label);
  caption.title = path;
  const src = '/media?' + new URLSearchParams({project, path});
  const player = element(type === 'image' ? 'img' : type);
  let open;
  if (type === 'image') {
    player.alt = label;
    player.loading = 'lazy';
    player.decoding = 'async';
    open = () => {
      $('imageName').textContent = label;
      $('largeImage').alt = label;
      $('largeImage').src = src;
      $('imageView').showModal();
    };
    const zoom = element('button', '', 'zoom');
    zoom.setAttribute('aria-label', 'Enlarge ' + label);
    zoom.onclick = open;
    zoom.append(player);
    card.append(zoom);
  } else {
    player.controls = true;
    player.preload = 'metadata';
    player.playsInline = true;
    player.setAttribute('aria-label', label);
    open = () => {
      player.scrollIntoView({block: 'nearest'});
      player.focus({preventScroll: true});
      if (player.paused) player.play().catch(() => {});
      else player.pause();
    };
    card.append(player);
  }
  const control = card.firstElementChild;
  const retry = element('button', 'Preview unavailable · Retry', 'media-retry');
  retry.setAttribute('aria-label', 'Retry preview of ' + label);
  retry.hidden = true;
  card.append(retry, caption);
  player.onerror = () => {
    const focused = document.activeElement === control;
    control.hidden = true;
    retry.hidden = false;
    if (focused) retry.focus({preventScroll: true});
  };
  // Replies survive chat refreshes. Reload only this file, and only on user request.
  const reload = () => {
    const focused = document.activeElement === retry;
    retry.hidden = true;
    control.hidden = false;
    player.src = src;
    if (focused) control.focus({preventScroll: true});
  };
  retry.onclick = reload;
  player.src = src;
  return {card, open: () => retry.hidden ? open() : reload()};
}

function renderReply(block, text, root, project) {
  // Recognize file references, never interpret a reply as HTML or fetch an external URL.
  const tokens = /!?\[[^\]\n]{0,256}\]\(([^()\r\n]{1,2048})\)|`([^`\r\n]{1,2048})`|"([^"\r\n]{1,2048})"|'([^'\r\n]{1,2048})'|(?:^|(?<=[\s(]))([^\s`"'<>]{1,2048})/gu;
  const cards = new Map();
  let start = 0;
  for (const match of text.matchAll(tokens)) {
    let value = match[1] || match[2] || match[3] || match[4] || match[5].replace(/[.,;:!?)\]]+$/, '');
    if (match[1]) {
      try { value = decodeURIComponent(value); } catch { continue; }
    }
    const file = projectMediaPath(value, root);
    if (!file) continue;
    if (!cards.has(file.path)) {
      if (cards.size >= 8) continue;
      cards.set(file.path, mediaCard(file, project));
    }
    const media = cards.get(file.path);
    const link = element('button', value, 'media-path');
    link.onclick = media.open;
    block.append(document.createTextNode(text.slice(start, match.index)), link);
    start = match.index + (match[5] ? value.length : match[0].length);
  }
  block.append(document.createTextNode(text.slice(start)));
  for (const media of cards.values()) block.append(media.card);
}
