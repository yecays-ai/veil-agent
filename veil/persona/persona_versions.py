"""Versioned edits and restoration for persona files."""
import json
from veil.core.agent_types import UserError, now, identity_text
import hashlib
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from veil.paths import atomic_write_bytes

VERSION_DIR = 'versions'
RESPONSE_DIRECTIVE_MAX_CHARS = 500
_NAME = re.compile(r'^(?P<stem>.+)\.(?P<stamp>\d{8}-\d{6})(?:-(?P<n>\d+))?\.md$')


def versions_dir(persona_path):
    return Path(persona_path).parent / VERSION_DIR


def list_versions(persona_path):
    """Saved copies of this persona file, newest first."""
    persona_path = Path(persona_path)
    folder = versions_dir(persona_path)
    if not folder.is_dir():
        return []
    found = []
    for item in folder.iterdir():
        match = _NAME.match(item.name)
        if match and match.group('stem') == persona_path.stem and item.is_file():
            found.append(((match.group('stamp'), int(match.group('n') or -1)), item))
    return [item for _, item in sorted(found, key=lambda pair: pair[0], reverse=True)]


def snapshot(persona_path, now=None):
    """Save the persona file as a new version unless an identical copy already exists.

    Returns the new copy's path, or None when nothing new was saved. Never raises for
    file problems: a failed backup must not stop Peter from starting."""
    persona_path = Path(persona_path)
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
                continue  # one unreadable old copy must not stop the new one being saved
        folder = versions_dir(persona_path)
        folder.mkdir(exist_ok=True)
        stamp = (now or datetime.now(timezone.utc)).strftime('%Y%m%d-%H%M%S')
        for attempt in range(100):
            suffix = '' if attempt == 0 else f'-{attempt}'
            target = folder / f'{persona_path.stem}.{stamp}{suffix}.md'
            try:
                atomic_write_bytes(target, data, mode=None, replace=False, sync_parent=False)
            except FileExistsError:
                continue
            return target
    except OSError as exc:
        print(f'[persona] 人设版本没能保存（不影响启动）：{exc}', file=sys.stderr)
        return None
    return None


def _estimate_tokens(text):
    if not isinstance(text, str) or not text:
        return 0
    ascii_chars = sum(1 for char in text if ord(char) < 128)
    return int((ascii_chars + 3) // 4 + (len(text) - ascii_chars))

def _page_versions(path):
    try:
        return [{'name': item.name,
                 'time': item.stat().st_mtime}
                for item in list_versions(path)[:20]]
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

def _identity_ref_paths(store_root, character_id):
    base = Path(store_root) / character_id
    return base / 'identity-reference.json', base


def read_identity_reference(store_root, character_id, *, with_bytes=False, with_data_uri=False):
    meta_path, base = _identity_ref_paths(store_root, character_id)
    try:
        meta = json.loads(meta_path.read_text(encoding='utf-8'))
        if not isinstance(meta, dict):
            meta = {}
    except (OSError, ValueError):
        meta = {}
    desc = meta.get('description') if isinstance(meta.get('description'), str) else ''
    fname = meta.get('filename') if isinstance(meta.get('filename'), str) else ''
    mime = meta.get('mime') if isinstance(meta.get('mime'), str) else ''
    img_path = (base / fname) if (fname and Path(fname).name == fname) else None
    has_img = bool(img_path and img_path.is_file() and mime.startswith('image/'))
    out = {'description': desc, 'has_image': has_img, 'mime': mime if has_img else '',
           'updated_at': meta.get('updated_at') or ''}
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
        if not isinstance(description, str) or len(description.strip()) > 500:
            raise UserError('固定外观描述需为不超过 500 字的文字。')
        meta['description'] = description.strip()
    old_files = [p for p in base.glob('identity-reference.*') if p.suffix.lower() != '.json']
    written_name = None
    if remove_image:
        pass
    elif image_data_uri:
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
                buf = BytesIO()
                fmt = 'JPEG' if suffix in ('.jpg', '.jpeg') else 'PNG'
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
    elif current['has_image']:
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
        text = path.read_text(encoding='utf-8-sig').strip()
        if editing and len(text) > RESPONSE_DIRECTIVE_MAX_CHARS:
            raise UserError('回复指令超过编辑长度上限，原文已保留。')
        return text[:RESPONSE_DIRECTIVE_MAX_CHARS]
    except FileNotFoundError:
        return ''
    except (OSError, UnicodeError) as exc:
        _page_error(chat, 'read_response_directive', path, exc)
        if editing:
            raise UserError('无法读取回复指令，原文已保留。请检查文件后重试。') from exc
        return ''


def peter_page(chat):
    persona_path = Path(chat.cfg.persona_path) if getattr(chat.cfg, 'persona_path', None) else None
    background_path = Path(chat.cfg.background) if getattr(chat.cfg, 'background', None) else None
    persona_text = chat.cfg.persona or ''
    try:
        background_text = background_path.read_text(encoding='utf-8-sig') if background_path else ''
    except OSError as exc:
        _page_error(chat, 'read_background', background_path, exc)
        background_text = ''
    user = chat.user_persona.status() if getattr(chat, 'user_persona', None) else None
    learned = chat.profile.status(with_text=True) if getattr(chat, 'profile', None) and hasattr(chat.profile, 'status') else None
    if learned is not None:
        learned['versions'] = (chat.profile.read_version_history()
                               if hasattr(chat.profile, 'read_version_history') else [])
    return {
        'persona': {'text': persona_text, 'chars': len(persona_text),
                    'bytes': len(persona_text.encode('utf-8')),
                    'tokens': _estimate_tokens(persona_text),
                    'mtime': persona_path.stat().st_mtime if persona_path and persona_path.exists() else 0,
                    'path': str(persona_path) if persona_path else '',
                    'versions': _page_versions(persona_path) if persona_path else []},
        'background': {'text': background_text, 'chars': len(background_text),
                       'bytes': len(background_text.encode('utf-8')),
                       'tokens': _estimate_tokens(background_text),
                       'mtime': background_path.stat().st_mtime if background_path and background_path.exists() else 0,
                       'path': str(background_path) if background_path else '',
                       'versions': _page_versions(background_path) if background_path else []},
        'user_persona': user,
        'learned': learned,
        'identity_reference': read_identity_reference(chat.store.root, chat.cfg.id, with_data_uri=True),
        'error_log': str(chat.store.root / chat.cfg.id / 'peter-page-errors.jsonl'),
    }

def save_peter_page(chat, body):
    action = body.get('action')
    if action == 'load':
        return peter_page(chat)
    if action == 'save_persona':
        text = body.get('text')
        if not isinstance(text, str) or not text.strip():
            raise UserError('人设不能为空。')
        if not getattr(chat.cfg, 'persona_path', None):
            raise UserError('这个角色没有本机人设文件。')
        path = Path(chat.cfg.persona_path)
        write_page_file(path, text)
        chat.reload_persona()
        return peter_page(chat)
    if action == 'load_response_directive':
        return {'text': read_response_directive(chat, editing=True), 'max_chars': RESPONSE_DIRECTIVE_MAX_CHARS}
    if action == 'save_response_directive':
        text = body.get('text')
        if (set(body) != {'action', 'text', 'previous_text'} or not isinstance(body['previous_text'], str)
                or not isinstance(text, str) or len(text.strip()) > RESPONSE_DIRECTIVE_MAX_CHARS):
            raise UserError(f'回复指令必须为 {RESPONSE_DIRECTIVE_MAX_CHARS} 字以内的文字。')
        current = read_response_directive(chat, editing=True)
        if current not in (body['previous_text'], text.strip()):
            raise UserError('回复指令已在别处更新，未覆盖。')
        path = response_directive_path(chat)
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(path, text.strip().encode('utf-8'), mode=None, sync_parent=False)
        return {'text': text.strip(), 'max_chars': RESPONSE_DIRECTIVE_MAX_CHARS}
    if action == 'save_background':
        text = body.get('text')
        if not isinstance(text, str):
            raise UserError('背景资料必须是文字。')
        path = Path(chat.cfg.background)
        write_page_file(path, text)
        return peter_page(chat)
    if action == 'save_user_persona':
        if not getattr(chat, 'user_persona', None):
            raise UserError(identity_text('这个角色没有配置关于你（{user_name} 的人设）。', getattr(getattr(chat, 'chat', None), 'cfg', None)))
        chat.user_persona.save(body.get('text'))
        return peter_page(chat)
    if action == 'save_learned':
        if not getattr(chat, 'profile', None) or not hasattr(chat.profile, 'save_section'):
            raise UserError('这个角色没有启用已学习的上下文。')
        section = body.get('section')
        chat.profile.save_section(section, body.get('text'),
                                  expected_updated_at=body.get('expected_updated_at'),
                                  force=body.get('force') is True)
        return peter_page(chat)
    if action == 'save_ongoing':
        if not getattr(chat, 'profile', None) or not hasattr(chat.profile, 'save_ongoing'):
            raise UserError('这个角色没有启用已学习的上下文。')
        chat.profile.save_ongoing(body.get('items'),
                                  expected_updated_at=body.get('expected_updated_at'),
                                  force=body.get('force') is True)
        return peter_page(chat)
    if action == 'save_relationship':
        if not getattr(chat, 'profile', None) or not hasattr(chat.profile, 'save_relationship'):
            raise UserError('这个角色没有启用已学习的上下文。')
        chat.profile.save_relationship(body.get('items'),
                                       expected_updated_at=body.get('expected_updated_at'),
                                       force=body.get('force') is True)
        return peter_page(chat)
    if action == 'lock_relationship':
        if not getattr(chat, 'profile', None) or not hasattr(chat.profile, 'set_relationship_lock'):
            raise UserError('这个角色没有启用关系锁定。')
        chat.profile.set_relationship_lock(body.get('id'), bool(body.get('locked')),
                                           expected_updated_at=body.get('expected_updated_at'))
        return peter_page(chat)
    if action == 'restore_relationship':
        if not getattr(chat, 'profile', None) or not hasattr(chat.profile, 'restore_relationship_item'):
            raise UserError('这个角色没有启用关系恢复。')
        chat.profile.restore_relationship_item(body.get('id'),
                                               expected_updated_at=body.get('expected_updated_at'))
        return peter_page(chat)
    if action == 'reverify_relationship':
        if not getattr(chat, 'profile', None) or not hasattr(chat.profile, 'reverify_relationship_evidence'):
            raise UserError('这个角色没有启用证据核验。')
        chat.profile.reverify_relationship_evidence()
        return peter_page(chat)
    if action == 'save_identity_reference':
        save_identity_reference(
            chat.store.root, chat.cfg.id,
            description=body.get('description'),
            image_data_uri=body.get('image_data_uri'),
            remove_image=body.get('remove_image') is True,
        )
        return peter_page(chat)
    if action == 'restore':
        section = body.get('section')
        version = body.get('version')
        if section not in ('persona', 'background', 'user_persona') or not isinstance(version, str):
            raise UserError('只能恢复人设、背景或关于你的人设。')
        target = Path(chat.cfg.persona_path) if section == 'persona' else (
            Path(chat.cfg.background) if section == 'background' else chat.user_persona.path)
        folder = versions_dir(target)
        source = folder / Path(version).name
        if not source.is_file() or not source.resolve().is_relative_to(folder.resolve()):
            raise UserError('这个历史版本不存在。')
        write_page_file(target, source.read_text(encoding='utf-8-sig'))
        if section == 'persona':
            chat.reload_persona()
        return peter_page(chat)
    raise UserError('未知的保存操作。')
