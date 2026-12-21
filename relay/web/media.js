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
  card.append(caption);
  const links = [];
  player.onerror = () => {
    for (const [link, original] of links) link.replaceWith(document.createTextNode(original));
    card.remove();
  };
  player.src = src;
  return {card, open, links};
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
    media.links.push([link, match[5] ? value : match[0]]);
    block.append(document.createTextNode(text.slice(start, match.index)), link);
    start = match.index + (match[5] ? value.length : match[0].length);
  }
  block.append(document.createTextNode(text.slice(start)));
  for (const media of cards.values()) block.append(media.card);
}
