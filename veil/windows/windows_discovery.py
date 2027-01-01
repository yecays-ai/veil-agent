"""Universal Windows installed application discovery and security classification."""
import logging
import ntpath
import os
import re
import tomllib
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from xml.etree import ElementTree

_LOG = logging.getLogger(__name__)

APP_ID = re.compile(r'^[a-z][a-z0-9_-]{0,31}$')
DISALLOWED_EXECUTABLES = frozenset({
    'cmd.exe', 'powershell.exe', 'pwsh.exe', 'wscript.exe', 'cscript.exe', 'mshta.exe', 'rundll32.exe',
    'regsvr32.exe', 'certutil.exe', 'bash.exe', 'wsl.exe', 'wslconfig.exe', 'conhost.exe', 'wt.exe',
    'python.exe', 'pythonw.exe', 'py.exe', 'pymanager.exe', 'pyw.exe', 'pywmanager.exe', 'python3.exe',
    'node.exe', 'deno.exe', 'git-bash.exe', 'regedit.exe', 'mmc.exe', 'cleanmgr.exe', 'dism.exe',
    'taskmgr.exe', 'systemreset.exe', 'control.exe', 'resmon.exe', 'perfmon.exe', 'eventvwr.exe',
    'msconfig.exe', 'logonui.exe', 'consent.exe', 'credwiz.exe', 'credentialuibroker.exe', 'lockapp.exe',
    'winlogon.exe', 'schtasks.exe', 'bitsadmin.exe', 'vssadmin.exe', 'takeown.exe', 'icacls.exe',
    'net.exe', 'net1.exe', 'ftp.exe', 'ssh.exe',
})
BROWSER_PROCESSES = frozenset({
    'chrome.exe', 'msedge.exe', 'firefox.exe', 'brave.exe', 'opera.exe', 'vivaldi.exe', 'waterfox.exe',
})
PROTECTED_PROCESSES = frozenset({
    'consent.exe', 'credentialuibroker.exe', 'credwiz.exe', 'logonui.exe', 'lockapp.exe', 'winlogon.exe',
    '1password.exe', '1passwordcom.exe', 'bitwarden.exe', 'keepass.exe', 'keepassxc.exe', 'lastpass.exe',
    'dashlane.exe', 'protonpass.exe', 'enpass.exe', 'roboform.exe',
})
VERSIONED_SHELL_PATTERN = re.compile(
    r'^(?:python\d*|pythonw\d*|py\d*|wsl.*|ubuntu.*|debian.*|kali.*|arch.*|opensuse.*|sles.*)\.exe$', re.I)
# Word boundaries avoid matching "Shopping", "Typing", "Pinned", "Hotpot"; bare PIN stays uppercase.
SENSITIVE_LABEL = re.compile(
    r'(?<![a-z0-9])(?:password|passwd|passcode|credentials?|windows security|security key|'
    r'verification[\s_-]*(?:code|key)|authentication[\s_-]*(?:code|key)|confirmation[\s_-]*(?:code|token)|'
    r'one[\s-]*time[\s-]*(?:password|code|token)|two[\s-]*factor|2fa|mfa|totp|otp|recovery[\s_-]*codes?|'
    r'passphrase|pin[\s_-]*(?:code|number)|(?-i:PIN)|api[\s_-]*key|access[\s_-]*token|client[\s_-]*secret|private[\s_-]*key)(?![a-z0-9])'
    r'|(?:密码|口令|凭据|验证码|安全密钥|身份验证|两步验证|恢复码|私钥|访问令牌|api密钥)', re.I)
SENSITIVE_WINDOW_TITLE = re.compile(
    r'(?<![a-z0-9])(?:online[\s_-]*bank(?:ing)?|internet[\s_-]*bank(?:ing)?|bank[\s_-]*(?:login|sign[\s_-]*in|account|transfer|portal)|'
    r'(?:1password|bitwarden|lastpass|keeper|dashlane|proton pass)[\s:_-]*(?:vault|login|sign[\s_-]*in)|'
    r'password[\s_-]*manager|payment[\s_-]*checkout|incognito|inprivate)(?![a-z0-9])'
    r'|(?:网银|网上银行|手机银行|银行登录|银行账户|银行卡|收银台|付款确认|无痕模式|隐私窗口)', re.I)
DISALLOWED_NAME_PATTERNS = re.compile(
    r'(?:uninstall|unins\d*|卸载|setup|installer|安装程序|cmd|powershell|terminal|终端|registry editor|注册表|'
    r'management console|控制台|administrative tools|管理工具|diagnostics|crashpad|feedback|updater|'
    r'auto[\s_-]*update|patcher|repair|service|host)', re.I)
DANGEROUS_ARGUMENTS_PATTERN = re.compile(
    r'[;&|><`\$\n\r]|\.(?:bat|cmd|vbs|ps1|sh|js|exe|scr|msi|reg)\b|(?:-enc|-encodedcommand|-command|/c|/k|-c|-e)\b', re.I)
UNTRUSTED_PATH_PATTERN = re.compile(r'[\\/](?:temp|tmp|downloads|desktop|documents|recent|appdata[\\/]local[\\/]temp)\b', re.I)
_RISKY_CONTROL = re.compile(
    r'(?<![a-z])(?:delete|remove|uninstall|install|buy|(?:confirm|place|submit) (?:the )?order|'
    r'subscribe|save|send|submit|post|publish|sign in|log in|share|upload|e-?mail)(?![a-z])'
    r'|确认订单|删除|卸载|安装|购买|保存|另存为|发送|提交|发布|发表|登录|下单|分享|上传|开通', re.I)
ACTION_CONTEXT_PATTERN = re.compile(
    r'(?<![a-z])(?:confirm save as|already exists|overwrite|replace it|pay|payment|checkout|purchase|transfer|non-?refundable|cannot be undone)(?![a-z])'
    r'|确认另存为|已存在|覆盖|支付|付款|结账|转账|不可撤销|不可退款|[¥￥$€£]\s*\d|\d\s*元'
    r'|\b(?:amount due|order total|total price|total cost)\b', re.I)
_RISKY_ACTIONS = frozenset({'invoke', 'toggle', 'select'})
GENERIC_CONFIRMATION_PATTERN = re.compile(
    r'^(?:(?P<confirm>ok|yes|confirm|确认|确定|是|continue|继续)|apply|应用)(?:\s*\(&?[a-z]\))?$', re.I)
UNSAFE_TEXT_INPUT_PATTERN = re.compile(r'(?<![a-z])(?:cmd|command)(?![a-z])|命令', re.I)
_DIALOG_TITLE_RE = re.compile(r'(?i)(?:dialog|confirm|save|replace|delete|overwrite|warning|alert|确认|保存|替换|删除|覆盖|警告|提示|对话框)')
_DIALOG_ANCESTOR_RE = re.compile(r'(?i)(?:dialog|messagebox|confirm|warning|alert|提示|确认|警告|对话框)')
_INSTALLER_PATH_RE = re.compile(r'[\\/](?:unins\d*|setup|installer)[^\\/]*\.exe$')
_SHARED_VENDOR_DIRS = frozenset({'windowsapps', 'microsoft', 'temp', 'packages', 'common files'})
_STORE_ALIASES = {'notepad.exe': 'notepad.exe', 'calc.exe': 'calculatorapp.exe', 'mspaint.exe': 'paintapp.exe'}


def _norm(path: str) -> str:
    return ntpath.normcase(ntpath.normpath(path))


def sensitive_control_label(control, *labels):
    if any(SENSITIVE_LABEL.search(label) for label in labels if label):
        return True
    getter = getattr(control, 'GetPropertyValue', None)
    label = getter(30018) if callable(getter) else None  # UIA LabeledBy
    return bool(label and SENSITIVE_LABEL.search(str(getattr(label, 'CurrentName', '') or getattr(label, 'Name', '') or '')))


def safe_window_capture(controls):
    return not getattr(controls, 'truncated', False) and not any(item.get('sensitive_input') for item in controls)


def _vendor_dir_pattern(target: str) -> Optional[str]:
    """`<install folder>\\*.exe` for app-specific install directories inside Program Files / AppData."""
    folder = _norm(ntpath.dirname(target))
    roots = []
    for var in ('ProgramFiles', 'ProgramFiles(x86)', 'LOCALAPPDATA', 'APPDATA'):
        if val := os.environ.get(var):
            roots.append(_norm(val))
            if var == 'LOCALAPPDATA':
                roots.append(_norm(ntpath.join(val, 'Programs')))
    for root in roots:
        if folder.startswith(root + '\\') and folder != root:
            if folder[len(root) + 1:].split('\\')[0] in _SHARED_VENDOR_DIRS:
                return None
            return folder.replace('[', '[[]') + '\\*.exe'
    return None


def is_blocked_window_exe(path: str) -> bool:
    base = ntpath.basename(path or '').lower()
    return bool(base in DISALLOWED_EXECUTABLES or base in BROWSER_PROCESSES or base in PROTECTED_PROCESSES
                or VERSIONED_SHELL_PATTERN.match(base) or DISALLOWED_NAME_PATTERNS.search(base))


def interactive_window_path(path):
    return bool(path and not is_blocked_window_exe(path) and not UNTRUSTED_PATH_PATTERN.search(path))


def _configured_exe_path(value):
    if not isinstance(value, str) or '\x00' in value:
        return ''
    path = ntpath.expandvars(value.strip())
    if ntpath.isabs(path) and '%' not in path and path.lower().endswith('.exe'):
        return ntpath.normpath(path)
    return ''


def _slugify(text: str, fallback_exe: str = '') -> str:
    def clean(s):
        return re.sub(r'[^a-zA-Z0-9_-]+', '_', s.strip()).strip('_').lower()
    slug = clean(text)
    if (not slug or not slug[0].isalpha() or slug in ('app', 'app_')) and fallback_exe:
        fb = clean(os.path.splitext(ntpath.basename(fallback_exe))[0])
        if fb and fb[0].isalpha():
            slug = fb
    if not slug or not slug[0].isalpha() or slug in ('app', 'app_'):
        slug = f'app_{slug}'.rstrip('_')
    return (slug if slug and slug[0].isalpha() and slug not in ('app', 'app_') else 'app_custom')[:30].rstrip('_')


def _registered_package_app(name, activation_id, install_path):
    # Only the app selected by Shell's registered AUMID may supply an executable.
    if not install_path or not re.fullmatch(r'[A-Za-z0-9_.-]+![A-Za-z0-9_.-]+', activation_id):
        return None
    app_id = activation_id.rpartition('!')[2]
    try:
        root = Path(install_path).resolve(strict=True)
        manifest = ElementTree.parse(root / 'AppxManifest.xml')
        app = next((row for row in manifest.findall('./{*}Applications/{*}Application') if row.get('Id') == app_id), None)
        if app is None or not (path := app.get('Executable', '')):
            return None
        target = (root / path).resolve(strict=True)
        if not target.is_relative_to(root) or not target.is_file() or target.suffix.casefold() != '.exe':
            return None
    except (OSError, ValueError, ElementTree.ParseError):
        return None
    return {'name': name, 'target': str(target), 'args': '', 'source': 'apps_folder', 'activation_id': activation_id}


class WindowsAppDiscoveryBackend:
    """System discovery backend using registered apps, Start Menu, and App Paths."""

    def get_start_menu_dirs(self) -> List[str]:
        if os.name != 'nt':
            return []
        return [d for d in (
            os.path.expandvars(r'%APPDATA%\Microsoft\Windows\Start Menu\Programs'),
            os.path.expandvars(r'%ALLUSERSPROFILE%\Microsoft\Windows\Start Menu\Programs'),
        ) if os.path.isdir(d)]

    def get_windows_apps_dir(self) -> Optional[str]:
        if os.name != 'nt':
            return None
        path = os.path.expandvars(r'%LOCALAPPDATA%\Microsoft\WindowsApps')
        return path if os.path.isdir(path) else None

    def get_system_apps(self) -> List[Tuple[str, str]]:
        if os.name != 'nt':
            return []
        sys32 = os.path.join(os.environ.get('SystemRoot', r'C:\Windows'), 'System32')
        items = (('Notepad', 'notepad.exe'), ('Calculator', 'calc.exe'), ('Paint', 'mspaint.exe'), ('WordPad', 'write.exe'), ('Character Map', 'charmap.exe'))
        return [(label, p) for label, exe in items if os.path.isfile(p := os.path.join(sys32, exe))]

    def read_shortcuts(self, paths: List[Tuple[str, str]]) -> List[Dict[str, Any]]:
        if os.name != 'nt' or not paths:
            return []
        try:
            import pythoncom
            import win32com.client
        except ImportError as exc:
            _LOG.warning('Windows Start Menu shortcut scan unavailable (%s)', type(exc).__name__)
            return []
        initialized = False
        found: List[Dict[str, Any]] = []
        try:
            pythoncom.CoInitialize()
            initialized = True
            shell = win32com.client.Dispatch('WScript.Shell')
            for name, lnk_path in paths:
                try:
                    sc = shell.CreateShortcut(lnk_path)
                    target = str(sc.TargetPath or '').strip()
                    if target:
                        found.append({'name': name, 'target': target,
                                      'args': str(sc.Arguments or '').strip(), 'source': 'start_menu',
                                      'shortcut_path': lnk_path, 'cwd': str(sc.WorkingDirectory or '').strip()})
                except pythoncom.com_error:
                    continue
        except pythoncom.com_error as exc:
            _LOG.warning('Windows Start Menu shortcut scan failed (%s)', type(exc).__name__)
        finally:
            sc = shell = None
            if initialized:
                pythoncom.CoUninitialize()
        return found

    def read_packaged_apps(self) -> List[Dict[str, Any]]:
        if os.name != 'nt':
            return []
        try:
            import pythoncom
            import win32com.client
        except ImportError:
            return []

        items = shell = folder = item = None
        initialized = False
        found = []
        try:
            pythoncom.CoInitialize()
            initialized = True
            shell = win32com.client.Dispatch('Shell.Application')
            folder = shell.NameSpace('shell:AppsFolder')
            if folder is None:
                return []
            items = folder.Items()
            for item in items:
                try:
                    package = item.ExtendedProperty('System.AppUserModel.PackageInstallPath')
                    if not package:
                        continue
                    activation_id = str(item.ExtendedProperty('System.AppUserModel.ID') or '')
                    if candidate := _registered_package_app(str(item.Name or ''), activation_id, str(package)):
                        found.append(candidate)
                except pythoncom.com_error:
                    continue
        except pythoncom.com_error as exc:
            _LOG.warning('Windows packaged application scan failed (%s)', type(exc).__name__)
        finally:
            items = shell = folder = item = None
            if initialized:
                pythoncom.CoUninitialize()
        return found

    def read_registry_app_paths(self) -> Dict[str, str]:
        if os.name != 'nt':
            return {}
        import winreg
        results = {}
        for root_key in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(root_key, r'SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths') as key:
                    for i in range(winreg.QueryInfoKey(key)[0]):
                        try:
                            name = winreg.EnumKey(key, i)
                            with winreg.OpenKey(key, name) as sub:
                                val = str(winreg.QueryValueEx(sub, '')[0] or '').strip().strip('"')
                                if val.lower().endswith('.exe') and os.path.isfile(val):
                                    results[name] = val
                        except OSError:
                            continue
            except FileNotFoundError:
                continue
            except OSError as exc:
                _LOG.warning('Windows App Paths registry scan failed (%s)', type(exc).__name__)
        return results

    def file_exists(self, path: str) -> bool:
        return bool(path and os.path.isfile(path))

    def resolve_executable(self, path: str) -> str:
        return os.path.realpath(path) if os.name == 'nt' else path


class WindowsAppDiscovery:
    """Scans and validates Windows desktop applications into safe, tiered capability records."""

    def __init__(self, backend: Optional[WindowsAppDiscoveryBackend] = None, *, allow_browsers=False, apps_path=None):
        self.backend = backend or WindowsAppDiscoveryBackend()
        self.allow_browsers = allow_browsers is True
        self.apps_path = apps_path

    def configured_candidates(self):
        if self.apps_path is None:
            return
        try:
            apps = tomllib.loads(self.apps_path.read_text(encoding='utf-8')).get('applications', {})
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            _LOG.warning('Could not read configured app paths (%s)', type(exc).__name__)
            return
        if not isinstance(apps, dict):
            return
        for app_id, row in apps.items():
            if not APP_ID.fullmatch(app_id) or not isinstance(row, dict):
                continue
            target = _configured_exe_path(row.get('launch_path'))
            paths = row.get('process_paths')
            paths = paths if isinstance(paths, list) else ()
            patterns = [p for value in paths if (p := _configured_exe_path(value)) and interactive_window_path(p)]
            if not target and not patterns:
                continue
            label = row.get('label')
            yield {'name': label if isinstance(label, str) and label.strip() else app_id,
                   'target': target, 'app_id': app_id, 'process_paths': patterns}

    def discover_raw_candidates(self) -> List[Dict[str, Any]]:
        candidates = list(self.backend.read_packaged_apps())
        lnk_paths: List[Tuple[str, str]] = []
        walk_failure = None

        def note_walk_failure(exc):
            nonlocal walk_failure
            if walk_failure is None and not isinstance(exc, FileNotFoundError):
                walk_failure = type(exc).__name__

        for sm_dir in self.backend.get_start_menu_dirs():
            for root, _, files in os.walk(sm_dir, onerror=note_walk_failure):
                for file in files:
                    if file.lower().endswith('.lnk'):
                        lnk_paths.append((os.path.splitext(file)[0].strip(), os.path.join(root, file)))
        if walk_failure:
            _LOG.warning('Windows Start Menu directory scan failed (%s)', walk_failure)
        candidates.extend(self.backend.read_shortcuts(lnk_paths))
        win_apps_dir = self.backend.get_windows_apps_dir()
        if win_apps_dir and os.path.isdir(win_apps_dir):
            try:
                candidates.extend({'name': os.path.splitext(e)[0], 'target': os.path.join(win_apps_dir, e),
                                   'args': '', 'source': 'windows_apps'}
                                  for e in os.listdir(win_apps_dir) if e.lower().endswith('.exe'))
            except FileNotFoundError:
                pass
            except OSError as exc:
                _LOG.warning('WindowsApps alias scan failed (%s)', type(exc).__name__)
        candidates.extend({'name': os.path.splitext(k)[0], 'target': t, 'args': '', 'source': 'registry_app_paths'}
                          for k, t in self.backend.read_registry_app_paths().items())
        candidates.extend({'name': label, 'target': path, 'args': '', 'source': 'system32'}
                          for label, path in self.backend.get_system_apps())
        return candidates

    def validate_candidate(self, candidate: Dict[str, Any]) -> Tuple[bool, Optional[str], Dict[str, bool]]:
        target, name, args = (candidate.get(k, '').strip() for k in ('target', 'name', 'args'))
        denied = {'can_launch': False, 'can_observe': False, 'can_interact': False}
        if not target or not target.lower().endswith('.exe'):
            return False, 'Target is not an executable file.', denied
        if not self.backend.file_exists(target):
            return False, 'Executable does not exist on disk.', denied
        base_exe, norm_target = ntpath.basename(target).lower(), _norm(target)
        browser = base_exe in BROWSER_PROCESSES
        checks = (
            (base_exe in PROTECTED_PROCESSES, 'Target is a protected credential or security process.'),
            (base_exe in DISALLOWED_EXECUTABLES or bool(VERSIONED_SHELL_PATTERN.match(base_exe)),
             f'Target executable {base_exe} is a restricted system binary, interpreter, or shell.'),
            (browser and not self.allow_browsers, 'Browser launch is disabled for this role.'),
            (bool(DISALLOWED_NAME_PATTERNS.search(name) or DISALLOWED_NAME_PATTERNS.search(base_exe)),
             f'Application name or executable indicates an uninstaller or installer: {name}'),
            (bool(_INSTALLER_PATH_RE.search(norm_target)), 'Target path belongs to an installer or uninstaller.'),
            (bool(UNTRUSTED_PATH_PATTERN.search(norm_target)), 'Target executable is in an untrusted or user-data location.'),
            (bool(args and DANGEROUS_ARGUMENTS_PATTERN.search(args)), 'Target shortcut contains dangerous or dynamic arguments.'),
        )
        for failed, reason in checks:
            if failed:
                return False, reason, denied
        return True, None, {'can_launch': True, 'can_observe': not browser, 'can_interact': not browser}

    def discover_applications(self) -> List[Dict[str, Any]]:
        seen_targets: Set[str] = set()
        seen_ids: Set[str] = set()
        prog_files = _norm(os.environ.get('ProgramFiles', r'C:\Program Files'))
        results: List[Dict[str, Any]] = []
        for cand in [*self.configured_candidates(), *self.discover_raw_candidates()]:
            target = cand.get('target', '').strip()
            norm_target = _norm(target)
            if target:
                if norm_target in seen_targets:
                    continue
                is_safe, _reason, caps = self.validate_candidate(cand)
                if not is_safe:
                    continue
            else:
                caps = {'can_launch': False, 'can_observe': True, 'can_interact': True}
            clean_name = (cand.get('name') or os.path.splitext(ntpath.basename(target))[0]).strip()
            base_slug = app_id = cand.get('app_id') or _slugify(clean_name, fallback_exe=target)
            counter = 2
            while app_id in seen_ids:
                app_id = f'{base_slug[:28]}_{counter}'
                counter += 1
            seen_ids.add(app_id)
            base_name = ntpath.basename(target).lower()
            process_paths = [norm_target] if target else []
            if target:
                resolved = self.backend.resolve_executable(target)
                if _norm(resolved) != norm_target:
                    safe, _, resolved_caps = self.validate_candidate({**cand, 'target': resolved})
                    if not safe:
                        continue
                    caps = {k: caps[k] and resolved_caps[k] for k in caps}
                    process_paths.append(_norm(resolved))
                seen_targets.add(norm_target)
            activation_id = cand.get('activation_id')
            if caps['can_interact']:
                process_paths.extend(cand.get('process_paths', ()))
            if target and caps['can_interact'] and not activation_id:
                if 'windowsapps' in norm_target:
                    process_paths.append(f'{prog_files}\\windowsapps\\*\\{base_name}')
                    if 'mspaint' in base_name or 'pbrush' in base_name:
                        process_paths.append(f'{prog_files}\\windowsapps\\*\\paintapp.exe')
                elif alias := _STORE_ALIASES.get(base_name):
                    process_paths.append(f'{prog_files}\\windowsapps\\*\\{alias}')
                if base_name != 'calc.exe' and (vendor := _vendor_dir_pattern(target)):
                    process_paths.append(vendor)
            results.append({
                'app_id': app_id, 'label': clean_name, 'launch_path': target or None,
                # Let the OS start the browser, but keep web actions on the Chrome Bridge.
                'launch_args': (cand.get('args') or None) if caps['can_interact'] else None,
                'process_paths': tuple(dict.fromkeys(_norm(p) for p in process_paths)),
                **({'activation_id': activation_id} if activation_id else {}),
                **caps,
            })
        return results


def _combined_text(metadata: Dict[str, Any]) -> str:
    return f"{metadata.get('name') or ''} {metadata.get('automation_id') or ''} {' '.join(metadata.get('ancestor_labels', ()))}"


def is_unsafe_text_input(metadata: Dict[str, Any]) -> bool:
    labels = re.sub(r'(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])', ' ', _combined_text(metadata))
    return bool(UNSAFE_TEXT_INPUT_PATTERN.search(labels))


def sensitive_action_label(value):
    return bool(value and (ACTION_CONTEXT_PATTERN.search(value) or _RISKY_CONTROL.search(value)))


def needs_approval(action, meta, window):
    if action not in _RISKY_ACTIONS:
        return False
    name = (meta.get('name') or '').strip()
    if action == 'invoke' and re.fullmatch(r'(?:取消|cancel)(?:\s*\(&?[a-z]\))?', name, re.I):
        return False
    own = (name, meta.get('automation_id'), meta.get('help_text'))
    if any(map(sensitive_action_label, own)):
        return True
    generic = GENERIC_CONFIRMATION_PATTERN.fullmatch(name)
    if not generic and re.search(r'\w', name):
        return False
    ancestors, title = meta.get('ancestor_labels', ()), window.get('title') or ''
    if any(map(sensitive_action_label, (*ancestors, *meta.get('details', ()), title))):
        return True
    return bool(generic and generic['confirm'] and (
        re.match(r'^(?:确认|confirm)', name, re.I)
        or window.get('class_name') == '#32770' or _DIALOG_TITLE_RE.search(title)
        or any(_DIALOG_ANCESTOR_RE.search(label) for label in ancestors)
        or meta.get('parent_type') in ('WindowControl', 'PaneControl', 'CustomControl')
        or not ancestors
    ))


def approval_control_label(meta, window):
    fields = [window.get('title'), *meta.get('ancestor_labels', ()), *meta.get('details', ()), meta.get('help_text'),
              meta.get('automation_id'), meta.get('name')]
    if not (meta.get('name') or meta.get('automation_id')):
        fields.append('控件用途不明')
    return ' / '.join(dict.fromkeys(' '.join(field.split()) for field in fields if field))
