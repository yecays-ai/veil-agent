"""The phone uses the desktop page, plus phone-only wallpaper storage."""
import base64
import re
import threading
from io import BytesIO

from starlette.responses import FileResponse

from veil.server.http_routes import SECURITY_HEADERS, http_response
from veil.paths import PROJECT_ROOT as ROOT, atomic_write_bytes


mobile_image_lock = threading.Lock()
MAX_MOBILE_IMAGE_BYTES = 5 * 1024 * 1024


class MobileAssets:
    def _get_mobile(self, url, query):
        if url.path in ('/mobile', '/mobile/'):
            if denied := self._denial((query.get('t') or [''])[0]):
                return denied
            page = (ROOT / 'desktop' / 'chat.html').read_text(encoding='utf-8')
            page = page.replace("connect-src 'none'", "connect-src 'self'")
            icon = '/mobile/assets/notification-icon'
            try:
                icon += f'?v={self._mobile_icon_path().stat().st_mtime_ns}'
            except FileNotFoundError:
                pass
            page = page.replace('rel="apple-touch-icon" href="assets/pep.png"',
                                f'rel="apple-touch-icon" href="{icon}"')
            return http_response(200, page.encode('utf-8'), 'text/html; charset=utf-8')
        name = url.path.removeprefix('/mobile/')
        if name == 'bookkeeping/dist/index.html' or re.fullmatch(r'bookkeeping/dist/assets/[A-Za-z0-9_.-]+', name):
            path = ROOT / 'desktop' / name
            if path.is_file():
                return FileResponse(path, headers=SECURITY_HEADERS)
            return http_response(404, b'Bookkeeping app not built. Run setup-desktop.bat on the computer.', 'text/plain; charset=utf-8')
        if name == 'assets/notification-icon':
            icon = self._mobile_icon_path()
            if icon.is_file():
                return FileResponse(icon, media_type='image/jpeg', headers=SECURITY_HEADERS)
            return FileResponse(ROOT / 'desktop/assets/pep.png', media_type='image/png', headers=SECURITY_HEADERS)
        if name != 'assets/pep.png' and not re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9_.-]*\.(?:js|css)', name):
            return http_response(404, {'error': 'asset not available'})
        path = ROOT / 'desktop' / name
        if not path.is_file():
            return http_response(404, {'error': 'not found'})
        mime = 'text/javascript' if name.endswith('.js') else 'text/css'
        if name.endswith('.png'):
            mime = 'image/png'
        return FileResponse(path, media_type=mime, headers=SECURITY_HEADERS)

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
            return http_response(500, {'error': 'background unavailable'})
        return http_response(200, {'dataUrl': 'data:image/jpeg;base64,' + base64.b64encode(raw).decode() if raw else None})

    def _post_mobile_background(self, body):
        return self._post_mobile_image(self._mobile_background_path(), 'background', body, allow_clear=True)

    def _post_mobile_icon(self, body):
        return self._post_mobile_image(self._mobile_icon_path(), 'notification icon', body, allow_clear=False)

    def _post_mobile_image(self, path, kind, body, *, allow_clear):
        try:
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
                with mobile_image_lock:
                    atomic_write_bytes(path, raw)
        except (ValueError, base64.binascii.Error):
            return http_response(400, {'error': f'invalid {kind}'})
        except OSError:
            return http_response(500, {'error': f'{kind} storage failed'})
        else:
            return http_response(200, {'ok': True})


    def _mobile_push(self, body=None):
        from veil.autonomy.phone_push import web_push_settings

        if self.server.scheme != 'https':
            return http_response(400, {'error': '请用 HTTPS 手机入口。'})
        from importlib.util import find_spec
        if find_spec('pywebpush') is None:
            return http_response(503, {'error': '电脑还没安装网页推送依赖。'})
        try:
            status, result = web_push_settings(self.server.data_dir, self.server.character, body)
        except (ValueError, KeyError, TypeError):
            return http_response(400, {'error': '网页通知订阅格式不正确。'})
        except OSError:
            return http_response(503, {'error': '暂时无法保存网页通知设置。'})
        else:
            return http_response(status, result)
