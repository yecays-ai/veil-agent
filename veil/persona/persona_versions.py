"""Versioned edits, owner persona, conflict checks, and restoration for character text files."""
import hashlib
import json
import re
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

from veil import prompts
from veil.core.agent_types import UserError, identity_text, now
from veil.paths import atomic_write_bytes, file_identity
from veil.prompts.store import MAX_BYTES as DIRECTIVE_BYTES

VERSION_DIR = 'versions'
PAGE_WRITE_LOCK = threading.RLock()
_NAME = re.compile(r'^(?P<stem>.+)\.(?P<stamp>\d{8}-\d{6})(?:-(?P<n>\d+))?\.md$')
_SECTION_LABELS = {'persona': '人设', 'background': '背景资料', 'user_persona': '关于我'}


def versions_dir(persona_path):
    return Path(persona_path).parent / VERSION_DIR


def list_versions(persona_path):
    """Saved copies of this persona file, newest first."""
    persona_path = Path(persona_path)
    folder = versions_dir(persona_path)
    if not folder.is_dir():
        return []
    found = [((m.group('stamp'), int(m.group('n') or -1)), item)
             for item in folder.iterdir()
             if item.is_file() and (m := _NAME.match(item.name)) and m.group('stem') == persona_path.stem]
    return [item for _, item in sorted(found, key=lambda pair: pair[0], reverse=True)]


def snapshot(persona_path, now=None):
    """Save a versioned copy unless an identical copy exists. Never raises on I/O issues."""
    persona_path = Path(persona_path)
    if not persona_path.exists():
        return None
    try:
        data = persona_path.read_bytes()
        if not data.strip():
            return None
        digest = hashlib.sha256(data).digest()
        for item in list_versions(persona_path):
            try:
                if hashlib.sha256(item.read_bytes()).digest() == digest:
                    return None
            except OSError:
                continue
        folder = versions_dir(persona_path)
        folder.mkdir(exist_ok=True)
        stamp = (now or datetime.now(timezone.utc)).strftime('%Y%m%d-%H%M%S')
        for attempt in range(100):
            target = folder / f'{persona_path.stem}.{stamp}{"" if attempt == 0 else f"-{attempt}"}.md'
            try:
                atomic_write_bytes(target, data, mode=None, replace=False, sync_parent=False)
                return target
            except FileExistsError:
                continue
    except OSError as exc:
        print(f'[persona] 人设版本没能保存（不影响启动）：{exc}', file=sys.stderr)
    return None


def _page_versions(path):
    try:
        return [{'name': item.name, 'time': item.stat().st_mtime} for item in list_versions(path)[:20]]
    except OSError:
        return []


def _page_error(chat, operation, path, exc):
    try:
        path = Path(path)
        log = chat.store.root / chat.cfg.id / 'peter-page-errors.jsonl'
        log.parent.mkdir(parents=True, exist_ok=True)
        row = {'time': now(), 'operation': operation, 'path': str(path),
               'bytes': path.stat().st_size if path.exists() else 0,
               'error': type(exc).__name__, 'message': str(exc)}
        with log.open('a', encoding='utf-8') as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + '\n')
    except OSError:
        pass


def _norm(text):
    return str(text).replace('\r\n', '\n').replace('\r', '\n').strip()


def _check_conflict(current, body, label, new_text=None):
    if 'previous_text' not in body:
        return
    if not isinstance(body['previous_text'], str):
        raise UserError('保存基准无效，请刷新页面后重试。')
    cur = _norm(current)
    if cur != _norm(body['previous_text']) and (new_text is None or cur != _norm(new_text)):
        raise UserError(f'{label}已在别处更新，未覆盖。')


def write_page_file(path, text):
    path = Path(path)
    if not isinstance(text, str):
        raise UserError('内容必须是文字。')
    path.parent.mkdir(parents=True, exist_ok=True)
    snapshot(path)
    try:
        atomic_write_bytes(path, (text.rstrip() + ('\n' if text.strip() else '')).encode('utf-8'),
                           mode=None, sync_parent=False)
    except OSError as exc:
        raise UserError(f'写 {path.name} 失败：{exc}。修改没有保存；请重试。') from exc


def sync_persona(cfg, *, force=False):
    """Keep cfg.persona aligned with the authoritative persona file when it changes on disk."""
    raw_path = getattr(cfg, 'persona_path', None)
    current = getattr(cfg, 'persona', None) or ''
    if not raw_path:
        if force:
            raise UserError('这个角色没有本机人设文件。')
        return current
    path = Path(raw_path)
    try:
        ident = file_identity(path.stat())
    except OSError as exc:
        if force:
            raise UserError(f'读不到人设：{exc}') from exc
        return current
    if not force and getattr(cfg, '_persona_file_id', None) == ident:
        return current
    try:
        text = path.read_text(encoding='utf-8-sig').strip()
    except OSError as exc:
        raise UserError(f'读不到人设：{exc}') from exc
    if not text:
        raise UserError('人设文件为空，没有保存。' if force else '人设文件为空，请填写后重试。')
    if force:
        snapshot(path)
    cfg.persona, cfg._persona_file_id = text, ident
    return text


class UserPersona:
    """Owner-provided persona text stored separately from learned memories."""

    def __init__(self, persona_dir, settings, cfg=None):
        self.cfg, self.path, self.max_bytes = cfg, Path(persona_dir) / settings['file'], int(settings['max_bytes'])

    def read(self):
        try:
            return self.path.read_text(encoding='utf-8-sig').strip()
        except FileNotFoundError:
            return ''
        except OSError as exc:
            raise UserError(f'读不到 {self.path.name}：{exc}') from exc

    def context(self):
        text = self.read()
        return {'role': 'system', 'content': prompts.text('identity.user_frame') + '\n' + text} if text else None

    def save(self, text):
        if not isinstance(text, str):
            raise UserError('内容必须是文字。')
        if len(text.encode('utf-8')) > self.max_bytes:
            raise UserError(identity_text(f'关于你（{{user_name}} 的人设）超出上限：{len(text.encode("utf-8"))} / {self.max_bytes} 字节。', self.cfg))
        write_page_file(self.path, text)


def _identity_ref_paths(store_root, character_id):
    base = Path(store_root) / character_id
    return base / 'identity-reference.json', base


def read_identity_reference(store_root, character_id, *, with_bytes=False, with_data_uri=False):
    meta_path, base = _identity_ref_paths(store_root, character_id)
    try:
        meta = json.loads(meta_path.read_text(encoding='utf-8'))
        meta = meta if isinstance(meta, dict) else {}
    except (OSError, ValueError):
        meta = {}
    desc, fname, mime = (meta.get(k) if isinstance(meta.get(k), str) else '' for k in ('description', 'filename', 'mime'))
    img_path = (base / fname) if (fname and Path(fname).name == fname) else None
    has_img = bool(img_path and img_path.is_file() and mime.startswith('image/'))
    out = {'description': desc, 'has_image': has_img, 'mime': mime if has_img else '', 'updated_at': meta.get('updated_at') or ''}
    if has_img and (with_bytes or with_data_uri):
        try:
            raw = img_path.read_bytes()
            if with_bytes:
                out['image_bytes'] = raw
            if with_data_uri:
                import base64
                out['data_uri'] = f'data:{mime};base64,{base64.b64encode(raw).decode("ascii")}'
        except OSError:
            out['has_image'] = False
    return out


def save_identity_reference(store_root, character_id, *, description=None, image_data_uri=None, remove_image=False):
    from io import BytesIO

    from veil.chat.attachment_utils import decode_image_data_uri
    meta_path, base = _identity_ref_paths(store_root, character_id)
    base.mkdir(parents=True, exist_ok=True)
    current = read_identity_reference(store_root, character_id)
    meta = {'description': current['description'], 'updated_at': now()}
    if description is not None:
        if not isinstance(description, str):
            raise UserError('固定外观描述需为文字。')
        meta['description'] = description.strip()
    old_files = [p for p in base.glob('identity-reference.*') if p.suffix.lower() != '.json']
    written_name = None
    if image_data_uri and not remove_image:
        decoded = decode_image_data_uri(image_data_uri)
        if decoded is None:
            raise UserError('脸部参考图格式无效或超过 5 MB（支持 PNG/JPEG/WebP）。')
        suffix, raw = decoded
        try:
            from PIL import Image
            with Image.open(BytesIO(raw)) as img:
                if img.width * img.height > 25_000_000:
                    raise UserError('脸部参考图分辨率过高（超过 2500 万像素），请缩小后再上传。')
                img.thumbnail((1024, 1024))
                buf, fmt = BytesIO(), 'JPEG' if suffix in ('.jpg', '.jpeg') else 'PNG'
                if fmt == 'JPEG' and img.mode not in ('RGB', 'L'):
                    img = img.convert('RGB')
                img.save(buf, format=fmt, quality=90)
                raw = buf.getvalue()
                suffix, mime = ('.jpg', 'image/jpeg') if fmt == 'JPEG' else ('.png', 'image/png')
        except UserError:
            raise
        except Exception:
            mime = {'png': 'image/png', 'jpg': 'image/jpeg', 'jpeg': 'image/jpeg', 'webp': 'image/webp'}.get(suffix.lstrip('.'), 'image/png')
        written_name = f'identity-reference{suffix}'
        atomic_write_bytes(base / written_name, raw, sync_parent=False)
        meta['filename'], meta['mime'] = written_name, mime
    elif not remove_image and current['has_image']:
        try:
            prev = json.loads(meta_path.read_text(encoding='utf-8'))
            if isinstance(prev, dict) and prev.get('filename'):
                meta['filename'], meta['mime'] = prev['filename'], prev.get('mime', '')
        except (OSError, ValueError):
            pass
    atomic_write_bytes(meta_path, (json.dumps(meta, ensure_ascii=False, indent=2) + '\n').encode('utf-8'), sync_parent=False)
    if remove_image or written_name:
        for p in old_files:
            if p.name != written_name:
                p.unlink(missing_ok=True)
    return read_identity_reference(store_root, character_id, with_data_uri=True)


def response_directive_path(chat):
    return chat.store.root / chat.cfg.id / 'response-directive.md'


def read_response_directive(chat, *, editing=False):
    path = response_directive_path(chat)
    try:
        return path.read_text(encoding='utf-8-sig').strip()
    except FileNotFoundError:
        return ''
    except (OSError, UnicodeError) as exc:
        _page_error(chat, 'read_response_directive', path, exc)
        if editing:
            raise UserError('无法读取回复指令，原文已保留。请检查文件后重试。') from exc
        return ''


def _read_background(chat, path, *, editing=False):
    try:
        return path.read_text(encoding='utf-8-sig') if path else ''
    except FileNotFoundError:
        return ''
    except (OSError, UnicodeError) as exc:
        _page_error(chat, 'read_background', path, exc)
        if editing:
            raise UserError('无法读取背景资料，原文已保留。请检查文件后重试。') from exc
        return ''


def _section_state(chat, section):
    """Single source of truth for editable character text sections."""
    if section == 'persona':
        if not getattr(chat.cfg, 'persona_path', None):
            raise UserError('这个角色没有本机人设文件。')
        return Path(chat.cfg.persona_path), sync_persona(chat.cfg)
    if section == 'background':
        path = Path(chat.cfg.background)
        return path, _read_background(chat, path, editing=True)
    if not getattr(chat, 'user_persona', None):
        raise UserError(identity_text('这个角色没有配置关于你（{user_name} 的人设）。', getattr(chat, 'cfg', None)))
    return chat.user_persona.path, chat.user_persona.read()


def _write_section(chat, section, target, text):
    if section == 'persona':
        if not isinstance(text, str) or not text.strip():
            raise UserError('人设不能为空。')
        write_page_file(target, text)
        chat.reload_persona()
    elif section == 'background':
        if not isinstance(text, str):
            raise UserError('背景资料必须是文字。')
        write_page_file(target, text)
    else:
        chat.user_persona.save(text)


def peter_page(chat):
    persona_path = Path(chat.cfg.persona_path) if getattr(chat.cfg, 'persona_path', None) else None
    background_path = Path(chat.cfg.background) if getattr(chat.cfg, 'background', None) else None
    user = getattr(chat, 'user_persona', None)
    return {
        'persona': {'text': sync_persona(chat.cfg), 'versions': _page_versions(persona_path) if persona_path else []},
        'background': {'text': _read_background(chat, background_path), 'versions': _page_versions(background_path) if background_path else []},
        'user_persona': {'text': user.read(), 'versions': _page_versions(user.path)} if user else None,
        'identity_reference': read_identity_reference(chat.store.root, chat.cfg.id, with_data_uri=True),
    }


def save_peter_page(chat, body):
    action = body.get('action')
    if action == 'load':
        return peter_page(chat)
    with PAGE_WRITE_LOCK:
        if action in ('save_persona', 'save_background', 'save_user_persona'):
            section = action.removeprefix('save_')
            target, current = _section_state(chat, section)
            text = body.get('text')
            _check_conflict(current, body, _SECTION_LABELS[section], new_text=text if isinstance(text, str) else None)
            _write_section(chat, section, target, text)
            return peter_page(chat)
        if action == 'load_response_directive':
            return {'text': read_response_directive(chat, editing=True), 'max_bytes': DIRECTIVE_BYTES}
        if action == 'save_response_directive':
            text = body.get('text')
            if (set(body) != {'action', 'text', 'previous_text'} or not isinstance(body['previous_text'], str)
                    or not isinstance(text, str) or len(text.strip().encode()) > DIRECTIVE_BYTES):
                raise UserError(f'回复指令必须为 {DIRECTIVE_BYTES} 字节以内的文字。')
            _check_conflict(read_response_directive(chat, editing=True), body, '回复指令', new_text=text)
            path = response_directive_path(chat)
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(path, text.strip().encode('utf-8'), mode=None, sync_parent=False)
            return {'text': text.strip(), 'max_bytes': DIRECTIVE_BYTES}
        if action in ('save_learned', 'save_ongoing', 'save_relationship', 'lock_relationship',
                      'restore_relationship', 'reverify_relationship'):
            profile = getattr(chat, 'profile', None)
            if not profile:
                raise UserError('这个角色没有启用已学习的上下文。')
            exp, force = body.get('expected_updated_at'), body.get('force') is True
            {
                'save_learned': lambda: profile.save_section(body.get('section'), body.get('text'), exp, force),
                'save_ongoing': lambda: profile.save_ongoing(body.get('items'), exp, force),
                'save_relationship': lambda: profile.save_relationship(body.get('items'), exp, force),
                'lock_relationship': lambda: profile.set_relationship_lock(body.get('id'), bool(body.get('locked')), exp),
                'restore_relationship': lambda: profile.restore_relationship_item(body.get('id'), exp),
                'reverify_relationship': profile.reverify_relationship_evidence,
            }[action]()
            return {'ok': True}
        if action == 'save_identity_reference':
            save_identity_reference(chat.store.root, chat.cfg.id, description=body.get('description'),
                                    image_data_uri=body.get('image_data_uri'), remove_image=body.get('remove_image') is True)
            return peter_page(chat)
        if action == 'restore':
            section, version = body.get('section'), body.get('version')
            if section not in _SECTION_LABELS or not isinstance(version, str):
                raise UserError('只能恢复人设、背景或关于你的人设。')
            target, current = _section_state(chat, section)
            folder = versions_dir(target)
            source = folder / Path(version).name
            if source not in list_versions(target) or not source.resolve().is_relative_to(folder.resolve()):
                raise UserError('这个历史版本不存在。')
            _check_conflict(current, body, _SECTION_LABELS[section])
            _write_section(chat, section, target, source.read_text(encoding='utf-8-sig'))
            return peter_page(chat)
    raise UserError('未知的保存操作。')
