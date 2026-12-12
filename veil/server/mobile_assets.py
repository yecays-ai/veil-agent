"""The phone uses the desktop page, plus phone-only wallpaper storage."""
import base64
import json
import os
import threading
from tempfile import NamedTemporaryFile
from pathlib import Path
from io import BytesIO

from veil.paths import PROJECT_ROOT as ROOT


mobile_image_lock = threading.Lock()
MAX_MOBILE_IMAGE_BYTES = 5 * 1024 * 1024


class MobileAssets:
    def _get_mobile(self, url, query):
        if url.path in ('/mobile', '/mobile/'):
            if not self._guard((query.get('t') or [''])[0]):
                return
            page = (ROOT / 'desktop' / 'chat.html').read_text(encoding='utf-8')
            page = page.replace("connect-src 'none'", "connect-src 'self'")
            icon = '/mobile/assets/notification-icon'
            try:
                icon += f'?v={self._mobile_icon_path().stat().st_mtime_ns}'
            except FileNotFoundError:
                pass
            page = page.replace('rel="apple-touch-icon" href="assets/pep.png"',
                                f'rel="apple-touch-icon" href="{icon}"')
            self._send(200, page.encode('utf-8'), 'text/html; charset=utf-8')
            return
        if url.path == '/mobile/ui-styles.json':
            if not self._header_guard():
                return
            versions = {}
            for path in (ROOT / 'desktop').glob('*.css'):
                try:
                    versions[path.name] = str(path.stat().st_mtime_ns)
                except FileNotFoundError:
                    pass  # editor replacing a file: retry on the next check
            self._send(200, versions)
            return
        name = url.path.removeprefix('/mobile/')
        if name == 'assets/notification-icon':
            icon = self._mobile_icon_path()
            try:
                image = icon.read_bytes()
            except FileNotFoundError:
                self._send(200, (ROOT / 'desktop/assets/pep.png').read_bytes(), 'image/png')
            else:
                self._send(200, image, 'image/jpeg', {'Cache-Control': 'no-cache'})
            return
        allowed = (name == 'assets/pep.png' or
                   ('/' not in name and name.endswith(('.js', '.css'))))
        path = ROOT / 'desktop' / name
        if not allowed or not path.is_file():
            self._send(404, {'error': 'not found'})
            return
        mime = 'text/javascript' if name.endswith('.js') else 'text/css'
        if name.endswith('.png'):
            mime = 'image/png'
        self._send(200, path.read_bytes(), mime)

    def _mobile_icon_path(self):
        return self.server.data_dir / self.server.character / 'mobile-notification-icon.jpg'

    def _mobile_background_path(self):
        return self.server.data_dir / self.server.character / 'mobile-chat-background.jpg'

    def _get_mobile_background(self):
        path = self._mobile_background_path()
        try:
            with mobile_image_lock:
                raw = path.read_bytes() if path.exists() else None
            if raw is not None and len(raw) > MAX_MOBILE_IMAGE_BYTES:
                raise ValueError('background too large')
        except (OSError, ValueError):
            self._send(500, {'error': 'background unavailable'})
            return
        self._send(200, {'dataUrl': 'data:image/jpeg;base64,' + base64.b64encode(raw).decode() if raw else None})

    def _post_mobile_background(self):
        self._post_mobile_image(self._mobile_background_path(), 'background', allow_clear=True)

    def _post_mobile_icon(self):
        self._post_mobile_image(self._mobile_icon_path(), 'notification icon', allow_clear=False)

    def _post_mobile_image(self, path, kind, *, allow_clear):
        try:
            length = int(self.headers.get('Content-Length') or 0)
            if not 0 < length <= 7 * 1024 * 1024 or self.headers.get('Transfer-Encoding'):
                raise ValueError
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError
            if allow_clear and body == {'clear': True}:
                with mobile_image_lock:
                    path.unlink(missing_ok=True)
            else:
                encoded = body.get('data')
                if set(body) != {'data'} or not isinstance(encoded, str):
                    raise ValueError
                raw = base64.b64decode(encoded, validate=True)
                if not 0 < len(raw) <= MAX_MOBILE_IMAGE_BYTES or not raw.startswith(b'\xff\xd8\xff'):
                    raise ValueError
                if not allow_clear:
                    from PIL import Image
                    try:
                        with Image.open(BytesIO(raw), formats=['JPEG']) as image:
                            if max(image.size) > 2048:
                                raise ValueError
                            image.load()
                    except (OSError, Image.DecompressionBombError) as exc:
                        raise ValueError from exc
                path.parent.mkdir(parents=True, exist_ok=True)
                with mobile_image_lock:
                    with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
                        temporary = Path(handle.name)
                        try:
                            handle.write(raw)
                            handle.flush()
                            os.fsync(handle.fileno())
                            handle.close()
                            temporary.replace(path)
                        finally:
                            handle.close()
                            temporary.unlink(missing_ok=True)
        except (ValueError, base64.binascii.Error):
            self._send(400, {'error': f'invalid {kind}'})
        except OSError:
            self._send(500, {'error': f'{kind} storage failed'})
        else:
            self._send(200, {'ok': True})


    def _mobile_push(self, post):
        from veil.autonomy.phone_push import web_push_settings

        if self.server.scheme != 'https':
            self._send(400, {'error': '请用 HTTPS 手机入口。'})
            return
        try:
            from importlib.util import find_spec
            if find_spec("pywebpush") is None:
                raise ImportError
        except ImportError:
            self._send(503, {'error': '电脑还没安装网页推送依赖。'})
            return
        try:
            body = None
            if post:
                length = int(self.headers.get('Content-Length') or 0)
                if not 0 < length <= 4096 or self.headers.get('Transfer-Encoding'):
                    raise ValueError
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError
            status, result = web_push_settings(self.server.data_dir, self.server.character, body)
        except (ValueError, KeyError, TypeError):
            self._send(400, {'error': '网页通知订阅格式不正确。'})
        except OSError:
            self._send(503, {'error': '暂时无法保存网页通知设置。'})
        else:
            self._send(status, result)
