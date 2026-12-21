"""Stream verified project media to the same private web origin as the chat."""
from contextlib import contextmanager
import os
import re
import stat

from .web_projects import resolve_inside


def media_type(suffix, head):
    """Require a known extension and matching signature. Never serve active documents."""
    if suffix in ('.jpg', '.jpeg') and head.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if suffix == '.png' and head.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if suffix == '.gif' and head.startswith((b'GIF87a', b'GIF89a')):
        return 'image/gif'
    if head.startswith(b'RIFF'):
        if suffix == '.webp' and head[8:12] == b'WEBP':
            return 'image/webp'
        if suffix == '.wav' and head[8:12] == b'WAVE':
            return 'audio/wav'
    if suffix == '.mp3' and (head.startswith(b'ID3') or len(head) > 1 and head[0] == 255 and head[1] & 224 == 224):
        return 'audio/mpeg'
    if suffix == '.flac' and head.startswith(b'fLaC'):
        return 'audio/flac'
    if suffix in ('.ogg', '.oga', '.opus') and head.startswith(b'OggS'):
        return 'audio/ogg'
    if suffix == '.webm' and head.startswith(b'\x1aE\xdf\xa3'):
        return 'video/webm'
    if head[4:8] == b'ftyp':
        return {'.mp4': 'video/mp4', '.m4v': 'video/mp4', '.mov': 'video/quicktime', '.m4a': 'audio/mp4'}.get(suffix)


@contextmanager
def open_media(root, name):
    parts = name.split('/')
    path = resolve_inside(root, parts, file=True)
    flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
                not os.path.samestat(info, resolve_inside(root, parts, file=True).stat())):
            raise ValueError('Unavailable media.')
        mime = media_type(path.suffix.lower(), stream.read(32))
        if not mime or (mime.startswith('image/') and info.st_size > 32 * 1024 * 1024):
            raise ValueError('Unsupported media.')
        yield stream, mime, info.st_size


def byte_range(header, size):
    """One inclusive range, including open-ended and suffix requests from native players."""
    if header is None:
        return 0, size - 1
    match = re.fullmatch(r'bytes=([0-9]{0,19})-([0-9]{0,19})', header)
    if not match or not (match[1] or match[2]):
        raise ValueError
    if match[1]:
        start = int(match[1])
        end = min(size - 1, int(match[2])) if match[2] else size - 1
    else:
        start, end = max(0, size - int(match[2])), size - 1
    if start > end:
        raise ValueError
    return start, end


def serve(handler, root, name):
    started = False
    try:
        with open_media(root, name) as (stream, mime, size):
            ranges = handler.headers.get_all('Range', [])
            try:
                start, end = byte_range(','.join(ranges) if ranges else None, size)
            except ValueError:
                return handler.reply(416, headers={'Content-Range': f'bytes */{size}'})
            remaining = end - start + 1
            headers = {'Accept-Ranges': 'bytes', 'Content-Length': str(remaining)}
            if ranges:
                headers['Content-Range'] = f'bytes {start}-{end}/{size}'
            stream.seek(start)
            started = True
            handler.reply(206 if ranges else 200, None, mime, headers=headers)
            while remaining:
                chunk = stream.read(min(remaining, 128 * 1024))
                if not chunk:
                    break
                handler.wfile.write(chunk)
                remaining -= len(chunk)
    except (ValueError, OSError):
        if not started:
            handler.reply(404)
