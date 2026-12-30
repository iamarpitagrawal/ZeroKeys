#!/usr/bin/env python3
"""ZeroKeys — offline voice dictation for Windows (overlay + tray + settings)."""

import sys, os, json, time, ctypes, re, subprocess, threading, math, struct, uuid, io, wave, socket, webbrowser, tkinter as tk, winreg
import urllib.request, urllib.parse, urllib.error, socket
import tkinter.font as tkfont
import ctypes.wintypes
from tkinter import messagebox as mb
from pathlib import Path
import customtkinter as ctk
import pystray
from PIL import Image, ImageDraw, ImageTk

import sounddevice as sd
import numpy as np
import pyperclip
from faster_whisper import WhisperModel


# ---- Tk destructor safety --------------------------------------------------
# tkinter objects (PhotoImage/Variable/Font) and PIL's ImageTk.PhotoImage call
# into Tcl from __del__. Python 3.14 garbage-collects on whatever thread trips
# the GC, so a worker thread (download/load/transcribe) can otherwise block
# forever inside Tcl. Run those cleanups on the Tk thread instead.
_TK_MAIN_THREAD = threading.main_thread().ident
_DEFERRED_TK_DEL = []
_DEFERRED_TK_LOCK = threading.Lock()


def _defer_tk_cleanup(fn):
    with _DEFERRED_TK_LOCK:
        _DEFERRED_TK_DEL.append(fn)


def _drain_deferred_tk():
    if threading.get_ident() != _TK_MAIN_THREAD:
        return
    while True:
        with _DEFERRED_TK_LOCK:
            if not _DEFERRED_TK_DEL:
                return
            fns = list(_DEFERRED_TK_DEL)
            _DEFERRED_TK_DEL.clear()
        for fn in fns:
            try:
                fn()
            except Exception:
                pass


def _install_tk_destructor_safety():
    def _wrap(cls, func):
        def _safe_del(self, _f=func):
            if threading.get_ident() == _TK_MAIN_THREAD:
                _f(self)
            else:
                _defer_tk_cleanup(lambda s=self: _f(s))
        _safe_del._zk_wrapped = True
        cls.__del__ = _safe_del

    seen = set()
    for cls in (getattr(tk, 'Image', None), getattr(tk, 'PhotoImage', None),
                getattr(tk, 'BitmapImage', None), getattr(tk, 'Variable', None),
                getattr(tkfont, 'Font', None), getattr(ImageTk, 'PhotoImage', None)):
        if cls is None or id(cls) in seen:
            continue
        seen.add(id(cls))
        d = cls.__dict__.get('__del__')
        if d is not None and not getattr(d, '_zk_wrapped', False):
            try:
                _wrap(cls, d)
            except Exception:
                pass


_install_tk_destructor_safety()

CFG = Path.home() / '.dictation'
CFG.mkdir(parents=True, exist_ok=True)
DICT_FILE = CFG / 'dict.json'
CONFIG_FILE = CFG / 'config.json'
MODELS_DIR = CFG / 'models'
MODELS_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_CONFIG = {
    'hotkey_mod': 0x0001, 'hotkey_vk': 0x58,
    'model': 'base.en', 'lang': 'en', 'auto_paste': True,
    'device': None, 'ontop': True, 'aggressive_clean': False,
    'polish_enabled': False, 'polish_mode': 'auto',
    'polish_model': 'phi3:mini', 'autostart': False,
    'overlay_x': None, 'overlay_y': None, 'overlay_collapsed': False, 'theme': 'light',
    # Custom transcription connector: 'builtin' uses the local model above,
    # 'custom' sends audio to an OpenAI-compatible endpoint (local or cloud).
    'connector_mode': 'builtin', 'connector_kind': 'local',
    'connector_provider': 'custom', 'connector_url': '', 'connector_model': '',
    'connector_api_key': '', 'connector_live': True,
}

CONNECTOR_MODES = ('builtin', 'custom')
CONNECTOR_KINDS = ('local', 'cloud')
CONNECTOR_PROBE_S = 0.5
CONNECTOR_TEST_TIMEOUT = 20.0

# Preset OpenAI-compatible transcription providers.  Picking one fills the
# endpoint URL automatically; 'custom' leaves the URL field free for manual entry.
CONNECTOR_PROVIDERS = (
    ('custom', 'Custom (enter URL below)', ''),
    ('openai', 'OpenAI', 'https://api.openai.com/v1/audio/transcriptions'),
    ('groq', 'Groq', 'https://api.groq.com/openai/v1/audio/transcriptions'),
)
CONNECTOR_PROVIDER_KEYS = {p[0] for p in CONNECTOR_PROVIDERS}


def _cfg_get(cfg, key, default=None):
    """Read a config key from a Config wrapper or a plain dict of tests."""
    try:
        return cfg[key]
    except Exception:
        pass
    try:
        return cfg.data.get(key, default)
    except Exception:
        return default


def _connector_active(cfg):
    return str(_cfg_get(cfg, 'connector_mode', 'builtin') or 'builtin') == 'custom'


def _connector_kind(cfg):
    kind = str(_cfg_get(cfg, 'connector_kind', 'local') or 'local')
    return kind if kind in CONNECTOR_KINDS else 'local'


def _connector_live(cfg):
    return bool(_cfg_get(cfg, 'connector_live', True))


def _normalize_connector_url(url):
    """Trim a user-entered endpoint and fill in the standard path when missing."""
    raw = str(url or '').strip()
    if not raw:
        return ''
    try:
        parts = urllib.parse.urlsplit(raw)
    except Exception:
        return raw
    if parts.scheme not in ('http', 'https') or not parts.netloc:
        return raw
    path = parts.path.rstrip('/')
    if not path:
        path = '/v1/audio/transcriptions'
    elif path.endswith('/v1'):
        path = path + '/audio/transcriptions'
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, parts.query, ''))


def _validate_connector_url(url):
    """Return (ok, normalized_url, error_message)."""
    norm = _normalize_connector_url(url)
    if not norm:
        return False, '', 'Enter an endpoint URL'
    if any(ch.isspace() for ch in norm):
        return False, norm, 'URL must not contain spaces'
    try:
        parts = urllib.parse.urlsplit(norm)
        _ = parts.port  # raises ValueError on a malformed port
    except Exception:
        return False, norm, 'Invalid URL'
    if parts.scheme not in ('http', 'https'):
        return False, norm, 'URL must start with http:// or https://'
    if not parts.hostname:
        return False, norm, 'URL must include a host name'
    return True, norm, ''


def _connector_ready(cfg):
    if not _connector_active(cfg):
        return False
    ok, _norm, _err = _validate_connector_url(_cfg_get(cfg, 'connector_url', ''))
    return ok


def _connector_params(cfg):
    lang = str(_cfg_get(cfg, 'lang', 'en') or '')
    return {
        'url': _cfg_get(cfg, 'connector_url', ''),
        'model': _cfg_get(cfg, 'connector_model', ''),
        'api_key': _cfg_get(cfg, 'connector_api_key', ''),
        'lang': lang if lang in ('en', 'hi') else '',
    }


def _connector_host(url):
    """Host name of a connector URL, or '' when it cannot be parsed."""
    try:
        ok, norm, _err = _validate_connector_url(url)
        if not ok:
            return ''
        return urllib.parse.urlsplit(norm).hostname or ''
    except Exception:
        return ''


def _connector_display(cfg):
    """Short label for the active connector (model name, else host, else 'Custom')."""
    model = str(_cfg_get(cfg, 'connector_model', '') or '').strip()
    if model:
        return model
    host = _connector_host(_cfg_get(cfg, 'connector_url', ''))
    return host or 'Custom connector'


def _privacy_summary(mode, kind, url):
    """Copy for the privacy card/callout: (title, short, lead, body, kind)."""
    if mode != 'custom':
        return ('100% local', 'Your voice and text never leave this PC.',
                'Private by default.',
                'Audio is transcribed on this PC — nothing is uploaded. Saving a new speech '
                'model downloads it if needed, shows progress on top, then switches right away.',
                'info')
    host = _connector_host(url)
    short_host = host or 'your endpoint'
    if len(short_host) > 30:
        short_host = short_host[:27].rstrip('.') + '…'
    if kind == 'cloud':
        return ('Cloud connector', f'Audio is uploaded to {short_host} for transcription.',
                'Audio leaves this PC.',
                f'Audio is uploaded to {short_host} for transcription. Only use a provider you '
                'trust — your API key is stored in plain text in config.json on this PC.',
                'warn')
    if host in ('localhost', '127.0.0.1', '::1', '0.0.0.0'):
        return ('Local endpoint', 'Audio goes to a server running on this PC.',
                'Local endpoint.',
                f'Audio is sent to {short_host} on this PC — it does not leave your machine.',
                'info')
    return ('Local network', f'Audio goes to {short_host} on your network.',
            'Local endpoint.',
            f'Audio is sent to {short_host}. Nothing is uploaded to the internet by ZeroKeys.',
            'info')


class ConnectorError(RuntimeError):
    pass


def _pcm16_wav(audio):
    """Encode mono float32 16 kHz samples as a 16-bit PCM WAV byte string."""
    arr = np.asarray(audio, dtype=np.float32).reshape(-1)
    if arr.size:
        arr = np.nan_to_num(arr, nan=0.0, posinf=1.0, neginf=-1.0)
        pcm = (np.clip(arr, -1.0, 1.0) * 32767.0).astype('<i2')
    else:
        pcm = np.empty(0, dtype='<i2')
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


def _encode_multipart(fields, files):
    boundary = '----ZeroKeys' + uuid.uuid4().hex
    out = bytearray()
    for key, val in fields.items():
        if val is None or val == '':
            continue
        out += ('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n'
                % (boundary, key, val)).encode('utf-8')
    for key, (filename, ctype, data) in files.items():
        out += ('--%s\r\nContent-Disposition: form-data; name="%s"; filename="%s"\r\n'
                'Content-Type: %s\r\n\r\n' % (boundary, key, filename, ctype)).encode('utf-8')
        out += data
        out += b'\r\n'
    out += ('--%s--\r\n' % boundary).encode('ascii')
    return bytes(out), 'multipart/form-data; boundary=' + boundary


def _connector_bypass_proxy(host):
    """Loopback and private-LAN endpoints should never go through a system proxy."""
    h = str(host or '').lower().strip('[]')
    if not h:
        return False
    if h in ('localhost', '::1', '0.0.0.0'):
        return True
    if h.endswith('.localhost') or h.endswith('.local'):
        return True
    try:
        import ipaddress
        ip = ipaddress.ip_address(h)
        return ip.is_loopback or ip.is_private or ip.is_link_local
    except Exception:
        return h.startswith('127.')


def _connector_error_detail(raw):
    text = raw.decode('utf-8', 'replace') if isinstance(raw, (bytes, bytearray)) else str(raw or '')
    text = text.strip()
    if not text:
        return ''
    try:
        j = json.loads(text)
    except Exception:
        j = None
    if isinstance(j, dict):
        err = j.get('error')
        if isinstance(err, dict):
            msg = err.get('message') or err.get('detail') or ''
            if msg:
                return ' '.join(str(msg).split())[:240]
        elif err:
            return ' '.join(str(err).split())[:240]
        for key in ('message', 'detail', 'error_description'):
            if j.get(key):
                return ' '.join(str(j[key]).split())[:240]
    return ' '.join(text.split())[:240]


def connector_transcribe(audio, *, url, model='', api_key='', lang='', timeout=None):
    """Transcribe `audio` (16 kHz mono float32) through a custom HTTP endpoint.

    Speaks the OpenAI-compatible /audio/transcriptions protocol (multipart WAV
    upload, JSON response with a "text" field). Raises ConnectorError with a
    readable message on any failure.
    """
    ok, endpoint, err = _validate_connector_url(url)
    if not ok:
        raise ConnectorError(err)
    arr = np.asarray(audio, dtype=np.float32).reshape(-1)
    if arr.size == 0:
        return ''
    if timeout is None:
        secs = arr.size / 16000.0
        timeout = max(60.0, min(900.0, 45.0 + 2.0 * secs))
    fields = {'response_format': 'json'}
    model = str(model or '').strip()
    if model:
        fields['model'] = model
    lang = str(lang or '').strip()
    if lang in ('en', 'hi'):
        fields['language'] = lang
    wav = _pcm16_wav(arr)
    body, ctype = _encode_multipart(fields, {'file': ('audio.wav', 'audio/wav', wav)})
    headers = {
        'Content-Type': ctype,
        'Content-Length': str(len(body)),
        'Accept': 'application/json',
        'User-Agent': 'ZeroKeys/1.0',
    }
    key = str(api_key or '').strip()
    if key:
        headers['Authorization'] = 'Bearer ' + key
        try:
            if urllib.parse.urlsplit(endpoint).hostname.lower().endswith('.openai.azure.com'):
                headers['api-key'] = key
        except Exception:
            pass
    req = urllib.request.Request(endpoint, data=body, headers=headers, method='POST')
    host = urllib.parse.urlsplit(endpoint).hostname or ''
    opener = (urllib.request.build_opener(urllib.request.ProxyHandler({}))
              if _connector_bypass_proxy(host) else urllib.request.build_opener())
    try:
        with opener.open(req, timeout=float(timeout)) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        detail = ''
        try:
            detail = _connector_error_detail(e.read())
        except Exception:
            pass
        msg = 'Endpoint returned HTTP %s' % e.code
        if detail:
            msg += ': ' + detail
        raise ConnectorError(msg) from e
    except urllib.error.URLError as e:
        reason = getattr(e, 'reason', e)
        if isinstance(reason, (TimeoutError, socket.timeout)):
            raise ConnectorError('Endpoint timed out after %gs' % float(timeout)) from e
        raise ConnectorError('Could not reach endpoint: %s' % reason) from e
    except (TimeoutError, socket.timeout) as e:
        raise ConnectorError('Endpoint timed out after %gs' % float(timeout)) from e
    except OSError as e:
        raise ConnectorError('Connector request failed: %s' % e) from e
    except Exception as e:
        raise ConnectorError('Connector request failed: %s' % e) from e
    text = raw.decode('utf-8', 'replace').strip()
    if not text:
        return ''
    try:
        data = json.loads(text)
    except Exception:
        return text  # some servers reply with plain text even for response_format=json
    if isinstance(data, str):
        return data.strip()
    if isinstance(data, dict):
        val = data.get('text')
        if isinstance(val, str):
            return val.strip()
        err_obj = data.get('error')
        if err_obj:
            msg = err_obj.get('message') if isinstance(err_obj, dict) else str(err_obj)
            raise ConnectorError('Connector returned an error: %s' % (msg or 'unknown'))
        for alt in ('transcript', 'result'):
            if isinstance(data.get(alt), str):
                return data[alt].strip()
        return ''
    return ''


def connector_selftest(url, model='', api_key='', lang='', timeout=20.0):
    """Send a short silent clip through the endpoint; returns (ok, message, seconds)."""
    t0 = time.monotonic()
    try:
        connector_transcribe(np.zeros(int(CONNECTOR_PROBE_S * 16000), dtype=np.float32),
                             url=url, model=model, api_key=api_key, lang=lang, timeout=timeout)
    except Exception as e:
        return False, str(e), time.monotonic() - t0
    return True, '', time.monotonic() - t0


def conn_models_probe(url, api_key='', timeout=6.0):
    """Quick live check for an OpenAI-compatible endpoint: GET /v1/models.

    Any HTTP reply proves the endpoint is reachable, so a 401 or 404 counts as
    live; only connection-level failures are offline. Returns (live, detail, seconds).
    """
    t0 = time.monotonic()
    ok, norm, err = _validate_connector_url(url)
    if not ok:
        return False, err or 'Enter an endpoint URL', 0.0
    parts = urllib.parse.urlsplit(norm)
    root = urllib.parse.urlunsplit((parts.scheme, parts.netloc, '/v1/models', '', ''))
    headers = {'Accept': 'application/json', 'User-Agent': 'ZeroKeys/1.0'}
    key = str(api_key or '').strip()
    if key:
        headers['Authorization'] = 'Bearer ' + key
    req = urllib.request.Request(root, headers=headers, method='GET')
    opener = (urllib.request.build_opener(urllib.request.ProxyHandler({}))
              if _connector_bypass_proxy(parts.hostname) else urllib.request.build_opener())
    try:
        with opener.open(req, timeout=float(timeout)) as resp:
            resp.read(2048)
        live, detail = True, ''
    except urllib.error.HTTPError as e:
        live, detail = True, 'HTTP %s' % e.code
    except urllib.error.URLError as e:
        reason = getattr(e, 'reason', e)
        if isinstance(reason, (TimeoutError, socket.timeout)):
            live, detail = False, 'timed out'
        else:
            live, detail = False, 'could not reach %s' % (parts.hostname or 'endpoint')
    except (TimeoutError, socket.timeout):
        live, detail = False, 'timed out'
    except OSError as e:
        live, detail = False, str(e) or 'could not connect'
    except Exception as e:
        live, detail = False, str(e)
    return live, detail, time.monotonic() - t0

HOTKEY_PRESETS = {
    'Alt+X': (0x0001, 0x58),
    'Ctrl+Shift+V': (0x0002 | 0x0004, 0x56),
    'Ctrl+Win+V': (0x0002 | 0x0008, 0x56),
    'Ctrl+Alt+V': (0x0002 | 0x0001, 0x56),
    'Ctrl+Shift+Space': (0x0002 | 0x0004, 0x20),
    'Ctrl+Win+Space': (0x0002 | 0x0008, 0x20),
    'Win+Shift+V': (0x0008 | 0x0004, 0x56),
}

TRANSCRIPTION_MODELS = [
    'tiny.en', 'base.en', 'small.en', 'medium.en', 'large-v3',
    'tiny', 'base', 'small', 'medium', 'large-v3',
    'distil-small.en', 'distil-medium.en', 'distil-large-v3',
    'shruti-hi',
]

GGUF_MODELS = {
    'llama3.2:3b': ('Llama-3.2-3B-Instruct-Q4_K_M.gguf',
                     'https://huggingface.co/bartowski/Llama-3.2-3B-Instruct-GGUF/resolve/main/Llama-3.2-3B-Instruct-Q4_K_M.gguf'),
    'llama3.2:1b': ('Llama-3.2-1B-Instruct-Q4_K_M.gguf',
                     'https://huggingface.co/bartowski/Llama-3.2-1B-Instruct-GGUF/resolve/main/Llama-3.2-1B-Instruct-Q4_K_M.gguf'),
    'phi3:mini': ('Phi-3-mini-4k-instruct-q4.gguf',
                   'https://huggingface.co/microsoft/Phi-3-mini-4k-instruct-gguf/resolve/main/Phi-3-mini-4k-instruct-q4.gguf'),
}
POLISH_MODEL_LABELS = {'phi3:mini': 'Phi-3 Mini', 'llama3.2:3b': 'Llama 3.2 3B', 'llama3.2:1b': 'Llama 3.2 1B', 'gemma2:2b': 'Gemma 2 2B'}

AUTOSTART_KEY = r'Software\Microsoft\Windows\CurrentVersion\Run'

def autostart_set(exe_path, enable):
    try:
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY, 0, winreg.KEY_SET_VALUE)
        if enable:
            winreg.SetValueEx(k, 'ZeroKeys', 0, winreg.REG_SZ, str(exe_path))
        else:
            try: winreg.DeleteValue(k, 'ZeroKeys')
            except: pass
        winreg.CloseKey(k)
    except: pass

def autostart_get():
    try:
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY, 0, winreg.KEY_READ)
        v, _ = winreg.QueryValueEx(k, 'ZeroKeys')
        winreg.CloseKey(k)
        return v and Path(v).exists()
    except: return False

def single_instance_check():
    kernel32 = ctypes.windll.kernel32
    kernel32.SetLastError(0)
    kernel32.CreateMutexW(None, False, 'ZeroKeysAppMutex')
    return kernel32.GetLastError() != 183


class Config:
    def __init__(self):
        self.data = dict(DEFAULT_CONFIG)
        if CONFIG_FILE.exists():
            try:
                d = json.loads(CONFIG_FILE.read_text())
                for k in DEFAULT_CONFIG:
                    if k in d:
                        self.data[k] = d[k]
            except:
                self.save()
        # Custom connector settings: normalise types and drop a broken/empty
        # custom selection back to the built-in model so startup stays usable.
        d = self.data
        if d.get('connector_mode') not in CONNECTOR_MODES:
            d['connector_mode'] = 'builtin'
        if d.get('connector_kind') not in CONNECTOR_KINDS:
            d['connector_kind'] = 'local'
        if d.get('connector_provider') not in CONNECTOR_PROVIDER_KEYS:
            d['connector_provider'] = 'custom'
        for _k in ('connector_url', 'connector_model', 'connector_api_key'):
            _v = d.get(_k, '')
            d[_k] = str(_v).strip() if _v is not None else ''
        d['connector_live'] = bool(d.get('connector_live', True))
        if d['connector_mode'] == 'custom':
            _ok, _norm, _err = _validate_connector_url(d['connector_url'])
            if _ok:
                d['connector_url'] = _norm
            else:
                d['connector_mode'] = 'builtin'
        # English-only built-in models cannot speak हिन्दी or auto-detect: keep the
        # saved language coherent with the model (older configs may hold lang=auto/hi).
        # A custom connector is treated as multilingual, so it keeps its language.
        if not _connector_active(d) and not _model_is_multilingual(d.get('model')):
            d['lang'] = 'en'
        self._find_preset_name()

    def _find_preset_name(self):
        m, v = self.data['hotkey_mod'], self.data['hotkey_vk']
        for name, (pm, pv) in HOTKEY_PRESETS.items():
            if pm == m and pv == v:
                self.hotkey_name = name
                return
        self.hotkey_name = f'Custom (mod={m}, vk={v})'

    def save(self):
        CONFIG_FILE.write_text(json.dumps(self.data, indent=2))
        self._find_preset_name()

    def __getitem__(self, k):
        return self.data[k]

    def __setitem__(self, k, v):
        self.data[k] = v


class Recorder:
    def __init__(self, cfg):
        self.cfg = cfg
        self.buf, self.is_rec, self.stream = [], False, None
        self.wave_audio = []
        self._wave_lock = threading.Lock()
        self.stream_session = None

    def _cb(self, indata, frames, time_info, status):
        if self.is_rec:
            self.buf.append(indata.copy())
            with self._wave_lock:
                self.wave_audio.append(indata.copy())
                if len(self.wave_audio) > 60:
                    self.wave_audio.pop(0)
            sess = self.stream_session
            if sess is not None:
                try:
                    sess.feed(indata)
                except Exception:
                    pass

    def toggle(self):
        if self.is_rec:
            self.is_rec = False
            if self.stream:
                self.stream.stop(); self.stream.close(); self.stream = None
            if not self.buf:
                return None
            a = np.concatenate(self.buf, axis=0).flatten()
            self.buf = []
            return a
        self.buf, self.is_rec = [], True
        with self._wave_lock:
            self.wave_audio = []
        device = self.cfg['device']
        self.stream = sd.InputStream(samplerate=16000, channels=1, dtype='float32',
                                      callback=self._cb, device=device)
        self.stream.start()
        return True


def _stream_profile(model, connector=False):
    """Chunking profile for live transcription, matched to the model's speed."""
    if connector:
        return 'fast'   # short chunks suit network endpoints best
    if _model_is_shruti(model):
        return 'fast'
    speed = MODEL_INFO.get(model, {}).get('speed', 'Balanced')
    if speed in ('Fastest', 'Fast'):
        return 'fast'
    if speed == 'Balanced':
        return 'mid'
    return 'slow'


class StreamDictation:
    """Chunked live transcription for long dictation.

    Microphone audio is fed from the recorder callback while the user speaks.
    A worker thread cuts finished utterances at natural pauses (or, for
    unbroken speech, at the quietest frame near a length cap) and transcribes
    each chunk in the background, so when recording stops only the last tail
    is still left to decode. Chunks queued behind a busy decoder are merged
    so slower speech models never build up a backlog.

    `fast` models (Shruti, tiny/base) close a chunk at the first pause and
    flush a short tail; slower Whisper models wait for longer stretches so
    each decode is worth its fixed 30-second-window cost.
    """
    RATE = 16000
    FRAME = 480                 # 30 ms analysis frame
    HISTORY_FRAMES = 100        # 3 s loudness window for the noise/peak gate
    NOISE_WARMUP_FRAMES = 20    # 0.6 s of context before the noise gate kicks in
    NOISE_MULT = 2.0            # speech clears the local noise floor by ~6 dB
    PEAK_RATIO = 0.16           # ... and sits above 16% of the loudest frame
    ABS_ACTIVE = 0.0035         # near-silent mic floors are never speech
    MIN_SPEECH_FRAMES = 4       # >=120 ms of speech-like frames to transcribe
    MIN_CHUNK_S = 0.25          # skip sub-word blips
    PREROLL_FRAMES = 4          # 120 ms lead-in kept before the first speech frame
    PROFILES = {
        # profile: (min_emit_s, max_chunk_s, pause_s, search_s, coalesce_s)
        'fast': (0.25, 10.0, 0.39, 2.5, 12.0),
        'mid':  (8.0, 14.0, 0.39, 2.5, 20.0),
        'slow': (16.0, 28.0, 0.45, 3.0, 30.0),
    }

    def __init__(self, transcribe, on_progress=None, profile='fast'):
        self._transcribe = transcribe
        self._on_progress = on_progress
        min_emit_s, max_chunk_s, pause_s, search_s, coalesce_s = \
            self.PROFILES.get(profile, self.PROFILES['fast'])
        to_frames = lambda s: max(1, int(round(s * self.RATE / self.FRAME)))
        self._min_emit_frames = to_frames(min_emit_s)
        self._max_chunk_frames = to_frames(max_chunk_s)
        self._pause_frames = to_frames(pause_s)
        self._search_frames = to_frames(search_s)
        self._coalesce_frames = to_frames(coalesce_s)
        self._cond = threading.Condition()
        self._inbox = []
        self._fed = 0
        self._stopping = False
        self._aborted = False
        self._failed = False      # decode failed mid-recording: stop taking audio
        self._on_done = None
        self._parts = []
        self._pending = np.empty(0, dtype=np.float32)
        self._ready = []          # frame lists waiting for the decoder
        self._recent = []         # trailing RMS values (noise / peak gate)
        self._warmup = []         # (frame, rms) held until the gate calibrates
        self._preroll = []        # recent idle (frame, rms) before speech starts
        self._seeded = False      # noise gate calibrated after the warm-up
        self._reset_chunk()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    # ---- public API (feed runs on the audio callback thread) ---------------
    @property
    def fed_samples(self):
        return self._fed

    @property
    def alive(self):
        return self._thread.is_alive()

    def feed(self, block):
        try:
            arr = np.asarray(block, dtype=np.float32).reshape(-1)
        except Exception:
            return
        if arr.size == 0:
            return
        with self._cond:
            if self._stopping or self._aborted or self._failed:
                return
            self._inbox.append(arr.copy())
            self._fed += arr.size
            self._cond.notify()

    def finish(self, on_done):
        """Recording ended: transcribe whatever is left, then call on_done(text, error)."""
        with self._cond:
            if self._stopping:
                return
            self._on_done = on_done
            self._stopping = True
            self._cond.notify_all()

    def abort(self):
        """Drop this recording without a result (new recording started, no audio)."""
        with self._cond:
            self._aborted = True
            self._stopping = True
            self._cond.notify_all()

    # ---- worker -------------------------------------------------------------
    def _run(self):
        err = None
        try:
            while True:
                with self._cond:
                    while not self._inbox and not self._stopping and not self._aborted:
                        self._cond.wait(0.25)
                    if self._aborted:
                        return
                    blocks = self._inbox
                    self._inbox = []
                    stopping = self._stopping
                if blocks:
                    if self._pending.size:
                        blocks = [self._pending] + blocks
                    data = np.concatenate(blocks)
                    full = (data.size // self.FRAME) * self.FRAME
                    self._pending = data[full:].copy()
                    for off in range(0, full, self.FRAME):
                        if self._aborted:
                            return
                        self._ingest(data[off:off + self.FRAME])
                if stopping:
                    if self._pending.size and not self._aborted:
                        pad = np.zeros(self.FRAME - self._pending.size, dtype=np.float32)
                        frame = np.concatenate([self._pending, pad])[:self.FRAME]
                        self._pending = np.empty(0, dtype=np.float32)
                        self._ingest(frame)
                    if not self._aborted:
                        self._flush_tail()
                        self._decode_ready()
                    break
                self._decode_ready()
        except Exception as e:
            err = e
        with self._cond:
            if err is not None and not self._aborted and self._on_done is None:
                # A chunk failed while the user is still speaking. Drop further
                # audio (the app falls back to the full recording) and stay
                # alive so finish() or abort() arriving later still completes.
                self._failed = True
                while self._on_done is None and not self._aborted:
                    self._cond.wait(0.25)
            aborted = self._aborted
            cb = self._on_done
        if aborted or cb is None:
            return
        text = '' if err is not None else ' '.join(p for p in self._parts if p)
        try:
            cb(text, err)
        except Exception:
            pass

    # ---- decoding -----------------------------------------------------------
    def _decode_ready(self):
        while self._ready:
            if self._aborted:
                return
            frames = self._ready.pop(0)
            if self._ready:
                # The decoder is behind: fold queued chunks into one pass so a
                # slow model doesn't fall further behind real time.
                frames = list(frames)
                while self._ready and len(frames) + len(self._ready[0]) <= self._coalesce_frames:
                    frames.extend(self._ready.pop(0))
            self._emit_frames(frames)

    def _emit_frames(self, frames):
        if not frames or self._aborted:
            return
        audio = frames[0] if len(frames) == 1 else np.concatenate(frames)
        if audio.size < int(self.MIN_CHUNK_S * self.RATE):
            return
        text = self._transcribe(audio)
        if self._aborted:
            return
        text = str(text or '').strip()
        if text:
            self._parts.append(text)
            if self._on_progress is not None:
                try:
                    self._on_progress(' '.join(self._parts), len(self._parts))
                except Exception:
                    pass

    # ---- segmentation -------------------------------------------------------
    def _reset_chunk(self):
        self._frames = []
        self._rms = []
        self._active = []
        self._silent_run = 0
        self._speech_frames = 0
        self._last_speech = 0
        self._holding = False     # closed at a pause, waiting for more speech

    def _threshold(self, force_gate=False):
        peak = max(self._recent) if self._recent else 0.0
        gate = 0.0
        if self._recent and (force_gate or len(self._recent) >= self.NOISE_WARMUP_FRAMES):
            if len(self._recent) >= 4:
                gate = float(np.percentile(self._recent, 20)) * self.NOISE_MULT
        return max(self.ABS_ACTIVE, gate, peak * self.PEAK_RATIO)

    def _seed_warmup(self, force_gate=False):
        """Classify the frames held during warm-up once the noise gate is ready."""
        self._seeded = True
        pending, self._warmup = self._warmup, []
        if not pending:
            return
        th = self._threshold(force_gate)
        for frame, rms in pending:
            self._append(frame, rms, rms >= th)

    def _ingest(self, frame):
        frame = np.array(frame, dtype=np.float32, copy=True)
        rms = float(np.sqrt(np.mean(np.square(frame, dtype=np.float64))))
        self._recent.append(rms)
        if len(self._recent) > self.HISTORY_FRAMES:
            self._recent.pop(0)
        if not self._seeded:
            self._warmup.append((frame, rms))
            if len(self._recent) >= self.NOISE_WARMUP_FRAMES:
                self._seed_warmup()
            return
        self._append(frame, rms, rms >= self._threshold())

    def _append(self, frame, rms, active):
        if not self._frames:
            if not active:
                self._preroll.append((frame, rms))
                if len(self._preroll) > self.PREROLL_FRAMES:
                    self._preroll.pop(0)
                return
            # Start the chunk with a little quiet lead-in so the first
            # consonant isn't clipped at the onset.
            for p_frame, p_rms in self._preroll:
                self._frames.append(p_frame)
                self._rms.append(p_rms)
                self._active.append(False)
            self._preroll = []
        elif self._holding:
            if not active:
                return
            self._holding = False
        self._frames.append(frame)
        self._rms.append(rms)
        self._active.append(active)
        if active:
            self._speech_frames += 1
            self._last_speech = len(self._frames)
            self._silent_run = 0
        else:
            self._silent_run += 1
        n = len(self._frames)
        if self._silent_run >= self._pause_frames:
            if self._speech_frames < self.MIN_SPEECH_FRAMES:
                self._reset_chunk()           # noise blip or pure silence
            elif n >= self._min_emit_frames:
                self._ready.append(self._take_chunk())
            else:
                # Keep the closed utterance; idle frames are dropped until
                # speech resumes so short phrases batch up without silence.
                keep = min(n, self._last_speech + self._pause_frames)
                self._trim(keep)
                self._holding = True
            return
        if n >= self._max_chunk_frames:
            self._cut_long()

    def _trim(self, keep):
        if keep < len(self._frames):
            del self._frames[keep:]
            del self._rms[keep:]
            del self._active[keep:]

    def _take_chunk(self):
        # Keep the speech plus the pause that closed it; drop extra quiet tail.
        keep = min(len(self._frames), max(self._last_speech, 1) + self._pause_frames)
        frames = self._frames[:keep]
        self._reset_chunk()
        return frames

    def _restore(self, frames, rms, active):
        speech = sum(1 for a in active if a)
        if not frames or speech == 0:
            if frames:
                for f, r in zip(frames[-self.PREROLL_FRAMES:], rms[-self.PREROLL_FRAMES:]):
                    self._preroll.append((f, r))
                if len(self._preroll) > self.PREROLL_FRAMES:
                    del self._preroll[:-self.PREROLL_FRAMES]
            self._reset_chunk()
            return
        self._frames = list(frames)
        self._rms = list(rms)
        self._active = list(active)
        self._speech_frames = speech
        self._last_speech = max(i + 1 for i, a in enumerate(self._active) if a)
        run = 0
        for a in reversed(self._active):
            if a:
                break
            run += 1
        self._silent_run = run
        self._holding = False

    def _cut_long(self):
        if self._speech_frames < self.MIN_SPEECH_FRAMES:
            self._reset_chunk()
            return
        n = len(self._frames)
        search = min(n, self._search_frames)
        lo = n - search
        k = lo + int(np.argmin(self._rms[lo:n]))
        cut = k + 1
        if cut >= n:
            self._ready.append(self._take_chunk())
            return
        head = self._frames[:cut]
        rest_frames = self._frames[cut:]
        rest_rms = self._rms[cut:]
        rest_active = self._active[cut:]
        self._reset_chunk()
        self._ready.append(head)
        self._restore(rest_frames, rest_rms, rest_active)

    def _flush_tail(self):
        if not self._seeded:
            if self._warmup:
                self._seed_warmup(force_gate=True)
            else:
                return
        if not self._frames:
            return
        if self._speech_frames >= self.MIN_SPEECH_FRAMES:
            self._ready.append(self._take_chunk())
        else:
            self._reset_chunk()


# ---- Speech model files, cache checks and download progress ----------------
MODEL_REPOS = {
    'tiny': 'Systran/faster-whisper-tiny',
    'tiny.en': 'Systran/faster-whisper-tiny.en',
    'base': 'Systran/faster-whisper-base',
    'base.en': 'Systran/faster-whisper-base.en',
    'small': 'Systran/faster-whisper-small',
    'small.en': 'Systran/faster-whisper-small.en',
    'medium': 'Systran/faster-whisper-medium',
    'medium.en': 'Systran/faster-whisper-medium.en',
    'large-v3': 'Systran/faster-whisper-large-v3',
    'distil-small.en': 'Systran/faster-distil-whisper-small.en',
    'distil-medium.en': 'Systran/faster-distil-whisper-medium.en',
    'distil-large-v3': 'Systran/faster-distil-whisper-large-v3',
}
MODEL_FILES = ['config.json', 'preprocessor_config.json', 'model.bin', 'tokenizer.json', 'vocabulary.*']
_MIN_DOWNLOAD_TOTAL = 4_000_000  # ignore metadata files (a few KB) before the weights register
_MODEL_READY_CACHE = {}

# Shruti (Udgam Labs, Apache-2.0) is a small Hindi + Hinglish speech model on the
# Cactus Whistle architecture, run through ONNX Runtime. It is not Whisper, so it
# ships as a separate engine option next to the faster-whisper models.
SHRUTI_MODELS = {
    'shruti-hi': {'repo': 'udgamlabs/Shruti-ONNX', 'rel': 'hi/onnx', 'lang': 'hi', 'variant': '4bit'},
}
SHRUTI_FILES = ('frontend.onnx', 'encoder.onnx', 'decoder.onnx', 'shruti.json')


def _model_is_shruti(model):
    return model in SHRUTI_MODELS


def _model_repo_id(model):
    try:
        from faster_whisper.utils import _MODELS as _FW_MODELS
        rid = _FW_MODELS.get(model)
        if rid:
            return rid
    except Exception:
        pass
    return MODEL_REPOS.get(model, f'Systran/faster-whisper-{model}')


def _find_cached_shruti(model):
    """Snapshot path when every Shruti ONNX file for `model` is on disk, else None."""
    spec = SHRUTI_MODELS.get(model)
    if spec is None:
        return None
    try:
        from huggingface_hub import snapshot_download
        path = snapshot_download(spec['repo'], local_files_only=True,
                                 allow_patterns=[spec['rel'] + '/*'])
    except Exception:
        return None
    if not isinstance(path, str) or not path:
        return None
    folder = os.path.join(path, *spec['rel'].split('/'))
    if not all(os.path.isfile(os.path.join(folder, f)) for f in SHRUTI_FILES):
        return None
    return path


def find_cached_model(model):
    """Local snapshot path when every required model file is on disk, else None."""
    try:
        cached = _MODEL_READY_CACHE.get(model)
        if cached:
            return cached
    except Exception:
        pass
    if _model_is_shruti(model):
        path = _find_cached_shruti(model)
        if path:
            _MODEL_READY_CACHE[model] = path
        return path
    try:
        from huggingface_hub import snapshot_download
        path = snapshot_download(_model_repo_id(model), local_files_only=True,
                                 allow_patterns=MODEL_FILES)
    except Exception:
        return None
    if isinstance(path, str) and path:
        _MODEL_READY_CACHE[model] = path
        return path
    return None


def model_downloaded(model):
    return find_cached_model(model) is not None


def _fmt_bytes(n):
    try:
        n = float(n or 0)
    except Exception:
        return '—'
    if n >= 1e9:
        return f'{n / 1e9:.2f} GB'
    if n >= 1e6:
        return f'{n / 1e6:.1f} MB' if n < 1e8 else f'{n / 1e6:.0f} MB'
    if n >= 1e3:
        return f'{n / 1e3:.0f} KB'
    return f'{max(0, int(n))} B'


# ---- Microphone picker: real microphones only ------------------------------
# sounddevice lists every PortAudio endpoint: outputs, mapper pseudo-devices,
# loopback inputs and the same physical mic once per host API (MME/DirectSound/
# WASAPI/WDM-KS). Show only real microphones, one row per device, preferring
# the host APIs that reliably open at 16 kHz mono on Windows.
_DEVICE_HOSTAPI_RANK = (('mme', 0), ('directsound', 1), ('wasapi', 2))
_DEVICE_SKIP_HOSTAPIS = ('wdm-ks',)  # kernel-streaming endpoints often fail to open at 16 kHz
_DEVICE_PSEUDO_NAMES = ('microsoft sound mapper', 'primary sound capture', 'sound mapper',
                        'primary capture', 'wave mapper', 'primary sound driver')
_DEVICE_LOOPBACK_HINTS = ('stereo mix', 'stereomix', 'mixage stéréo', 'what u hear',
                          'what you hear', 'wave out mix', 'waveout mix', 'loopback')


def _clean_device_name(name):
    return ' '.join(str(name or '').split())


def _hostapi_rank(api_name):
    low = str(api_name or '').lower()
    if any(skip in low for skip in _DEVICE_SKIP_HOSTAPIS):
        return None
    for key, rank in _DEVICE_HOSTAPI_RANK:
        if key in low:
            return rank
    return 3  # ASIO / other specialist API: keep, but after the safe defaults


def _is_real_microphone(name):
    low = _clean_device_name(name).lower()
    if not low:
        return False
    if any(p in low for p in _DEVICE_PSEUDO_NAMES):
        return False
    if any(h in low for h in _DEVICE_LOOPBACK_HINTS):
        return False
    return True


def _list_input_devices():
    """Curated [(sd_index, cleaned_name)] for the microphone picker.

    Drops outputs, mapper pseudo-devices and loopback inputs, ignores WDM-KS,
    and de-duplicates the same mic exposed by several host APIs. If filtering
    would leave nothing on an unusual setup, falls back to every unique input
    device so the user still has a choice.
    """
    try:
        devs = list(sd.query_devices())
        apis = list(sd.query_hostapis())
    except Exception:
        return []

    def _api_name(d):
        try:
            return str(apis[int(d.get('hostapi', 0))].get('name', ''))
        except Exception:
            return ''

    raw_inputs = []
    for i, d in enumerate(devs):
        try:
            if int(d.get('max_input_channels') or 0) <= 0:
                continue
        except Exception:
            continue
        name = _clean_device_name(d.get('name'))
        if not name:
            continue
        raw_inputs.append((i, name, _api_name(d)))

    picked = {}
    order = []
    for i, name, api in raw_inputs:
        if not _is_real_microphone(name):
            continue
        rank = _hostapi_rank(api)
        if rank is None:
            continue
        key = name.casefold()
        cur = picked.get(key)
        if cur is None:
            picked[key] = (rank, i, name)
            order.append(key)
        elif rank < cur[0]:
            picked[key] = (rank, i, name)

    if picked:
        return [(picked[k][1], picked[k][2]) for k in order]

    seen = set()
    fallback = []
    for i, name, api in raw_inputs:
        key = name.casefold()
        if key in seen:
            continue
        seen.add(key)
        fallback.append((i, name))
    return fallback


def _make_download_tqdm(progress_cb):
    """tqdm_class for huggingface_hub.snapshot_download that reports aggregate bytes.

    snapshot_download creates two top-level byte bars: "Reconstructing (incomplete
    total...)" (bytes written to disk — arrives in a few big jumps) and
    "Downloading bytes" (network bytes — updates smoothly). Prefer the transfer
    bar for live progress and fall back to reconstruction when it is absent.
    """
    lock = threading.Lock()
    state = {'bytes': (0, 0), 'transfer': (0, 0), 'last': 0.0}
    roles = {'bytes_seen': False}

    class _ProgressBar:
        def __init__(self, *args, **kwargs):
            self.desc = str(kwargs.get('desc') or '')
            self.total = int(kwargs.get('total') or 0)
            self.n = int(kwargs.get('initial') or 0)
            low = self.desc.lower()
            if 'reconstruct' in low or 'incomplete' in low:
                self._role = 'bytes'
                roles['bytes_seen'] = True
            elif 'download' in low:
                self._role = 'transfer'
            elif 'fetch' in low:
                self._role = 'files'
            elif kwargs.get('unit') == 'B' and not roles['bytes_seen']:
                self._role = 'bytes'
                roles['bytes_seen'] = True
            elif kwargs.get('unit') == 'B':
                self._role = 'transfer'
            else:
                self._role = 'files'

        def update(self, n=1):
            try:
                self.n += int(n)
            except Exception:
                return
            if self._role not in ('bytes', 'transfer'):
                return
            now = time.monotonic()
            with lock:
                state[self._role] = (self.n, self.total)
                t_done, t_total = state['transfer']
                done, total = (t_done, t_total) if t_total else state['bytes']
                if now - state['last'] < 0.05:
                    return
                state['last'] = now
            try:
                progress_cb(done, total)
            except Exception:
                pass

        def refresh(self):
            pass

        def set_description(self, desc=None, refresh=True):
            if desc is not None:
                self.desc = str(desc)

        def set_description_str(self, desc=None, refresh=True):
            if desc is not None:
                self.desc = str(desc)

        def set_postfix_str(self, *a, **k):
            pass

        def set_transfer_postfix_str(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def close(self):
            pass

        @property
        def format_dict(self):
            return {'rate': None}

    return _ProgressBar


def download_model_with_progress(model, progress_cb):
    """Download a speech model snapshot (Whisper or Shruti) into the Hugging Face cache, reporting byte progress."""
    from huggingface_hub import snapshot_download
    spec = SHRUTI_MODELS.get(model)
    if spec is not None:
        repo_id, patterns = spec['repo'], [spec['rel'] + '/*']
    else:
        repo_id, patterns = _model_repo_id(model), MODEL_FILES
    last = {'total': 0}

    def _cb(done, total):
        try:
            done, total = int(done or 0), int(total or 0)
        except Exception:
            return
        if total:
            last['total'] = max(last['total'], total)
        # Tiny totals are just config/tokenizer files; keep the loader indeterminate
        # until the bar covers the model weights so it never flashes "100%".
        if total and total < _MIN_DOWNLOAD_TOTAL:
            return
        try:
            progress_cb(done, total)
        except Exception:
            pass

    path = snapshot_download(repo_id, allow_patterns=patterns,
                             tqdm_class=_make_download_tqdm(_cb))
    if last['total']:
        try:
            progress_cb(last['total'], last['total'])
        except Exception:
            pass
    path = str(path)
    if path:
        _MODEL_READY_CACHE[model] = path
    return path


def _load_shruti(model, path):
    """Load a Shruti ONNX snapshot (Hindi + Hinglish; separate engine from Whisper)."""
    spec = SHRUTI_MODELS[model]
    try:
        from shruti_onnx import Shruti
    except ImportError as e:
        raise RuntimeError('Shruti needs the shruti-onnx package — run: pip install shruti-onnx') from e
    return Shruti.load(spec['lang'], spec['variant'], model=str(path))


def _cpu_threads():
    """Physical core count for CTranslate2 (SMT threads slow int8 Whisper down)."""
    try:
        k32 = ctypes.windll.kernel32
        size = ctypes.wintypes.DWORD(0)
        k32.GetLogicalProcessorInformationEx(0, None, ctypes.byref(size))
        if size.value:
            buf = ctypes.create_string_buffer(size.value)
            if k32.GetLogicalProcessorInformationEx(0, buf, ctypes.byref(size)):
                raw, off, cores = buf.raw, 0, 0
                while off + 8 <= size.value:
                    rel, rec_size = struct.unpack_from('<II', raw, off)
                    if rec_size < 8:
                        break
                    if rel == 0:        # RelationProcessorCore
                        cores += 1
                    off += rec_size
                if cores:
                    return min(8, cores)
    except Exception:
        pass
    return max(1, min(8, os.cpu_count() or 2))


class Transcriber:
    def __init__(self, cfg):
        self.cfg = cfg
        self.model = None
        self.model_name = None
        self.loaded = False

    def load_model(self, model, progress=None):
        """Download (if needed) and load `model`, returning a ready speech model."""
        cb = progress or (lambda *a, **k: None)
        cb('checking')
        path = find_cached_model(model)
        if not path:
            cb('downloading', 0, 0)
            path = download_model_with_progress(model, lambda done, total: cb('downloading', done, total))
        cb('loading')
        if _model_is_shruti(model):
            return _load_shruti(model, path)
        return WhisperModel(path or model, device='cpu', compute_type='int8',
                            cpu_threads=_cpu_threads())

    def use_model(self, model, model_obj):
        self.model = model_obj
        self.model_name = model
        self.loaded = True

    def ensure(self, progress=None, model=None):
        model = model or self.cfg['model']
        wm = self.load_model(model, progress)
        self.use_model(model, wm)
        return wm

    @property
    def using_connector(self):
        return _connector_ready(self.cfg)

    def _connector_transcribe(self, audio):
        return connector_transcribe(audio, **_connector_params(self.cfg))

    def transcribe(self, audio):
        if _connector_active(self.cfg):
            return self._connector_transcribe(audio)
        if not self.loaded:
            return ''
        if _model_is_shruti(self.model_name or self.cfg['model']):
            # Shruti returns {"text", "language", "tokens"} and has no punctuation;
            # "cut" drops repeated-token loops, which its 4-bit build can fall into.
            res = self.model.transcribe(audio, language=self._lang(), loops='cut') or {}
            return str(res.get('text') or '').strip()
        segs, _ = self.model.transcribe(audio, beam_size=1, language=self._lang())
        return ''.join(s.text for s in segs).strip()

    def transcribe_chunk(self, audio):
        """Transcribe one live-streaming chunk.

        Same accuracy settings as `transcribe`, with greedy temperature only.
        Whisper's default fallback retries a hard chunk at up to six
        temperatures with multiple samples, which can stall a live stream for
        minutes; a single decode keeps latency bounded. Normal chunks already
        pass on the first try, so their output is unchanged.
        """
        if _connector_active(self.cfg):
            return self._connector_transcribe(audio)
        if not self.loaded:
            return ''
        if _model_is_shruti(self.model_name or self.cfg['model']):
            res = self.model.transcribe(audio, language=self._lang(), loops='cut') or {}
            return str(res.get('text') or '').strip()
        segs, _ = self.model.transcribe(audio, beam_size=1, language=self._lang(),
                                        temperature=0.0)
        return ''.join(s.text for s in segs).strip()

    def _lang(self):
        """Fixed language code, or None for auto-detect (multilingual models only)."""
        if not _model_is_multilingual(self.cfg['model']):
            return 'en'
        lang = self.cfg['lang']
        return lang if lang in ('en', 'hi') else None


def rule_clean(text, aggressive=False):
    t = re.sub(r'\b(um+|uh+|like|you know|sort of|kind of|i mean|actually|basically|literally|honestly|right|so)\b', '', text, flags=re.I)
    if aggressive:
        t = re.sub(r'\b(supposed to|going to|want to|need to|have to|got to)\b',
                   lambda m: {'supposed to': 'supposed to', 'going to': 'gonna',
                              'want to': 'wanna', 'need to': 'need to',
                              'have to': 'have to', 'got to': 'gotta'}.get(m.group(), m.group()), t, flags=re.I)
    t = re.sub(r'\s+', ' ', t).strip()
    if t and t[-1] not in '.!?':
        t += '.'
    return t[0].upper() + t[1:] if t else t


class Polisher:
    def __init__(self, cfg, status_cb=None):
        self.cfg = cfg
        self.status = status_cb or (lambda x: None)
        self.ollama_ok = False
        self.llm = None
        self.model_path = None
        # Live state of the model this engine is fetching, so the settings UI can
        # show it while a dictation is running (like the speech-model download).
        self.progress = None
        threading.Thread(target=self._ollama_init, daemon=True).start()

    def _ollama_init(self):
        try:
            r = subprocess.run(['ollama', 'list'], capture_output=True, text=True, timeout=5)
            self.ollama_ok = r.returncode == 0
        except: self.ollama_ok = False

    def _set_progress(self, mode, phase, model, detail=''):
        self.progress = {'mode': mode, 'phase': phase, 'model': model, 'detail': detail}

    def validate_polish_model(self, mode=None, model=None):
        """Is the polish model already available? Returns (chip, note, dot, busy)."""
        mode = mode if mode is not None else self.cfg.get('polish_mode', 'auto')
        model = model if model is not None else self.cfg.get('polish_model', '')
        return _polish_model_state(mode, model, self)

    def ensure_ollama_model(self, name, progress_cb=None):
        if not self.ollama_ok:
            if progress_cb is not None:
                try:
                    progress_cb('error', 0, 0)
                except Exception:
                    pass
            return False
        try:
            r = subprocess.run(['ollama', 'list'], capture_output=True, text=True, timeout=10)
            if name in r.stdout:
                if progress_cb is not None:
                    try:
                        progress_cb('ready', 100, 100)
                    except Exception:
                        pass
                return True
            self._set_progress('ollama', 'pulling', name,
                               f'{POLISH_MODEL_LABELS.get(name, name)} · pulled by Ollama')
            self.status(f'Downloading {name} via Ollama...')
            if progress_cb is not None:
                try:
                    progress_cb('downloading', 0, 0)
                except Exception:
                    pass
            proc = subprocess.Popen(['ollama', 'pull', '--format', 'json', name],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except Exception:
                    continue
                status = data.get('status')
                if status == 'pulling':
                    total = int(data.get('total') or 0)
                    completed = int(data.get('completed') or 0)
                    if progress_cb is not None and total > 0:
                        try:
                            progress_cb('downloading', completed, total)
                        except Exception:
                            pass
                elif status == 'success':
                    if progress_cb is not None:
                        try:
                            progress_cb('ready', 100, 100)
                        except Exception:
                            pass
            proc.wait()
            self.progress = None
            return True
        except:
            self.progress = None
            if progress_cb is not None:
                try:
                    progress_cb('error', 0, 0)
                except Exception:
                    pass
            return False

    def _ollama_polish(self, text, model):
        import ollama
        prompt = f"""Polish this voice transcription for readability:
- Remove filler words (um, uh, like, you know)
- Fix punctuation and capitalization
- Restructure awkward sentences
- Keep all meaning and details
Output only the polished text.

Input: {text}
Polished:"""
        resp = ollama.generate(model=model, prompt=prompt, options={'num_predict': 512, 'temperature': 0.3})
        return resp['response'].strip().strip('"\'')

    def _ensure_bundled(self, model_name, progress_cb=None):
        if model_name not in GGUF_MODELS:
            return False
        fname, url = GGUF_MODELS[model_name]
        self.model_path = MODELS_DIR / fname
        if self.model_path.exists():
            if progress_cb is not None:
                try:
                    progress_cb('ready', 100, 100)
                except Exception:
                    pass
            return True
        label = POLISH_MODEL_LABELS.get(model_name, model_name)
        self._set_progress('bundled', 'downloading', model_name,
                           f'{label} · {fname}')
        self.status(f'Downloading {label} (~1.5-2.5GB)...')
        if progress_cb is not None:
            try:
                progress_cb('downloading', 0, 0)
            except Exception:
                pass
        try:
            from huggingface_hub import snapshot_download
            repo = '/'.join(url.split('/')[3:5])
            path = snapshot_download(
                repo_id=repo,
                allow_patterns=[fname],
                local_dir=MODELS_DIR,
                tqdm_class=_make_download_tqdm(
                    lambda done, total: progress_cb('downloading', done, total)
                    if progress_cb is not None else None
                ),
            )
            self.model_path = MODELS_DIR / fname
            if progress_cb is not None:
                try:
                    progress_cb('ready', 100, 100)
                except Exception:
                    pass
            self.progress = None
            return True
        except Exception as e:
            self.progress = None
            self.status(f'Download failed: {e}')
            if progress_cb is not None:
                try:
                    progress_cb('error', 0, 0)
                except Exception:
                    pass
            return False

    def _bundled_polish(self, text):
        if self.llm is None:
            try:
                from llama_cpp import Llama
                self.llm = Llama(model_path=str(self.model_path), n_ctx=1024, verbose=False)
            except Exception as e:
                self.status(f'LLM load failed: {e}')
                return None
        prompt = f"""<|begin_of_text|><|start_header_id|>system<|end_header_id|>
You polish voice transcriptions: remove fillers, fix punctuation/capitalization, restructure for readability. Output only the polished text.<|eot_id|>
<|start_header_id|>user<|end_header_id|>
{text}<|eot_id|>
<|start_header_id|>assistant<|end_header_id|>"""
        resp = self.llm(prompt, max_tokens=512, temperature=0.3, stop=['<|eot_id|>'])
        return resp['choices'][0]['text'].strip().strip('"\'')

    def polish(self, text):
        if not text:
            return text
        if not self.cfg['polish_enabled']:
            return rule_clean(text, self.cfg['aggressive_clean'])

        mode = self.cfg['polish_mode']
        model = self.cfg['polish_model']

        if mode in ('auto', 'ollama') and self.ollama_ok:
            if self.ensure_ollama_model(model):
                try:
                    return self._ollama_polish(text, model)
                except: pass

        if mode in ('auto', 'bundled'):
            if self._ensure_bundled(model):
                try:
                    result = self._bundled_polish(text)
                    if result:
                        return result
                except: pass

        return rule_clean(text, self.cfg['aggressive_clean'])


def make_tray_icon():
    """Tray / taskbar icon: the ZeroKeys brand mark on a transparent background."""
    return _brand_mark('light', 64)


# ---------------------------------------------------------------------------
# Product constants shared by the overlay, tray and settings UI
# ---------------------------------------------------------------------------

APP_VERSION = '2.0.0'
WEBSITE_URL = 'https://zerokeys.in'
GITHUB_URL = 'https://github.com/iamarpitagrawal/ZeroKeys'

MODEL_INFO = {
    'tiny.en':          {'size': '75 MB',   'speed': 'Fastest',       'lang': 'English only', 'multi': False},
    'base.en':          {'size': '145 MB',  'speed': 'Fast',          'lang': 'English only', 'multi': False},
    'small.en':         {'size': '480 MB',  'speed': 'Balanced',      'lang': 'English only', 'multi': False},
    'medium.en':        {'size': '1.5 GB',  'speed': 'Accurate',      'lang': 'English only', 'multi': False},
    'tiny':             {'size': '75 MB',   'speed': 'Fastest',       'lang': 'Multilingual', 'multi': True},
    'base':             {'size': '145 MB',  'speed': 'Fast',          'lang': 'Multilingual', 'multi': True},
    'small':            {'size': '480 MB',  'speed': 'Balanced',      'lang': 'Multilingual', 'multi': True},
    'medium':           {'size': '1.5 GB',  'speed': 'Accurate',      'lang': 'Multilingual', 'multi': True},
    'large-v3':         {'size': '3.1 GB',  'speed': 'Most accurate', 'lang': 'Multilingual', 'multi': True},
    'distil-small.en':  {'size': '~170 MB', 'speed': 'Fast',          'lang': 'English only', 'multi': False},
    'distil-medium.en': {'size': '~800 MB', 'speed': 'Balanced',      'lang': 'English only', 'multi': False},
    'distil-large-v3':  {'size': '~1.5 GB', 'speed': 'Accurate',      'lang': 'English only', 'multi': False},
    'shruti-hi':        {'size': '32 MB',   'speed': 'Fastest',       'lang': 'Hindi + Hinglish', 'multi': True},
}

LANG_LABELS = {'en': 'English', 'hi': 'हिन्दी', 'auto': 'Auto-detect'}


def _model_is_multilingual(model):
    """True when the speech model supports languages beyond English (हिन्दी, auto-detect)."""
    info = MODEL_INFO.get(model)
    if info is not None:
        return bool(info.get('multi'))
    return not str(model or '').endswith('.en')

POLISH_MODEL_INFO = {
    'phi3:mini':   {'name': 'Phi-3 Mini',   'sub': '~2 GB · Smart default',  'tag': 'Default'},
    'llama3.2:1b': {'name': 'Llama 3.2 1B', 'sub': '~1.3 GB · Fastest polish', 'tag': 'Light'},
    'llama3.2:3b': {'name': 'Llama 3.2 3B', 'sub': '~2 GB · Better writing', 'tag': 'Balanced'},
    'gemma2:2b':   {'name': 'Gemma 2 2B',   'sub': '~1.6 GB · Ollama only',  'tag': 'Ollama'},
}

POLISH_ENGINES = [
    ('auto',    'Auto',    'Use Ollama if it\'s running, otherwise fall back to the built-in engine.', 'bolt'),
    ('ollama',  'Ollama',  'Use models served by your local Ollama install. Pulled automatically if missing.', 'server'),
    ('bundled', 'Bundled', 'Run the model directly in ZeroKeys with llama.cpp — no extra software needed.', 'box'),
    ('off',     'Off',     'Skip the LLM entirely. Only fast rule-based cleanup runs.', 'ban'),
]

POLISH_NOTES = {
    'auto':    'Tries Ollama first, then falls back to the built-in engine.',
    'ollama':  'Requires a local Ollama install; missing models are pulled automatically on first use.',
    'bundled': 'Uses the built-in llama.cpp engine — no extra software needed.',
    'off':     'No LLM is used — only fast rule-based cleanup runs.',
}


def polish_size_hint(model):
    """Human size of a polish model, taken from its listing info."""
    sub = str(POLISH_MODEL_INFO.get(model, {}).get('sub', '') or '')
    return sub.split(' · ')[0].strip()


def ollama_tags(timeout=12.0):
    """Model tags pulled into the local Ollama install, or None when Ollama is absent."""
    try:
        r = subprocess.run(['ollama', 'list'], capture_output=True, text=True, timeout=timeout)
    except Exception:
        return None
    if r.returncode != 0:
        return None
    tags = []
    for line in (r.stdout or '').splitlines()[1:]:
        parts = line.split()
        if parts and parts[0]:
            tags.append(parts[0])
    return tags


def _ollama_has(tags, model):
    """True when a tag matches the requested model (bare names match any tag family)."""
    if not tags or not model:
        return False
    want = str(model).strip().lower()
    for tag in tags:
        t = str(tag).strip().lower()
        if t == want or (':' not in want and t.split(':')[0] == want):
            return True
    return False


def gguf_state(model):
    """(exists, path, size) for a bundled GGUF polish model."""
    if model not in GGUF_MODELS:
        return False, None, ''
    fname = GGUF_MODELS[model][0]
    path = MODELS_DIR / fname
    try:
        if path.is_file():
            return True, path, _fmt_bytes(path.stat().st_size)
    except Exception:
        pass
    return False, path, ''


def _polish_model_state(mode, model, polisher=None):
    """Validate the model an engine would use for polishing.

    Mirrors the transcription model validation: is it already on this PC, is the
    local server reachable, is it downloading right now.
    Returns (chip_text, note, dot, busy) with dot in ok / warn / bad / checking.
    """
    label = POLISH_MODEL_LABELS.get(model, model)
    size = polish_size_hint(model)
    if mode == 'off':
        return ('No model used', 'Only rule-based cleanup runs', 'idle', False)

    prog = getattr(polisher, 'progress', None) if polisher is not None else None
    if isinstance(prog, dict) and prog.get('model') == model and prog.get('mode') == mode:
        phase = prog.get('phase')
        if phase in ('pulling', 'downloading'):
            verb = 'Pulling' if phase == 'pulling' else 'Downloading'
            note = prog.get('detail') or f'{label} · one-time download'
            return (f'{verb} model…', note, 'checking', True)
        if phase == 'loading':
            return ('Loading model…', prog.get('detail') or f'{label} · starting up', 'checking', True)

    tags = ollama_tags() if mode in ('auto', 'ollama') else None
    pulled = _ollama_has(tags, model)
    has_file, path, file_size = gguf_state(model)

    if mode == 'ollama':
        if tags is None:
            return ('Ollama unavailable', 'Install Ollama, or pick Auto or Bundled instead', 'bad', False)
        if pulled:
            return ('Pulled · ready', f'{label} · already on this PC', 'ok', False)
        return ('Not pulled', f'{label} downloads on first use ({size})' if size
                else f'{label} downloads on first use', 'warn', False)

    if mode == 'bundled':
        if has_file:
            return ('Downloaded', f'{path.name} · {file_size} · runs offline', 'ok', False)
        return ('Not downloaded', f'Downloads on first use ({size})' if size
                else 'Downloads on first use', 'warn', False)

    # auto: Ollama first, then the bundled GGUF
    if tags is not None and pulled:
        return ('Ready via Ollama', f'{label} · already on this PC', 'ok', False)
    if has_file:
        base = 'Downloaded' if tags is None else 'Ollama offline · GGUF ready'
        note = f'{path.name} · {file_size} · runs offline'
        return (base, note, 'ok' if tags is None else 'warn', False)
    if tags is None:
        return ('Not downloaded', f'{label} downloads on first use ({size})' if size
                else f'{label} downloads on first use', 'warn', False)
    return ('Not downloaded', f'{label} is pulled or downloaded on first use ({size})' if size
            else f'{label} is pulled or downloaded on first use', 'warn', False)


# ---------------------------------------------------------------------------
# Palettes: "Bright glass" (light, default) and "Ember glass" (dark)
# ---------------------------------------------------------------------------

PALETTES = {
    'light': {
        # overlay pill
        'acrylic': 0xEAFCF8F4, 'overlay_alpha': 0.95, 'pill_bg_solid': '#F7FAFD',
        'pill_top': '#FFFFFF', 'pill_bot': '#F0F6FB',
        'pill_border': '#DCE7F0', 'pill_border_proc': '#B5BBF5', 'pill_border_done': '#83E0C1', 'pill_border_warn': '#F3CB80',
        'pill_title': '#0F172A', 'pill_sub': '#64748B', 'pill_warn_title': '#B45309',
        'mic_idle': ('#1FD9A0', '#0A9FC0'), 'mic_idle_border': '#FFFFFF', 'mic_idle_icon': '#FFFFFF',
        'mic_rec': ('#FF8A75', '#FF3D71'), 'mic_rec_border': '#FFFFFF', 'mic_rec_icon': '#FFFFFF',
        'mic_proc': ('#38BDF8', '#6366F1'), 'mic_proc_border': '#FFFFFF', 'mic_proc_icon': '#FFFFFF',
        'mic_done': ('#A7F3D0', '#5FE0AC'), 'mic_done_border': '#7FDCBB', 'mic_done_icon': '#047857',
        'mic_warn': ('#FDE68A', '#FDBA74'), 'mic_warn_border': '#F3C377', 'mic_warn_icon': '#92400E',
        'spin': '#6366F1', 'pulse_color': '#FF5C6C',
        'wave_a': '#FF5C6C', 'wave_b': '#FF8E7C', 'rec_label': '#E11D48', 'timer_text': '#0F172A',
        'kbd_bg': '#FFFFFF', 'kbd_border': '#DCE5EE', 'kbd_bottom': '#C7D3E0', 'kbd_text': '#334155',
        # settings chrome
        'win_bg': '#F6FAFD', 'sidebar_bg': '#EFF5FA', 'topbar_bg': '#FFFFFF', 'footer_bg': '#F8FBFE',
        'line': '#E2EAF2', 'line_soft': '#EDF2F7',
        'card_bg': '#FFFFFF', 'card_border': '#DEE7F0',
        'text': '#0F172A', 'text_2': '#334155', 'text_muted': '#64748B', 'text_faint': '#8595A9',
        'accent': '#10B981', 'accent_deep': '#059669', 'accent_hover': '#0BA673', 'accent_tint': '#D1FAE5',
        'accent_tint_border': '#6EE7B7', 'accent_text': '#047857', 'accent_chip_bg': '#D1FAE5',
        'sky': '#0EA5E9', 'sky_tint': '#E0F2FE', 'sky_text': '#0369A1', 'sky_border': '#BAE6FD',
        'indigo': '#6366F1', 'indigo_deep': '#4F46E5', 'indigo_tint': '#E0E7FF',
        'danger': '#FF5C6C', 'danger_deep': '#DC2626', 'danger_bg': '#FFF1F2', 'danger_border': '#FBCBD2',
        'danger_hover': '#FFE4E6', 'danger_text': '#DC2626',
        'amber': '#F59E0B', 'amber_text': '#92400E', 'amber_strong': '#78350F', 'amber_bg': '#FEF5DC',
        'amber_border': '#F3C97E', 'amber_icon': '#D97706',
        'nav_text': '#475569', 'nav_hover': '#E6EEF5', 'nav_active_bg': '#DCF4EB', 'nav_active_border': '#A6E7CF',
        'nav_active_text': '#065F46', 'nav_icon': '#64748B', 'nav_icon_active': '#059669',
        'nav_badge_bg': '#D1FAE5', 'nav_badge_text': '#047857',
        'privacy_bg': '#FFFFFF', 'privacy_border': '#DFE8F0',
        'row_icon_bg': '#ECF5F5', 'row_icon_border': '#DEE9EE', 'row_icon_fg': '#0E7490',
        'row_icon_danger_bg': '#FFE9EB', 'row_icon_danger_border': '#F9C9D0', 'row_icon_danger_fg': '#E11D48',
        'input_bg': '#FFFFFF', 'input_border': '#D5E0EA', 'input_hover': '#B6C5D5',
        'dropdown_bg': '#FFFFFF', 'dropdown_hover': '#EEF5FA',
        'seg_bg': '#ECF1F6', 'seg_border': '#E1E8F0', 'seg_text': '#64748B', 'seg_hover': '#E2EBF2',
        'seg_active_bg': '#D1FAE5', 'seg_active_border': '#6EE7B7', 'seg_active_text': '#047857',
        'chip_bg': '#F1F5F9', 'chip_border': '#E2E8F0', 'chip_text': '#475569',
        'chip_green_bg': '#D1FAE5', 'chip_green_border': '#A7EBD3', 'chip_green_text': '#047857',
        'chip_teal_bg': '#E0F2FE', 'chip_teal_border': '#B8E3FA', 'chip_teal_text': '#0369A1',
        'callout_bg': '#F9FCFE', 'callout_border': '#E1EAF2', 'callout_text': '#475569', 'callout_icon': '#059669',
        'warn_bg': '#FEF5DC', 'warn_border': '#F3C97E', 'warn_text': '#92400E', 'warn_strong': '#78350F', 'warn_icon': '#D97706',
        'keycaps_bg': '#F2F7FB', 'keycap_bg': '#FFFFFF', 'keycap_border': '#D5E0EA', 'keycap_bottom': '#C2CFDD',
        'keycap_text': '#0F172A', 'keycap_plus': '#94A3B8',
        'mode_bg': '#FFFFFF', 'mode_border': '#DFE7F0', 'mode_sel_bg': '#E2F8EF', 'mode_sel_border': '#6CDFBA',
        'mode_hover_bg': '#F8FBFE', 'mode_hover_border': '#B9C5D3',
        'mode_icon_bg': '#F1F5F9', 'mode_icon_border': '#E5EBF2', 'mode_icon_fg': '#64748B',
        'mode_icon_sel_bg': '#C6F4E3', 'mode_icon_sel_border': '#88E5C6', 'mode_icon_sel_fg': '#059669',
        'radio_border': '#B3C0CE', 'radio_active': '#10B981', 'radio_dim': '#CBD5E1',
        'choice_sel_bg': '#DDF7ED', 'choice_sel_border': '#6CDFBA',
        'tag_bg': '#F1F5F9', 'tag_border': '#E2E8F0', 'tag_text': '#64748B',
        'tag_sel_bg': '#C6F4E3', 'tag_sel_border': '#9BE7CF', 'tag_sel_text': '#047857',
        'dim_bg': '#F7FAFC', 'dim_border': '#E6EDF4',
        'hero_bg': '#F2FBFD', 'hero_border': '#DCE9F1',
        'danger_card_bg': '#FFF7F8', 'danger_card_border': '#F8D0D5',
        'btn_primary_bg': '#047857', 'btn_primary_hover': '#036249', 'btn_primary_text': '#FFFFFF',
        'btn_ghost_bg': '#FFFFFF', 'btn_ghost_border': '#D6E0EA', 'btn_ghost_hover': '#F0F5FA', 'btn_ghost_text': '#334155',
        'btn_danger_bg': '#FFECEE', 'btn_danger_border': '#F5BCC4', 'btn_danger_hover': '#FFDFE3', 'btn_danger_text': '#DC2626',
        'toggle_off': '#D6E0EA', 'toggle_on': '#10B981', 'toggle_knob': '#FFFFFF',
        'toggle_knob_off': '#FFFFFF', 'toggle_knob_on': '#FFFFFF',
        'scroll_thumb': '#C8D5E2', 'scroll_thumb_hover': '#ACBCCE',
        'scheme_pill_bg': '#FFFFFF', 'scheme_pill_border': '#DAE3EC', 'scheme_thumb': ('#14D49A', '#0EA5E9'),
        'scheme_icon_on': '#FFFFFF', 'scheme_icon_off': '#64748B',
        'toast_bg': '#FFFFFF', 'toast_border': '#7ADBBB', 'toast_text': '#065F46', 'toast_icon': '#059669',
        'toast_warn_border': '#F0C473', 'toast_warn_text': '#92400E',
        'file_code': '#0E7490', 'footer_note': '#7B8A9E', 'footer_note_dirty': '#B45309',
        'meter_a': '#34D399', 'meter_b': '#0EA5E9', 'meter_dim': '#DCE5EE',
    },
    'dark': {
        # overlay pill
        'acrylic': 0xE617110D, 'overlay_alpha': 0.92, 'pill_bg_solid': '#151B23',
        'pill_top': '#242D38', 'pill_bot': '#0D1218',
        'pill_border': '#2E3845', 'pill_border_proc': '#214648', 'pill_border_done': '#1E4B3B', 'pill_border_warn': '#4E3E2A',
        'pill_title': '#F6F9FC', 'pill_sub': '#8E9AAB', 'pill_warn_title': '#FFE2BA',
        'mic_idle': ('#27313D', '#141A22'), 'mic_idle_border': '#3A4654', 'mic_idle_icon': '#3DDC97',
        'mic_rec': ('#FF8A75', '#E5484D'), 'mic_rec_border': '#FFB0A5', 'mic_rec_icon': '#FFFFFF',
        'mic_proc': ('#27313D', '#141A22'), 'mic_proc_border': '#2F4A4B', 'mic_proc_icon': '#5EEAD4',
        'mic_done': ('#1E3D35', '#123027'), 'mic_done_border': '#2C7A5B', 'mic_done_icon': '#3DDC97',
        'mic_warn': ('#3E3424', '#2A2318'), 'mic_warn_border': '#7A6038', 'mic_warn_icon': '#FFB454',
        'spin': '#5EEAD4', 'pulse_color': '#FF6B6B',
        'wave_a': '#FF6B6B', 'wave_b': '#FFA69E', 'rec_label': '#FF9D95', 'timer_text': '#FFFFFF',
        'kbd_bg': '#1E2631', 'kbd_border': '#333E4B', 'kbd_bottom': '#45515F', 'kbd_text': '#D5DDE7',
        # settings chrome
        'win_bg': '#0F141A', 'sidebar_bg': '#0B1015', 'topbar_bg': '#10161D', 'footer_bg': '#0B0F14',
        'line': '#1E2630', 'line_soft': '#1A212A',
        'card_bg': '#141A21', 'card_border': '#232C37',
        'text': '#F2F6FA', 'text_2': '#DFE7F0', 'text_muted': '#8E9AAB', 'text_faint': '#5F6B7B',
        'accent': '#3DDC97', 'accent_deep': '#10B981', 'accent_hover': '#55E6AB', 'accent_tint': '#153229',
        'accent_tint_border': '#245541', 'accent_text': '#8FF3D8', 'accent_chip_bg': '#153229',
        'sky': '#38BDF8', 'sky_tint': '#102A3A', 'sky_text': '#A5F3EA', 'sky_border': '#1E4652',
        'indigo': '#818CF8', 'indigo_deep': '#6366F1', 'indigo_tint': '#1E2140',
        'danger': '#FF6B6B', 'danger_deep': '#F87171', 'danger_bg': '#2A1619', 'danger_border': '#58303A',
        'danger_hover': '#36191D', 'danger_text': '#FF9A9A',
        'amber': '#FFB454', 'amber_text': '#E9C99A', 'amber_strong': '#FFE2B8', 'amber_bg': '#2A2117',
        'amber_border': '#5C4526', 'amber_icon': '#FFB454',
        'nav_text': '#9AA7B8', 'nav_hover': '#151C24', 'nav_active_bg': '#14271F', 'nav_active_border': '#1F4A39',
        'nav_active_text': '#F0FDF7', 'nav_icon': '#8591A2', 'nav_icon_active': '#3DDC97',
        'nav_badge_bg': '#163127', 'nav_badge_text': '#8FF3D8',
        'privacy_bg': '#11171E', 'privacy_border': '#1F2730',
        'row_icon_bg': '#1A222B', 'row_icon_border': '#242D37', 'row_icon_fg': '#B9C5D4',
        'row_icon_danger_bg': '#2B181B', 'row_icon_danger_border': '#4E2A30', 'row_icon_danger_fg': '#FF9A9A',
        'input_bg': '#0B1016', 'input_border': '#28323D', 'input_hover': '#3A4755',
        'dropdown_bg': '#0E141B', 'dropdown_hover': '#1B2530',
        'seg_bg': '#141A21', 'seg_border': '#1D2630', 'seg_text': '#96A3B4', 'seg_hover': '#1B232D',
        'seg_active_bg': '#183A2F', 'seg_active_border': '#2B6B54', 'seg_active_text': '#C2F8E2',
        'chip_bg': '#1A222B', 'chip_border': '#28323D', 'chip_text': '#B8C5D4',
        'chip_green_bg': '#153229', 'chip_green_border': '#245541', 'chip_green_text': '#9AF5D3',
        'chip_teal_bg': '#122E33', 'chip_teal_border': '#1F4A4E', 'chip_teal_text': '#A5F3EA',
        'callout_bg': '#121920', 'callout_border': '#202932', 'callout_text': '#A9B6C6', 'callout_icon': '#3DDC97',
        'warn_bg': '#2A2117', 'warn_border': '#5C4526', 'warn_text': '#E9C99A', 'warn_strong': '#FFE2B8', 'warn_icon': '#FFB454',
        'keycaps_bg': '#0C1117', 'keycap_bg': '#1B232D', 'keycap_border': '#2B3642', 'keycap_bottom': '#0A0E13',
        'keycap_text': '#E9EFF6', 'keycap_plus': '#5F6B7B',
        'mode_bg': '#141A21', 'mode_border': '#222B36', 'mode_sel_bg': '#14302A', 'mode_sel_border': '#2C7C60',
        'mode_hover_bg': '#1B232D', 'mode_hover_border': '#3A4655',
        'mode_icon_bg': '#1B222B', 'mode_icon_border': '#28323D', 'mode_icon_fg': '#C6D2DF',
        'mode_icon_sel_bg': '#173B30', 'mode_icon_sel_border': '#2B6B54', 'mode_icon_sel_fg': '#3DDC97',
        'radio_border': '#3C4855', 'radio_active': '#3DDC97', 'radio_dim': '#2B353F',
        'choice_sel_bg': '#132C26', 'choice_sel_border': '#2C7C60',
        'tag_bg': '#1B232D', 'tag_border': '#28323D', 'tag_text': '#9FB0C2',
        'tag_sel_bg': '#16382E', 'tag_sel_border': '#2A6A53', 'tag_sel_text': '#8FF3D8',
        'dim_bg': '#11171D', 'dim_border': '#1A222B',
        'hero_bg': '#131B23', 'hero_border': '#222C37',
        'danger_card_bg': '#1B1317', 'danger_card_border': '#4B2A31',
        'btn_primary_bg': '#2ED197', 'btn_primary_hover': '#45DFA9', 'btn_primary_text': '#04231A',
        'btn_ghost_bg': '#171E26', 'btn_ghost_border': '#2A3541', 'btn_ghost_hover': '#1F2934', 'btn_ghost_text': '#DBE4EE',
        'btn_danger_bg': '#2A171A', 'btn_danger_border': '#5E3138', 'btn_danger_hover': '#361C20', 'btn_danger_text': '#FF9A9A',
        'toggle_off': '#2A3440', 'toggle_on': '#3DDC97', 'toggle_knob': '#FFFFFF',
        'toggle_knob_off': '#D9E1EA', 'toggle_knob_on': '#052E22',
        'scroll_thumb': '#2B3642', 'scroll_thumb_hover': '#3B4857',
        'scheme_pill_bg': '#151D26', 'scheme_pill_border': '#2B3542', 'scheme_thumb': ('#3DDC97', '#10B981'),
        'scheme_icon_on': '#0B1117', 'scheme_icon_off': '#7C8A9C',
        'toast_bg': '#10171E', 'toast_border': '#2C6B57', 'toast_text': '#E9F9F2', 'toast_icon': '#3DDC97',
        'toast_warn_border': '#6B5330', 'toast_warn_text': '#FFE9CC',
        'file_code': '#8FF3D8', 'footer_note': '#5F6B7B', 'footer_note_dirty': '#FFD9A1',
        'meter_a': '#5EEAD4', 'meter_b': '#10B981', 'meter_dim': '#232D38',
    },
}

# ---------------------------------------------------------------------------
# Fonts, colour helpers and the PIL icon toolkit
# ---------------------------------------------------------------------------

UI_FAMILY = 'Segoe UI'
UI_SEMI_FAMILY = 'Segoe UI Semibold'
MONO_FAMILY = 'Consolas'


def _init_fonts(root):
    """Pick the nicest installed Windows fonts once a Tk root exists."""
    global UI_FAMILY, UI_SEMI_FAMILY, MONO_FAMILY
    try:
        fams = set(tkfont.families(root))
    except Exception:
        return
    for name in ('Segoe UI Variable Text', 'Segoe UI'):
        if name in fams:
            UI_FAMILY = name
            break
    for name in ('Segoe UI Semibold', 'Segoe UI Variable Display', 'Segoe UI'):
        if name in fams:
            UI_SEMI_FAMILY = name
            break
    for name in ('Cascadia Mono', 'Cascadia Code', 'Consolas'):
        if name in fams:
            MONO_FAMILY = name
            break


def _ui_font(px, bold=False, mono=False, weight='normal'):
    """Tk font tuple using pixel sizes (negative) so it matches the mockups."""
    px = max(6, int(round(px)))
    if mono:
        return (MONO_FAMILY, -px, 'bold' if (bold or weight == 'bold') else 'normal')
    if bold or weight == 'bold':
        if UI_SEMI_FAMILY and UI_SEMI_FAMILY != UI_FAMILY:
            return (UI_SEMI_FAMILY, -px)
        return (UI_FAMILY, -px, 'bold')
    return (UI_FAMILY, -px)


def _ctk_font(px, bold=False, mono=False):
    """Font tuple for CustomTkinter widgets (pixel size; CTk scales it)."""
    px = max(6, int(round(px)))
    if mono:
        return (MONO_FAMILY, px, 'bold') if bold else (MONO_FAMILY, px)
    if bold:
        if UI_SEMI_FAMILY and UI_SEMI_FAMILY != UI_FAMILY:
            return (UI_SEMI_FAMILY, px)
        return (UI_FAMILY, px, 'bold')
    return (UI_FAMILY, px)


def _dpi_scale(root):
    """UI scale factor (1.25 on a 125% display) used to size plain-Tk widgets."""
    try:
        return max(1.0, float(ctk.ScalingTracker.get_window_scaling(root)))
    except Exception:
        pass
    try:
        return max(1.0, ctypes.windll.user32.GetDpiForSystem() / 96.0)
    except Exception:
        return 1.0


def _hex_rgb(c):
    c = c.lstrip('#')
    return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))


def _mix(c1, c2, t):
    a, b = _hex_rgb(c1), _hex_rgb(c2)
    t = max(0.0, min(1.0, t))
    return '#%02X%02X%02X' % tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))


def _gradient(w, h, c1, c2, direction='vertical'):
    """RGBA PIL image of size w x h, blending c1 into c2."""
    w, h = max(1, int(w)), max(1, int(h))
    a, b = np.array(_hex_rgb(c1), dtype=np.float32), np.array(_hex_rgb(c2), dtype=np.float32)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    if direction == 'vertical':
        t = yy / max(1, h - 1)
    elif direction == 'horizontal':
        t = xx / max(1, w - 1)
    else:
        t = (xx / max(1, w - 1) + yy / max(1, h - 1)) / 2.0
    t = t[..., None]
    rgb = a * (1.0 - t) + b * t
    alpha = np.full((h, w, 1), 255.0, dtype=np.float32)
    return Image.fromarray(np.concatenate([rgb, alpha], axis=2).astype(np.uint8), 'RGBA')


def _rounded_mask(w, h, radius):
    ss = 4
    W, H = int(w * ss), int(h * ss)
    mask = Image.new('L', (W, H), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, W - 1, H - 1], radius=radius * ss, fill=255)
    return mask.resize((int(w), int(h)), Image.LANCZOS)


def _composite_rounded(w, h, radius, fill_img, border=None, border_w=1.0):
    """Paste a fill image clipped to a rounded rect, optionally with a border."""
    w, h = int(w), int(h)
    ss = 4
    W, H = w * ss, h * ss
    canvas = Image.new('RGBA', (W, H), (0, 0, 0, 0))
    mask = Image.new('L', (W, H), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, W - 1, H - 1], radius=radius * ss, fill=255)
    big_fill = fill_img.resize((W, H), Image.BILINEAR) if fill_img.size != (W, H) else fill_img
    canvas.paste(big_fill, (0, 0), mask)
    if border:
        d = ImageDraw.Draw(canvas)
        bw = max(1, int(round(border_w * ss)))
        inset = bw / 2.0
        d.rounded_rectangle([inset, inset, W - 1 - inset, H - 1 - inset], radius=max(1, int(radius * ss - inset)),
                            outline=border, width=bw)
    return canvas.resize((w, h), Image.LANCZOS)


_ICONS = {
    'mic': [('rrect', (8, 3, 8, 12, 4)), ('arc', (5.5, 5, 18.5, 18, 0, 180)), ('line', [(12, 18), (12, 21)])],
    'stop': [('frrect', (7.6, 7.6, 8.8, 8.8, 2.4))],
    'check': [('line', [(5.5, 12.6), (9.7, 16.8), (18.5, 7.4)])],
    'alert': [('closed', [(12, 4.6), (3.7, 19), (20.3, 19)]), ('line', [(12, 10), (12, 14)]), ('dot', (12, 16.4, 1.1))],
    'sliders': [('line', [(4, 7), (12, 7)]), ('line', [(16, 7), (20, 7)]), ('circle', (14, 7, 2.1)),
                ('line', [(4, 17), (8, 17)]), ('line', [(12, 17), (20, 17)]), ('circle', (10, 17, 2.1))],
    'wave': [('line', [(4, 10), (4, 14)]), ('line', [(8, 7), (8, 17)]), ('line', [(12, 4), (12, 20)]),
             ('line', [(16, 8), (16, 16)]), ('line', [(20, 10), (20, 14)])],
    'keyboard': [('rrect', (2.8, 6, 18.4, 12, 2.6)), ('dot', (7, 10, 0.75)), ('dot', (11, 10, 0.75)),
                 ('dot', (15, 10, 0.75)), ('line', [(8.5, 14), (15.5, 14)])],
    'sparkle': [('closed', [(12, 3.5), (13.8, 9), (19.3, 10.8), (13.8, 12.6), (12, 18), (10.2, 12.6), (4.7, 10.8), (10.2, 9)]),
                ('line', [(19, 15.5), (19, 18.5)]), ('line', [(17.5, 17), (20.5, 17)])],
    'info': [('circle', (12, 12, 8.5)), ('line', [(12, 11), (12, 16)]), ('dot', (12, 8, 1.0))],
    'shield': [('closed', [(12, 3.5), (19, 6), (19, 11.5), (17.5, 15.2), (14.6, 18.2), (12, 19.5),
                           (9.4, 18.2), (6.5, 15.2), (5, 11.5), (5, 6)]),
               ('line', [(9.3, 12), (11.2, 13.9), (14.8, 10.1)])],
    'paste': [('rrect', (6, 4.5, 12, 16, 2.4)), ('closed', [(9.5, 4.5), (14.5, 4.5), (14.5, 7.1), (9.5, 7.1)]),
              ('line', [(9, 12), (15, 12)]), ('line', [(9, 15.5), (13, 15.5)])],
    'layers': [('closed', [(12, 3.5), (20.5, 8), (12, 12.5), (3.5, 8)]),
               ('line', [(3.5, 12), (12, 16.5), (20.5, 12)]), ('line', [(3.5, 16), (12, 20.5), (20.5, 16)])],
    'power': [('line', [(12, 3), (12, 11)]), ('arc', (4.5, 4.6, 19.5, 19.6, 311.6, 588.4))],
    'filter': [('line', [(5, 7), (19, 7)]), ('line', [(8, 12), (16, 12)]), ('line', [(10, 17), (14, 17)])],
    'trash': [('line', [(4.5, 7), (19.5, 7)]), ('line', [(9.5, 7), (9.5, 5), (14.5, 5), (14.5, 7)]),
              ('line', [(6.5, 7), (7.3, 19.5), (16.7, 19.5), (17.5, 7)]), ('line', [(10, 11), (10, 16)]),
              ('line', [(14, 11), (14, 16)])],
    'bolt': [('closed', [(13, 3.5), (5.5, 13.5), (10.7, 13.5), (9.8, 20.5), (17.5, 10.1), (12.1, 10.1)])],
    'server': [('rrect', (4, 4.5, 16, 6.4, 2)), ('rrect', (4, 13.1, 16, 6.4, 2)),
               ('dot', (7.5, 7.7, 0.85)), ('dot', (7.5, 16.3, 0.85))],
    'box': [('closed', [(12, 3), (4, 7.5), (4, 16.5), (12, 21), (20, 16.5), (20, 7.5)]),
            ('line', [(4, 7.5), (12, 12), (20, 7.5)]), ('line', [(12, 12), (12, 21)])],
    'ban': [('circle', (12, 12, 8.5)), ('line', [(6, 6), (18, 18)])],
    'sun': [('circle', (12, 12, 4)), ('line', [(12, 2.5), (12, 4.7)]), ('line', [(12, 19.3), (12, 21.5)]),
            ('line', [(4.9, 4.9), (6.5, 6.5)]), ('line', [(17.5, 17.5), (19.1, 19.1)]),
            ('line', [(2.5, 12), (4.7, 12)]), ('line', [(19.3, 12), (21.5, 12)]),
            ('line', [(4.9, 19.1), (6.5, 17.5)]), ('line', [(17.5, 6.5), (19.1, 4.9)])],
    'moon': [],
    'folder': [('closed', [(3.5, 6.5), (9.2, 6.5), (11.2, 8.6), (20.5, 8.6), (20.5, 19), (3.5, 19)])],
    'arrow': [('line', [(7.5, 16.5), (16.5, 7.5)]), ('line', [(9.5, 7.5), (16.5, 7.5), (16.5, 14.5)])],
    'chevron': [('line', [(6.5, 9.5), (12, 15), (17.5, 9.5)])],
    'download': [('line', [(12, 4), (12, 15)]), ('line', [(7.5, 10.5), (12, 15), (16.5, 10.5)]),
                 ('line', [(5, 19.5), (19, 19.5)])],
    'globe': [('circle', (12, 12, 8.5)), ('line', [(4, 12), (20, 12)]),
              ('arc', (8, 3.5, 16, 20.5, 90, 270)), ('arc', (8, 3.5, 16, 20.5, 270, 450))],
}

_PIL_ICON_CACHE = {}


def _pil_icon(name, color, size, stroke=1.8):
    """Render a 24x24 line icon as an RGBA PIL image of `size` x `size` pixels."""
    size = int(round(size))
    key = (name, color, size, stroke)
    cached = _PIL_ICON_CACHE.get(key)
    if cached is not None:
        return cached
    ss = 4
    S = max(8, size * ss)
    f = S / 24.0
    w = max(1, int(round(stroke * f)))
    img = Image.new('RGBA', (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    if name == 'moon':
        mask = Image.new('L', (S, S), 0)
        md = ImageDraw.Draw(mask)
        md.ellipse([3.5 * f, 3.5 * f, 20.5 * f, 20.5 * f], fill=255)
        md.ellipse([9.8 * f, -1.4 * f, 24.4 * f, 13.2 * f], fill=0)
        img.paste(Image.new('RGBA', (S, S), color), (0, 0), mask)
        res = img.resize((size, size), Image.LANCZOS)
        _PIL_ICON_CACHE[key] = res
        return res

    def P(p):
        return (p[0] * f, p[1] * f)

    def stroke_line(pts, width=w):
        pts = [P(p) for p in pts]
        d.line(pts, fill=color, width=width, joint='curve')
        r = width / 2.0
        for (x, y) in (pts[0], pts[-1]):
            d.ellipse([x - r, y - r, x + r, y + r], fill=color)

    for prim in _ICONS.get(name, []):
        kind = prim[0]
        if kind == 'line':
            stroke_line(prim[1])
        elif kind == 'closed':
            stroke_line(list(prim[1]) + [prim[1][0]])
        elif kind == 'rrect':
            x, y, rw, rh, rad = prim[1]
            d.rounded_rectangle([x * f, y * f, (x + rw) * f, (y + rh) * f], radius=rad * f, outline=color, width=w)
        elif kind == 'frrect':
            x, y, rw, rh, rad = prim[1]
            d.rounded_rectangle([x * f, y * f, (x + rw) * f, (y + rh) * f], radius=rad * f, fill=color)
        elif kind == 'circle':
            cx, cy, r = prim[1]
            d.ellipse([(cx - r) * f, (cy - r) * f, (cx + r) * f, (cy + r) * f], outline=color, width=w)
        elif kind == 'dot':
            cx, cy, r = prim[1]
            rr = r * f
            d.ellipse([cx * f - rr, cy * f - rr, cx * f + rr, cy * f + rr], fill=color)
        elif kind == 'arc':
            x0, y0, x1, y1, a0, a1 = prim[1]
            box = [x0 * f, y0 * f, x1 * f, y1 * f]
            d.arc(box, a0, a1, fill=color, width=w)
            cx, cy = (x0 + x1) / 2.0 * f, (y0 + y1) / 2.0 * f
            rx, ry = (x1 - x0) / 2.0 * f, (y1 - y0) / 2.0 * f
            r = w / 2.0
            for ang in (a0, a1):
                ra = math.radians(ang)
                px, py = cx + rx * math.cos(ra), cy + ry * math.sin(ra)
                d.ellipse([px - r, py - r, px + r, py + r], fill=color)
    res = img.resize((size, size), Image.LANCZOS)
    _PIL_ICON_CACHE[key] = res
    return res


_BRAND_CACHE = {}


def _brand_mark(theme, size):
    """Gradient rounded-square ZeroKeys logo with a mic glyph (RGBA PIL image)."""
    size = int(round(size))
    key = (theme, size)
    if key in _BRAND_CACHE:
        return _BRAND_CACHE[key]
    ss = 4
    S = size * ss
    if theme == 'light':
        c1, c2, icon_c = '#14D49A', '#0EA5E9', '#FFFFFF'
    else:
        c1, c2, icon_c = '#3DDC97', '#0F9F86', '#04231A'
    fill = _gradient(S, S, c1, c2, 'diag')
    img = _composite_rounded(S, S, int(S * 0.30), fill)
    isz = int(round(S * 0.56))
    icon = _pil_icon('mic', icon_c, isz, stroke=2.3)
    off = (S - isz) // 2
    img.alpha_composite(icon, (off, off))
    res = img.resize((size, size), Image.LANCZOS)
    _BRAND_CACHE[key] = res
    return res


def _work_area():
    """Primary monitor work area (excludes the taskbar) as (l, t, r, b)."""
    try:
        class RECT(ctypes.Structure):
            _fields_ = [('left', ctypes.c_long), ('top', ctypes.c_long),
                        ('right', ctypes.c_long), ('bottom', ctypes.c_long)]
        r = RECT()
        if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(r), 0):
            return r.left, r.top, r.right, r.bottom
    except Exception:
        pass
    return None


WS_EX_NOACTIVATE = 0x08000000
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008


def _foreground_hwnd():
    try:
        return ctypes.windll.user32.GetForegroundWindow() or 0
    except Exception:
        return 0


def _window_alive(hwnd):
    try:
        return bool(hwnd) and bool(ctypes.windll.user32.IsWindow(hwnd))
    except Exception:
        return False


def _root_hwnd(widget):
    """Native top-level HWND of a Tk widget, or 0."""
    try:
        if widget is not None and widget.winfo_exists():
            return ctypes.windll.user32.GetParent(widget.winfo_id()) or 0
    except Exception:
        pass
    return 0


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [('wVk', ctypes.wintypes.WORD), ('wScan', ctypes.wintypes.WORD),
                ('dwFlags', ctypes.wintypes.DWORD), ('time', ctypes.wintypes.DWORD),
                ('dwExtraInfo', ctypes.POINTER(ctypes.c_ulong))]


class _INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [('ki', _KEYBDINPUT)]
    _fields_ = [('type', ctypes.wintypes.DWORD), ('union', _U)]


def _key_event(vk, up=False):
    inp = _INPUT()
    inp.type = 1                      # INPUT_KEYBOARD
    inp.union.ki.wVk = vk
    inp.union.ki.dwFlags = 0x0002 if up else 0
    return inp


def _press_ctrl_v():
    """Send Ctrl+V as injected input (returns how many events were queued)."""
    user32 = ctypes.windll.user32
    size = ctypes.sizeof(_INPUT)
    pair1 = (_INPUT * 2)(_key_event(0x11), _key_event(0x56))
    n = user32.SendInput(2, ctypes.byref(pair1), size)
    time.sleep(0.05)
    pair2 = (_INPUT * 2)(_key_event(0x56, up=True), _key_event(0x11, up=True))
    n += user32.SendInput(2, ctypes.byref(pair2), size)
    if n < 4:                          # blocked: fall back to the older API
        user32.keybd_event(0x11, 0, 0, 0)
        user32.keybd_event(0x56, 0, 0, 0)
        time.sleep(0.05)
        user32.keybd_event(0x56, 0, 2, 0)
        user32.keybd_event(0x11, 0, 2, 0)
    return n


def _token_elevated(pid):
    """Is process `pid` running elevated (as administrator)? None when unknown."""
    kernel32 = ctypes.windll.kernel32
    advapi32 = ctypes.windll.advapi32
    hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not hproc:
        return None
    token = ctypes.wintypes.HANDLE()
    try:
        if not advapi32.OpenProcessToken(hproc, TOKEN_QUERY, ctypes.byref(token)):
            return None

        class TOKEN_ELEVATION(ctypes.Structure):
            _fields_ = [('TokenIsElevated', ctypes.wintypes.DWORD)]

        info = TOKEN_ELEVATION()
        size = ctypes.wintypes.DWORD(ctypes.sizeof(info))
        if not advapi32.GetTokenInformation(token, 20, ctypes.byref(info), size,
                                            ctypes.byref(size)):      # TokenElevation
            return None
        return bool(info.TokenIsElevated)
    finally:
        if token:
            kernel32.CloseHandle(token)
        kernel32.CloseHandle(hproc)


def _keystrokes_reach(hwnd):
    """Can this process deliver keystrokes to `hwnd`? UIPI silently swallows
    injected keys aimed at a window that runs with higher integrity (an app
    opened as administrator) while this one does not."""
    try:
        pid = ctypes.wintypes.DWORD()
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return True
        mine = _token_elevated(ctypes.windll.kernel32.GetCurrentProcessId())
        theirs = _token_elevated(pid.value)
        if mine is None or theirs is None:
            return True
        return theirs <= mine
    except Exception:
        return True


def _restore_foreground(hwnd):
    """Give the keyboard back to `hwnd`, working around the Windows foreground
    lock, and confirm it actually took."""
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    my_tid = other_tid = 0
    try:
        my_tid = kernel32.GetCurrentThreadId()
        other_tid = user32.GetWindowThreadProcessId(_foreground_hwnd(), None)
    except Exception:
        pass
    attached = False
    try:
        if other_tid and my_tid and other_tid != my_tid:
            attached = bool(user32.AttachThreadInput(my_tid, other_tid, True))
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.08)
        return user32.GetForegroundWindow() == hwnd
    except Exception:
        return False
    finally:
        if attached:
            try:
                user32.AttachThreadInput(my_tid, other_tid, False)
            except Exception:
                pass


def _make_hud_window(hwnd):
    """Make a borderless pill behave like a HUD: it still takes mouse clicks but
    it never becomes the foreground window.

    Without this, clicking the overlay pill makes Tk give it the keyboard, so the
    Ctrl+V that delivers the transcript goes to the pill instead of the app that
    owns the caret — the text lands in the wrong place or nowhere.
    """
    try:
        user32 = ctypes.windll.user32
        getter = getattr(user32, 'GetWindowLongPtrW', user32.GetWindowLongW)
        setter = getattr(user32, 'SetWindowLongPtrW', user32.SetWindowLongW)
        ex = (getter(hwnd, -20) or 0) & 0xFFFFFFFF
        setter(hwnd, -20, ex | WS_EX_NOACTIVATE)
        # nomove | nosize | nozorder | framechanged: re-apply the new style
        user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0004 | 0x0020)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Small canvas widgets used by the settings window
# ---------------------------------------------------------------------------


class _Toggle(tk.Canvas):
    """40x23 pill toggle drawn with PIL so it matches the mockups exactly."""
    W, H = 40, 23

    def __init__(self, parent, variable, pal, S, bg, command=None):
        self.Wpx, self.Hpx = int(round(self.W * S)), int(round(self.H * S))
        super().__init__(parent, width=self.Wpx, height=self.Hpx, bg=bg, highlightthickness=0, bd=0,
                         cursor='hand2')
        self.var = variable
        self.pal = pal
        self.S = S
        self.command = command
        self._cache = {}
        self._img_id = self.create_image(0, 0, anchor='nw')
        self.bind('<Button-1>', self._click)
        self._render()

    def _image(self, on):
        if on in self._cache:
            return self._cache[on]
        pal, S = self.pal, self.S
        ss = 4
        W, H = self.Wpx * ss, self.Hpx * ss
        img = Image.new('RGBA', (W, H), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        r = H / 2.0
        if on:
            grad = _gradient(W, H, pal['accent'], pal['accent_deep'])
            mask = Image.new('L', (W, H), 0)
            ImageDraw.Draw(mask).rounded_rectangle([0, 0, W - 1, H - 1], radius=r, fill=255)
            img.paste(grad, (0, 0), mask)
            d.rounded_rectangle([ss // 2, ss // 2, W - 1 - ss // 2, H - 1 - ss // 2], radius=r - ss // 2,
                                outline=pal['accent_deep'], width=max(1, ss))
        else:
            d.rounded_rectangle([ss // 2, ss // 2, W - 1 - ss // 2, H - 1 - ss // 2], radius=r - ss // 2,
                                fill=pal['toggle_off'], outline=_mix(pal['toggle_off'], pal['text'], 0.16),
                                width=max(1, ss))
        kd = 17 * S * ss
        ky = (H - kd) / 2.0
        kx = (W - kd - 3 * S * ss) if on else (3 * S * ss)
        d.ellipse([kx, ky + 1.1 * S * ss, kx + kd, ky + kd + 1.1 * S * ss], fill=(15, 23, 42, 50))
        d.ellipse([kx, ky, kx + kd, ky + kd], fill=pal['toggle_knob_on'] if on else pal['toggle_knob_off'])
        photo = ImageTk.PhotoImage(img.resize((self.Wpx, self.Hpx), Image.LANCZOS))
        self._cache[on] = photo
        return photo

    def _render(self):
        self.itemconfig(self._img_id, image=self._image(bool(self.var.get())))

    def _click(self, e):
        self.var.set(not bool(self.var.get()))
        self._render()
        if self.command:
            self.command()


class _ThemeToggle(tk.Canvas):
    """64x30 pill with sun/moon icons and a gradient thumb."""
    W, H = 64, 30

    def __init__(self, parent, settings, S):
        self.settings = settings
        self.S = S
        self.pal = settings.pal
        self.theme = settings.theme
        self.wpx, self.hpx = int(round(self.W * S)), int(round(self.H * S))
        super().__init__(parent, width=self.wpx, height=self.hpx, bg=self.pal['topbar_bg'],
                         highlightthickness=0, bd=0, cursor='hand2')
        self._photo = None
        self.bind('<Button-1>', lambda e: self.settings.toggle_theme())
        self._render()

    def _render(self):
        pal, S, theme = self.pal, self.S, self.theme
        ss = 2
        W, H = self.wpx * ss, self.hpx * ss
        r = H / 2.0
        img = Image.new('RGBA', (W, H), (0, 0, 0, 0))
        mask = Image.new('L', (W, H), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, W - 1, H - 1], radius=r, fill=255)
        img.paste(Image.new('RGBA', (W, H), pal['scheme_pill_bg']), (0, 0), mask)
        d = ImageDraw.Draw(img)
        d.rounded_rectangle([ss // 2, ss // 2, W - 1 - ss // 2, H - 1 - ss // 2], radius=r - ss // 2,
                            outline=pal['scheme_pill_border'], width=max(1, ss))
        thumb_d = int(round(24 * S * ss))
        ty = (H - thumb_d) // 2
        tx = (W - int(round(3 * S * ss)) - thumb_d) if theme == 'dark' else int(round(3 * S * ss))
        c1, c2 = pal['scheme_thumb']
        grad = _gradient(thumb_d, thumb_d, c1, c2, 'vertical')
        tmask = Image.new('L', (thumb_d, thumb_d), 0)
        ImageDraw.Draw(tmask).ellipse([0, 0, thumb_d - 1, thumb_d - 1], fill=255)
        img.paste(grad, (tx, ty), tmask)
        isz = int(round(15 * S * ss))
        sun_c = pal['scheme_icon_on'] if theme == 'light' else pal['scheme_icon_off']
        moon_c = pal['scheme_icon_off'] if theme == 'light' else pal['scheme_icon_on']
        for name, col, cx_logical in (('sun', sun_c, 16), ('moon', moon_c, 48)):
            ic = _pil_icon(name, col, isz * 2, stroke=2.1).resize((isz, isz), Image.LANCZOS)
            img.alpha_composite(ic, (int(round(cx_logical * S * ss - isz / 2.0)),
                                     int(round(15 * S * ss - isz / 2.0))))
        self._photo = ImageTk.PhotoImage(img.resize((self.wpx, self.hpx), Image.LANCZOS))
        self.delete('all')
        self.create_image(0, 0, anchor='nw', image=self._photo)


class _NavItem(tk.Canvas):
    """Sidebar tab: rounded highlight, icon, label and optional badge."""
    HEIGHT = 42
    _bg_cache = {}
    _icon_cache = {}
    _badge_cache = {}

    def __init__(self, parent, settings, key, label, icon, badge, S):
        self.settings = settings
        self.key = key
        self.label = label
        self.icon = icon
        self.badge = badge
        self.S = S
        self.pal = settings.pal
        self.theme = settings.theme
        self.active = (settings.active_tab == key)
        self.hover = False
        self.hpx = int(round(self.HEIGHT * S))
        super().__init__(parent, width=1, height=self.hpx, highlightthickness=0, bd=0,
                         bg=self.pal['sidebar_bg'], cursor='hand2')
        self._bg_photo = None
        self._icon_photo = None
        self._badge_photo = None
        self.bind('<Configure>', lambda e: self._redraw())
        self.bind('<Enter>', self._on_enter)
        self.bind('<Leave>', self._on_leave)
        self.bind('<Button-1>', self._on_click)

    def _on_enter(self, e):
        self.hover = True
        self._redraw()

    def _on_leave(self, e):
        self.hover = False
        self._redraw()

    def _on_click(self, e):
        self.settings.select_tab(self.key)

    def _bg(self, w):
        pal, S, h = self.pal, self.S, self.hpx
        active, hover = self.active, (self.hover and not self.active)
        key = (id(pal), w, h, active, hover)
        if key in _NavItem._bg_cache:
            return _NavItem._bg_cache[key]
        if not active and not hover:
            return None
        if active:
            fill_c, border, bw = pal['nav_active_bg'], pal['nav_active_border'], max(1.0, 1.0 * S)
        else:
            fill_c, border, bw = pal['nav_hover'], None, 0
        img = _composite_rounded(w, h, max(2, int(round(11 * S))), Image.new('RGBA', (w, h), fill_c),
                                 border=border, border_w=bw)
        photo = ImageTk.PhotoImage(img)
        _NavItem._bg_cache[key] = photo
        return photo

    def _redraw(self):
        if not self.winfo_exists():
            return
        w = self.winfo_width()
        if w <= 1:
            w = int(round(188 * self.S))
        h = self.hpx
        pal, S = self.pal, self.S
        self.delete('all')
        self._bg_photo = self._bg(w)
        if self._bg_photo is not None:
            self.create_image(0, 0, anchor='nw', image=self._bg_photo)
        icol = pal['nav_icon_active'] if self.active else pal['nav_icon']
        isz = int(round(18 * S))
        ikey = (id(pal), icol, self.icon, isz)
        iphoto = _NavItem._icon_cache.get(ikey)
        if iphoto is None:
            pil = _pil_icon(self.icon, icol, isz * 2, stroke=1.8).resize((isz, isz), Image.LANCZOS)
            iphoto = ImageTk.PhotoImage(pil)
            _NavItem._icon_cache[ikey] = iphoto
        self._icon_photo = iphoto
        self.create_image(int(round(13 * S)), h // 2, anchor='w', image=iphoto)
        tcol = pal['nav_active_text'] if self.active else pal['nav_text']
        self.create_text(int(round(42 * S)), h // 2, text=self.label, anchor='w', fill=tcol,
                         font=_ui_font(13.2 * S, bold=self.active))
        if self.badge:
            fnt = _ui_font(9.2 * S, bold=True)
            txt = self.badge.upper()
            bw = max(int(round(18 * S)), tkfont.Font(font=fnt).measure(txt) + int(round(14 * S)))
            bh = int(round(18 * S))
            bkey = (id(pal), txt, bw, bh, fnt)
            bphoto = _NavItem._badge_cache.get(bkey)
            if bphoto is None:
                bimg = Image.new('RGBA', (bw, bh), (0, 0, 0, 0))
                mask = Image.new('L', (bw, bh), 0)
                ImageDraw.Draw(mask).rounded_rectangle([0, 0, bw - 1, bh - 1], radius=bh // 2, fill=255)
                bimg.paste(Image.new('RGBA', (bw, bh), pal['nav_badge_bg']), (0, 0), mask)
                bphoto = ImageTk.PhotoImage(bimg)
                _NavItem._badge_cache[bkey] = bphoto
            self._badge_photo = bphoto
            bx = w - int(round(12 * S)) - bw
            self.create_image(bx, (h - bh) // 2, anchor='nw', image=bphoto)
            self.create_text(bx + bw // 2, h // 2, text=txt, fill=pal['nav_badge_text'], font=fnt,
                             anchor='center')


class _KeycapStrip(tk.Canvas):
    """Preview strip inside the hotkey card: PREVIEW + key caps + hint."""
    H_LOGICAL = 52

    def __init__(self, parent, settings, S, pal, theme):
        self.settings = settings
        self.S = S
        self.pal = pal
        self.theme = theme
        self.hpx = int(round(self.H_LOGICAL * S))
        super().__init__(parent, width=1, height=self.hpx, bg=pal['card_bg'], highlightthickness=0, bd=0)
        self._photos = []
        self._last_w = 0
        self.bind('<Configure>', self._on_configure)

    def _on_configure(self, e):
        if e.width != self._last_w:
            self._last_w = e.width
            self.redraw()

    def refresh(self):
        self.redraw()

    def _keycap_pil(self, kw, kh):
        pal, S = self.pal, self.S
        ss = 2
        W, H = kw * ss, kh * ss
        img = Image.new('RGBA', (W, H), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        r = int(round(9 * S * ss))
        edge = max(2, int(round(3 * S * ss)))
        bw = max(1, int(round(1.0 * S * ss)))
        d.rounded_rectangle([0, 0, W - 1, H - 1], radius=r, fill=pal['keycap_bottom'])
        d.rounded_rectangle([0, 0, W - 1, H - 1 - edge], radius=r, fill=pal['keycap_border'])
        d.rounded_rectangle([bw, bw, W - 1 - bw, H - 1 - edge], radius=max(1, r - bw), fill=pal['keycap_bg'])
        return img.resize((kw, kh), Image.LANCZOS)

    def redraw(self):
        if not self.winfo_exists():
            return
        w = self.winfo_width()
        if w <= 1:
            w = self._last_w or int(round(600 * self.S))
        pal, S, h = self.pal, self.S, self.hpx
        self.delete('all')
        self._photos = []
        ss = 2
        W, H = w * ss, h * ss
        bg = Image.new('RGBA', (W, H), (0, 0, 0, 0))
        mask = Image.new('L', (W, H), 0)
        R = int(round(14 * S * ss))
        ImageDraw.Draw(mask).rounded_rectangle([0, -R, W - 1, H - 1], radius=R, fill=255)
        bg.paste(Image.new('RGBA', (W, H), pal['keycaps_bg']), (0, 0), mask)
        ImageDraw.Draw(bg).line([(0, max(1, ss // 2)), (W, max(1, ss // 2))], fill=pal['line_soft'],
                                width=max(1, ss))
        p_bg = ImageTk.PhotoImage(bg.resize((w, h), Image.LANCZOS))
        self._photos.append(p_bg)
        self.create_image(0, 0, anchor='nw', image=p_bg)
        cy = h // 2
        f_lab = _ui_font(10 * S, bold=True)
        self.create_text(int(round(18 * S)), cy, text='PREVIEW', anchor='w', fill=pal['text_faint'], font=f_lab)
        x = int(round(18 * S)) + tkfont.Font(font=f_lab).measure('PREVIEW') + int(round(16 * S))
        keys = self.settings._hotkey_keys()
        f_key = _ui_font(12.5 * S, bold=True)
        fk = tkfont.Font(font=f_key)
        f_plus = _ui_font(12.5 * S)
        fp = tkfont.Font(font=f_plus)
        kh = int(round(30 * S))
        pad = int(round(11 * S))
        ky = (h - kh) // 2
        for i, k in enumerate(keys):
            if i:
                self.create_text(x, cy, text='+', anchor='w', fill=pal['keycap_plus'], font=f_plus)
                x += fp.measure('+') + int(round(10 * S))
            kw = max(int(round(32 * S)), fk.measure(k) + 2 * pad)
            photo = ImageTk.PhotoImage(self._keycap_pil(kw, kh))
            self._photos.append(photo)
            self.create_image(x, ky, anchor='nw', image=photo)
            self.create_text(x + kw // 2, cy - int(round(1.5 * S)), text=k, anchor='center',
                             fill=pal['keycap_text'], font=f_key)
            x += kw
        hint = 'Works system-wide · applies immediately'
        f_hint = _ui_font(11.5 * S)
        hw = tkfont.Font(font=f_hint).measure(hint)
        hx = w - int(round(18 * S)) - hw
        if hx > x + int(round(14 * S)):
            self.create_text(w - int(round(18 * S)), cy, text=hint, anchor='e', fill=pal['text_faint'],
                             font=f_hint)


class ZeroKeysApp:
    def __init__(self):
        self.cfg = Config()
        self.theme = self.cfg.data.get('theme', 'light')
        if self.theme not in PALETTES:
            self.theme = 'light'
        self.rec = Recorder(self.cfg)
        self.trans = Transcriber(self.cfg)
        self.words = set()
        self._load_dict()
        self.root = None
        self.overlay = None
        self.settings_win = None
        self._settings_active = False
        self.tray_icon = None
        self.polisher = None
        self._gen = 0
        self._gen_lock = threading.Lock()
        self._trans_lock = threading.Lock()
        self._stream = None
        self._ready = False
        self._caret_hwnd = 0
        self._hk_reload = threading.Event()
        self._hk_thread = None
        self.model_loader = None

    def _load_dict(self):
        if DICT_FILE.exists():
            self.words = set(json.loads(DICT_FILE.read_text()))

    def _save_dict(self, text):
        for w in re.findall(r"[a-zA-Z']+", text):
            w = w.lower()
            if len(w) > 2 and w not in self.words:
                self.words.add(w)
        DICT_FILE.write_text(json.dumps(sorted(self.words)))

    def _overlay_hwnd(self):
        try:
            return _root_hwnd(self.overlay.window)
        except Exception:
            return 0

    def _remember_caret_hwnd(self):
        """Note which window owns the keyboard right now, so the transcript can
        be pasted back there later. The pill itself never counts."""
        fg = _foreground_hwnd()
        if fg and fg != self._overlay_hwnd():
            self._caret_hwnd = fg

    def inject(self, text):
        """Put `text` on the clipboard and paste it at the user's caret.

        Returns False only when pasting is known to be impossible (the target
        runs elevated, or its window is gone), in which case the caller tells
        the user to press Ctrl+V themselves.
        """
        pyperclip.copy(text)
        time.sleep(0.04)   # let the clipboard publish the text before pasting
        # Ctrl+V goes to whatever window owns the keyboard. If the pill somehow
        # has it (or nothing does), hand the keyboard back to the window that had
        # the caret when dictation started.
        fg = _foreground_hwnd()
        caret = getattr(self, '_caret_hwnd', 0)
        target = fg
        if (not fg or fg == self._overlay_hwnd()) and caret != self._overlay_hwnd():
            if not _window_alive(caret):
                return False
            # SetForegroundWindow is blocked by the Windows foreground lock while
            # another process owns the keyboard; _restore_foreground works around
            # it and reports whether the keyboard actually moved.
            if not _restore_foreground(caret):
                return False
            target = caret
        if target and not _keystrokes_reach(target):
            # The app at the caret is running elevated; injected keys would be
            # swallowed. Leave the text on the clipboard and say so.
            return False
        _press_ctrl_v()
        return True

    def on_hotkey(self):
        if not self._ready or not self.overlay:
            return
        loader = self.model_loader
        if loader is not None and getattr(loader, 'alive', False):
            return
        # Remember who owns the caret before anything in this app can take it.
        self._remember_caret_hwnd()
        with self._gen_lock:
            self._gen += 1
            gen = self._gen
        # free the microphone from the settings level meter before recording
        if self.settings_win and self.settings_win.win.winfo_exists():
            try:
                self.settings_win.pause_meter()
            except Exception:
                pass
        was_rec = bool(self.rec.is_rec)
        starting = None
        if not was_rec:
            old = self._stream
            if old is not None and old.alive:
                try:
                    old.abort()
                except Exception:
                    pass
            self._stream = None
            try:
                self.rec.stream_session = None
            except Exception:
                pass
            # Attach the live transcriber before the stream starts so the very
            # first audio block is captured for streaming. A custom connector
            # can turn live chunking off (send the whole clip in one request).
            conn = _connector_ready(self.cfg)
            if not conn or _connector_live(self.cfg):
                starting = StreamDictation(
                    self._stream_transcribe,
                    on_progress=lambda text, n, g=gen: self._on_stream_progress(g, text, n),
                    profile=_stream_profile(self.cfg['model'], connector=conn))
                self._stream = starting
                try:
                    self.rec.stream_session = starting
                except Exception:
                    pass
        try:
            r = self.rec.toggle()
        except Exception as e:
            if starting is not None:
                try:
                    starting.abort()
                except Exception:
                    pass
                if self._stream is starting:
                    self._stream = None
            elif was_rec and self._stream is not None and self._stream.alive:
                try:
                    self._stream.abort()
                except Exception:
                    pass
            try:
                self.rec.stream_session = None
            except Exception:
                pass
            self.overlay.set_status(f'Mic error: {e}')
            return
        if r is True:
            self.overlay.set_status('recording')
            return
        # Recording just stopped (or a stubbed/legacy recorder returned audio).
        sess = self._stream if was_rec else None
        try:
            self.rec.stream_session = None
        except Exception:
            pass
        if starting is not None:
            try:
                starting.abort()
            except Exception:
                pass
            if self._stream is starting:
                self._stream = None
        self.overlay.set_status('transcribing')
        if (sess is not None and sess.alive and sess.fed_samples > 0
                and r is not None and int(np.asarray(r).size) == sess.fed_samples):
            sess.finish(lambda text, err, g=gen: self._on_stream_done(g, text, err))
            return
        if sess is not None and sess.alive:
            try:
                sess.abort()
            except Exception:
                pass
        if r is None:
            self.overlay.set_status('No audio')
            return
        threading.Thread(target=self._do_transcribe, args=(r, gen), daemon=True).start()

    def _stream_transcribe(self, audio):
        with self._trans_lock:
            return self.trans.transcribe_chunk(audio)

    def _on_stream_progress(self, gen, text, n):
        """Worker thread: some live phrases are already transcribed."""
        try:
            self.root.after(0, lambda g=gen, t=text: self._stream_progress_ui(g, t))
        except Exception:
            pass

    def _stream_progress_ui(self, gen, text):
        with self._gen_lock:
            if gen != self._gen:
                return
        if self.overlay is not None and getattr(self.overlay, '_kind', None) == 'recording':
            try:
                self.overlay.set_live_words(len(text.split()))
            except Exception:
                pass

    def _on_stream_done(self, gen, text, err):
        """Worker thread: the live session finished (or failed)."""
        if err is not None:
            with self._gen_lock:
                current = gen == self._gen
            if current:
                self.root.after(0, lambda: self.overlay.set_status('Error'))
                self.root.after(0, lambda e=err: print(f'Transcribe error: {e}'))
            return
        self._after_transcript(gen, text)

    def _after_transcript(self, gen, text):
        """Worker thread: clean/polish `text`, then hand it to the UI thread."""
        with self._gen_lock:
            if gen != self._gen:
                return
        text = str(text or '').strip()
        if not text:
            with self._gen_lock:
                if gen == self._gen:
                    self.root.after(0, lambda: self.overlay.set_status('No speech detected'))
            return
        self.root.after(0, lambda g=gen: self._update_polish_status(g))
        try:
            cleaned = self.polisher.polish(text)
            self._save_dict(text)
        except Exception as e:
            with self._gen_lock:
                if gen == self._gen:
                    self.root.after(0, lambda: self.overlay.set_status('Error'))
                    self.root.after(0, lambda e=e: print(f'Transcribe error: {e}'))
            return
        self.root.after(0, lambda g=gen, t=cleaned: self._finish_transcribe(g, t))

    def _do_transcribe(self, audio, gen):
        try:
            with self._trans_lock:
                text = self.trans.transcribe(audio)
        except Exception as e:
            with self._gen_lock:
                if gen == self._gen:
                    self.root.after(0, lambda: self.overlay.set_status('Error'))
                    self.root.after(0, lambda e=e: print(f'Transcribe error: {e}'))
            return
        self._after_transcript(gen, text)

    def _update_polish_status(self, gen):
        with self._gen_lock:
            if gen == self._gen:
                self.overlay.set_status('polishing' if self.cfg['polish_enabled'] else 'cleaning')

    def _finish_transcribe(self, gen, text):
        with self._gen_lock:
            if gen != self._gen:
                return
        pasted = True
        if self.cfg['auto_paste']:
            # inject() returns False only when it knows the keystrokes cannot
            # reach the app at the caret (e.g. it runs elevated).
            pasted = self.inject(text) is not False
        else:
            pyperclip.copy(text)
            pasted = False
        if hasattr(self.overlay, 'show_result'):
            self.overlay.show_result(text, copied=not pasted)
        else:
            self.overlay.set_status('Done')

    def _ensure_msg_queue(self):
        msg = ctypes.wintypes.MSG()
        ctypes.windll.user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0x0001)

    def _try_register(self, mod, vk):
        return ctypes.windll.user32.RegisterHotKey(None, 1, mod, vk)

    def run_hotkey_pump(self):
        self._ensure_msg_queue()
        user32 = ctypes.windll.user32
        WM_USER = 0x0400
        mod, vk = self.cfg['hotkey_mod'], self.cfg['hotkey_vk']
        ok = self._try_register(mod, vk)
        if not ok:
            kernel32 = ctypes.windll.kernel32
            err = kernel32.GetLastError()
            self.root.after(0, lambda e=err: mb.showerror(
                'Hotkey Error',
                f'Failed to register hotkey (error {e}).\n\n'
                f'Change hotkey in Settings to a different combination.'))
            return
        msg = ctypes.wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == 0x0312:
                self.on_hotkey()
            elif msg.message == WM_USER and self._hk_reload.is_set():
                self._hk_reload.clear()
                user32.UnregisterHotKey(None, 1)
                mod, vk = self.cfg['hotkey_mod'], self.cfg['hotkey_vk']
                self._try_register(mod, vk)
        user32.UnregisterHotKey(None, 1)

    def create_tray(self):
        def _theme_label(item):
            return 'Switch to light theme' if self.theme == 'dark' else 'Switch to dark theme'
        menu = pystray.Menu(
            pystray.MenuItem('Settings', lambda: self.root.after(0, self.open_settings)),
            pystray.MenuItem('Toggle Mic', lambda: self.root.after(0, self.on_hotkey)),
            pystray.MenuItem(_theme_label, lambda: self.root.after(0, self.toggle_theme)),
            pystray.MenuItem('Exit', lambda: self.root.after(0, self._on_close)),
        )
        self.tray_icon = pystray.Icon('ZeroKeys', make_tray_icon(), 'ZeroKeys', menu)
        self.tray_icon.on_left_click = lambda: self.root.after(0, self.toggle_overlay)
        threading.Thread(target=self.tray_icon.run, daemon=True).start()

    def toggle_overlay(self):
        if not self._ready or not self.overlay:
            return
        if self.overlay.window.winfo_viewable():
            self.overlay.hide()
        else:
            self.overlay.show()

    def create_overlay(self):
        self.overlay = ZeroKeysOverlay(self)
        self._tk_drain_job = None
        self._schedule_tk_drain()

    def _schedule_tk_drain(self):
        try:
            self._tk_drain_job = self.root.after(250, self._tk_drain_tick)
        except Exception:
            self._tk_drain_job = None

    def _tk_drain_tick(self):
        self._tk_drain_job = None
        _drain_deferred_tk()
        if self.overlay is not None:
            self._schedule_tk_drain()

    def _settings_open(self):
        return bool(self._settings_active)

    def _sync_overlay_topmost(self):
        if not self.overlay:
            return
        try:
            top = bool(self.cfg['ontop']) and not self._settings_open()
            self.overlay.window.attributes('-topmost', top)
        except Exception:
            pass

    def open_settings(self):
        if self.settings_win and self.settings_win.win.winfo_exists():
            self._settings_active = True
            self.settings_win.reopen()
            # Drop the overlay's topmost flag *before* raising settings:
            # HWND_NOTOPMOST parks the overlay above normal windows.
            self._sync_overlay_topmost()
            sw = self.settings_win.win
            sw.deiconify()
            sw.lift()
            try:
                sw.focus_force()
            except Exception:
                pass
            return
        self._settings_active = True
        self._sync_overlay_topmost()
        self.settings_win = SettingsWindow(self)
        sw = self.settings_win.win
        try:
            sw.update_idletasks()
            sw.lift()
            sw.focus_force()
        except Exception:
            pass

    def _close_settings(self):
        if self.settings_win:
            self.settings_win.cancel()

    # ------------------------------------------------------------- theming --
    def set_theme(self, theme, persist=True):
        if theme not in PALETTES:
            theme = 'light'
        self.theme = theme
        try:
            ctk.set_appearance_mode(theme)
        except Exception:
            pass
        if self.cfg.data.get('theme') != theme:
            self.cfg['theme'] = theme
            if persist:
                try:
                    self.cfg.save()
                except Exception:
                    pass
        if self.overlay:
            try:
                self.overlay.set_theme(theme)
            except Exception:
                pass
        if self.settings_win and self.settings_win.win.winfo_exists():
            try:
                self.settings_win.apply_theme(theme)
            except Exception:
                pass
        if self.tray_icon is not None:
            try:
                self.tray_icon.update_menu()
            except Exception:
                pass

    def toggle_theme(self):
        self.set_theme('dark' if self.theme == 'light' else 'light')

    def start_ui(self):
        self.theme = self.cfg.data.get('theme', 'light')
        if self.theme not in PALETTES:
            self.theme = 'light'
        ctk.set_appearance_mode(self.theme)
        ctk.set_default_color_theme('green')
        self.root = ctk.CTk()
        self.root.withdraw()
        self.root.title('ZeroKeys')
        self.root.protocol('WM_DELETE_WINDOW', self._on_close)
        _init_fonts(self.root)
        self.create_overlay()
        self.polisher = Polisher(self.cfg, lambda msg: self.root.after(0, lambda m=msg: self.overlay.set_status(m)))
        self.create_tray()
        self.root.after(0, self._start_bg)
        self.root.mainloop()

    def _start_bg(self):
        t = threading.Thread(target=self.run_hotkey_pump, daemon=True)
        t.start()
        self._hk_thread = t
        self.root.after(100, self.overlay.update_waveform)
        self._start_startup_load()

    def _start_startup_load(self):
        if self.model_loader is not None and self.model_loader.alive:
            return
        if _connector_ready(self.cfg):
            # A custom connector needs no local model: skip the loader entirely.
            try:
                self.overlay.set_status('Ready')
                self.overlay.show()
            except Exception:
                pass
            self._ready = True
            return
        model = self.cfg['model']
        if model not in MODEL_INFO:
            model = 'base.en'
        loader = ModelLoader(self, model, modal=False, context='startup',
                             on_ready=lambda wm, m=model: self._on_startup_ready(m, wm),
                             on_cancel=self._on_startup_cancel,
                             cancel_label='Quit')
        self.model_loader = loader
        loader.start()

    def _on_startup_ready(self, model, wm):
        self.trans.use_model(model, wm)
        try:
            self.overlay.set_status('Ready')
            self.overlay.show()
        except Exception:
            pass
        self._ready = True

    def _on_startup_cancel(self):
        self._on_close()

    def _on_close(self):
        try:
            if self.model_loader is not None:
                self.model_loader.close()
        except Exception:
            pass
        try:
            if self.rec and self.rec.stream:
                self.rec.stream.stop(); self.rec.stream.close()
        except Exception:
            pass
        try:
            if self.tray_icon:
                self.tray_icon.stop()
        except Exception:
            pass
        try:
            if self.settings_win and self.settings_win.win.winfo_exists():
                self.settings_win._stop_meter()
        except Exception:
            pass
        self.root.destroy()
        os._exit(0)

    def reload(self):
        self.cfg = Config()
        self.rec.cfg = self.cfg
        self.trans.cfg = self.cfg
        if self.polisher is not None:
            self.polisher.cfg = self.cfg
        theme = self.cfg.data.get('theme', self.theme)
        if theme not in PALETTES:
            theme = 'light'
        if theme != self.theme:
            self.set_theme(theme, persist=False)
        if self.overlay:
            try:
                self.overlay.refresh()
            except Exception:
                pass
            self._sync_overlay_topmost()
        if self._settings_open():
            try:
                self.settings_win.win.lift()
            except Exception:
                pass
        if self._hk_thread and self._hk_thread.is_alive():
            self._hk_reload.set()
            ctypes.windll.user32.PostThreadMessageW(self._hk_thread.ident, 0x0400, 0, 0)

    def uninstall(self):
        sure = mb.askyesno('Uninstall', 'Remove ZeroKeys and all its data (models, config, learned words)?')
        if not sure:
            return
        try:
            import shutil
            if CFG.exists():
                shutil.rmtree(CFG)
        except Exception:
            pass
        autostart_set(Path(sys.executable), False)
        try:
            k = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                               r'Software\Microsoft\Windows\CurrentVersion\Uninstall', 0, winreg.KEY_SET_VALUE)
            winreg.DeleteKey(k, 'ZeroKeys')
            winreg.CloseKey(k)
        except Exception:
            pass
        mb.showinfo('Uninstall', 'Data deleted. Use "Add or Remove Programs" to finish removal.')
        self._on_close()


class ZeroKeysOverlay:
    """Floating glass pill (384x70 logical px) drawn on a single canvas."""
    W_LOGICAL, H_LOGICAL, RADIUS = 384, 70, 35

    def __init__(self, app):
        self.app = app
        self.theme = app.theme
        self.pal = PALETTES[self.theme]
        self.S = _dpi_scale(app.root)
        self.W = self._px(self.W_LOGICAL)
        self.H = self._px(self.H_LOGICAL)
        self.R = self._px(self.RADIUS)
        self._full_W = self.W
        self._full_H = self.H
        self._full_R = self.R
        self._collapsed = False
        self._drag_moved = False
        self._press_on_mic = False
        self.window = tk.Toplevel(app.root)
        self.window.overrideredirect(True)
        self.window.attributes('-topmost', bool(app.cfg['ontop']))
        self.visible = False
        self._drag_data = {'x': 0, 'y': 0}
        self._imgs = {}
        self._dyn = {}
        self._kind = 'idle'
        self._title = 'Ready when you are'
        self._sub = 'Hotkey or tap the mic'
        self._dots_on = False
        self._rec_started = None
        self._process_t0 = None
        self._transient_seq = 0
        self._levels = None
        self._live_words = 0
        self._rec_label_id = None
        self._spin_angle = 0
        self._f_title = _ui_font(14 * self.S, bold=True)
        self._f_sub = _ui_font(11.5 * self.S)
        self._f_rec = _ui_font(9.5 * self.S, bold=True)
        self._f_timer = _ui_font(14.5 * self.S, bold=True, mono=True)
        self._f_kbd = _ui_font(11 * self.S, bold=True)
        self._build()
        self._bind_drag()
        self.window.withdraw()
        self._render()

    # ----- geometry helpers -------------------------------------------------
    def _px(self, v):
        return int(round(v * self.S))

    def _hwnd(self):
        try:
            return ctypes.windll.user32.GetParent(self.window.winfo_id()) or None
        except Exception:
            return None

    def _apply_effects(self):
        """Layered translucency + rounded window region; needs the mapped native window."""
        try:
            self.window.update_idletasks()
        except Exception:
            pass
        try:
            self.window.attributes('-alpha', self.pal['overlay_alpha'])
        except Exception:
            pass
        self._set_shape()

    # ----- window effects ---------------------------------------------------
    def _set_shape(self):
        try:
            hwnd = self._hwnd()
            if not hwnd:
                return
            _make_hud_window(hwnd)
            rgn = ctypes.windll.gdi32.CreateRoundRectRgn(0, 0, self.W + 1, self.H + 1, 2 * self.R, 2 * self.R)
            if rgn:
                ctypes.windll.user32.SetWindowRgn(hwnd, rgn, True)
        except Exception:
            pass

    # ----- construction -----------------------------------------------------
    def _build(self):
        cfg = self.app.cfg.data
        x, y = cfg.get('overlay_x'), cfg.get('overlay_y')
        wa = _work_area()
        if wa:
            l, t, r, b = wa
        else:
            l, t, r, b = 0, 0, self.window.winfo_screenwidth(), self.window.winfo_screenheight()
        if x is None or y is None:
            x = l + (r - l - self.W) // 2
            y = b - self.H - self._px(18)
        else:
            x = max(l - self.W // 3, min(int(x), r - 2 * self.W // 3))
            y = max(t, min(int(y), b - self._px(12)))
        self.window.geometry(f'{self.W}x{self.H}+{int(x)}+{int(y)}')
        self.window.configure(bg=self.pal['pill_bg_solid'])
        self.canvas = tk.Canvas(self.window, width=self.W, height=self.H, bg=self.pal['pill_bg_solid'],
                                highlightthickness=0, bd=0)
        self.canvas.pack(fill='both', expand=True)
        self._bg_id = self.canvas.create_image(0, 0, anchor='nw', tags='bg')
        cx, cy = self._px(34), self._px(35)
        self._pulse_id = self.canvas.create_oval(cx, cy, cx, cy, outline='', width=max(1, self._px(1.6)),
                                                 state='hidden', tags='pulse')
        r = self._px(27.5)
        self._spin_id = self.canvas.create_arc(cx - r, cy - r, cx + r, cy + r, start=0, extent=230, style='arc',
                                               outline=self.pal['spin'], width=max(2, self._px(2.6)),
                                               state='hidden', tags='spin')
        self._mic_id = self.canvas.create_image(self._px(11), self._px(11), anchor='nw', tags='mic')
        if cfg.get('overlay_collapsed'):
            # Compact mode on startup: restore without saving a new pill position.
            self._apply_collapsed(True, save=False)

    def _bind_drag(self):
        self.window.bind('<Button-1>', self._drag_start)
        self.window.bind('<B1-Motion>', self._drag_move)
        self.window.bind('<ButtonRelease-1>', self._drag_end)

    def _drag_start(self, e):
        self._drag_data['x'] = e.x_root
        self._drag_data['y'] = e.y_root
        self._drag_moved = False
        # Did the press land on the mic disc? The mic sits at 11..57 logical
        # px in both pill and circle modes. This is the single source of
        # truth for click routing — no canvas tag bindings, so the press and
        # release can never be routed twice or out of order.
        self._press_on_mic = (self._px(10) <= e.x <= self._px(58)
                              and self._px(10) <= e.y <= self._px(58))

    def _drag_move(self, e):
        dx = e.x_root - self._drag_data['x']
        dy = e.y_root - self._drag_data['y']
        if abs(dx) >= 3 or abs(dy) >= 3:
            self._drag_moved = True
        x = self.window.winfo_x() + dx
        y = self.window.winfo_y() + dy
        self.window.geometry(f'+{x}+{y}')
        self._drag_data['x'] = e.x_root
        self._drag_data['y'] = e.y_root

    def _drag_end(self, e):
        try:
            if not self._drag_moved:
                if self._press_on_mic:
                    # Mic disc: controls dictation only — never collapses
                    # or expands the overlay.
                    self._mic_handler(e)
                elif self._collapsed:
                    # Body ring in circle mode expands the pill.
                    self.expand()
                else:
                    # Pill body collapses to the mic circle.
                    self.collapse()
                return
            cfg = self.app.cfg.data
            cfg['overlay_x'] = self.window.winfo_x()
            cfg['overlay_y'] = self.window.winfo_y()
            self.app.cfg.save()
        finally:
            self._press_on_mic = False

    # ----- compact mic-circle mode ------------------------------------------
    def _apply_collapsed(self, collapsed, save=True):
        self._collapsed = bool(collapsed)
        if self._collapsed:
            self.W = self.H = self._px(68)
            self.R = self._px(34)
        else:
            self.W, self.H, self.R = self._full_W, self._full_H, self._full_R
        cfg = self.app.cfg.data
        if save:
            x, y = self.window.winfo_x(), self.window.winfo_y()
            cfg['overlay_x'] = x
            cfg['overlay_y'] = y
            cfg['overlay_collapsed'] = self._collapsed
            self.app.cfg.save()
        else:
            x, y = cfg.get('overlay_x'), cfg.get('overlay_y')
            wa = _work_area()
            if wa:
                l, t, r, b = wa
            else:
                l, t, r, b = 0, 0, self.window.winfo_screenwidth(), self.window.winfo_screenheight()
            if x is None or y is None:
                x = l + (r - l - self.W) // 2
                y = b - self.H - self._px(18)
            else:
                x = max(l - self.W // 3, min(int(x), r - 2 * self.W // 3))
                y = max(t, min(int(y), b - self._px(12)))
        self.window.geometry(f'{self.W}x{self.H}+{int(x)}+{int(y)}')
        self.canvas.configure(width=self.W, height=self.H)
        self._set_shape()
        self._render()

    def collapse(self):
        """Shrink to a mic circle (same artwork as the pill's mic button)."""
        self._apply_collapsed(True)

    def expand(self):
        """Restore the full pill."""
        self._apply_collapsed(False)

    def _mic_handler(self, e):
        # Mic disc press: dictation only — never collapses/expands.
        self.app.on_hotkey()
        return 'break'

    # ----- show / hide ------------------------------------------------------
    def show(self):
        self.visible = True
        self.window.deiconify()
        self.window.lift()
        try:
            top = bool(self.app.cfg['ontop']) and not self.app._settings_open()
            self.window.attributes('-topmost', top)
            if not top and self.app._settings_open():
                # HWND_NOTOPMOST parks the overlay above normal windows.
                self.app.settings_win.win.lift()
        except Exception:
            pass
        self._apply_effects()

    def hide(self):
        self.visible = False
        self.window.withdraw()

    # ----- generated images -------------------------------------------------
    def _pill_image(self, kind):
        key = ('pill', self.theme, kind)
        if key in self._imgs:
            return self._imgs[key]
        pal = self.pal
        border = {
            'idle': pal['pill_border'],
            'recording': _mix(pal['pill_border'], pal['pulse_color'], 0.55 if self.theme == 'light' else 0.42),
            'busy': pal['pill_border_proc'],
            'done': pal['pill_border_done'],
            'copied': pal['pill_border_done'],
            'empty': pal['pill_border_warn'],
            'error': pal['pill_border_warn'],
        }.get(kind, pal['pill_border'])
        grad = _gradient(self.W, self.H, pal['pill_top'], pal['pill_bot'])
        img = _composite_rounded(self.W, self.H, self.R, grad, border=border,
                                 border_w=max(1.3, 1.35 * self.S))
        photo = ImageTk.PhotoImage(img)
        self._imgs[key] = photo
        return photo

    def _bubble_image(self, kind):
        """Compact-mode backdrop: a small glass circle that surrounds the mic.

        The mic button keeps its pill size at the centre; this ring is the
        body around it — clicking it expands back to the full pill.
        """
        key = ('bubble', self.theme, kind)
        if key in self._imgs:
            return self._imgs[key]
        pal = self.pal
        d = self._px(68)
        border = {
            'idle': pal['pill_border'],
            'recording': _mix(pal['pill_border'], pal['pulse_color'], 0.55 if self.theme == 'light' else 0.42),
            'busy': pal['pill_border_proc'],
            'done': pal['pill_border_done'],
            'copied': pal['pill_border_done'],
            'empty': pal['pill_border_warn'],
            'error': pal['pill_border_warn'],
        }.get(kind, pal['pill_border'])
        grad = _gradient(d, d, pal['pill_top'], pal['pill_bot'])
        img = _composite_rounded(d, d, d // 2, grad, border=border,
                                 border_w=max(1.3, 1.35 * self.S))
        photo = ImageTk.PhotoImage(img)
        self._imgs[key] = photo
        return photo

    def _mic_image(self, cat, d=None):
        key = ('mic', self.theme, cat, d)
        if key in self._imgs:
            return self._imgs[key]
        pal = self.pal
        if d is None:
            d = self._px(46)
        ss = 4
        S = d * ss
        c1, c2 = pal['mic_' + cat]
        border = pal['mic_' + cat + '_border']
        icon_c = pal['mic_' + cat + '_icon']
        fill = _gradient(S, S, c1, c2, 'diag')
        mask = Image.new('L', (S, S), 0)
        ImageDraw.Draw(mask).ellipse([0, 0, S - 1, S - 1], fill=255)
        img = Image.new('RGBA', (S, S), (0, 0, 0, 0))
        img.paste(fill, (0, 0), mask)
        dr = ImageDraw.Draw(img)
        bw = max(2, int(round(1.4 * self.S * ss)))
        dr.ellipse([bw // 2, bw // 2, S - 1 - bw // 2, S - 1 - bw // 2], outline=border, width=bw)
        hl = Image.new('RGBA', (S, S), (0, 0, 0, 0))
        hd = ImageDraw.Draw(hl)
        hd.arc([bw * 2, bw * 2, S - 1 - bw * 2, S - 1 - bw * 2], 208, 322,
               fill=(255, 255, 255, 64), width=max(2, int(S * 0.022)))
        img.alpha_composite(hl)
        icon_name = {'idle': 'mic', 'rec': 'stop', 'proc': 'mic', 'done': 'check', 'warn': 'alert'}[cat]
        isz = int(round(d * 21.0 / 46.0 * ss))
        icon = _pil_icon(icon_name, icon_c, isz, stroke=2.4 if icon_name == 'check' else 1.9)
        off = (S - isz) // 2
        img.alpha_composite(icon, (off, off))
        photo = ImageTk.PhotoImage(img.resize((d, d), Image.LANCZOS))
        self._imgs[key] = photo
        return photo

    def _keycap_image(self, w, h):
        key = ('kbd', self.theme, w, h)
        if key in self._imgs:
            return self._imgs[key]
        pal = self.pal
        ss = 4
        W, H = w * ss, h * ss
        edge = max(2, int(round(self._px(1.8) * ss)))
        inset = max(1, int(round(max(1.0, 1.0 * self.S) * ss)))
        r = int(round(self._px(6) * ss))
        img = Image.new('RGBA', (W, H), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle([0, 0, W - 1, H - 1], radius=r, fill=pal['kbd_bottom'])
        d.rounded_rectangle([0, 0, W - 1, H - 1 - int(edge * 0.55)], radius=r, fill=pal['kbd_border'])
        d.rounded_rectangle([inset, inset, W - 1 - inset, H - 1 - edge], radius=max(1, r - inset),
                            fill=pal['kbd_bg'])
        photo = ImageTk.PhotoImage(img.resize((w, h), Image.LANCZOS))
        self._imgs[key] = photo
        return photo

    # ----- text helpers -----------------------------------------------------
    def _txt(self, x, y, text, font, fill, anchor='w', tag='dyn'):
        return self.canvas.create_text(self._px(x), self._px(y), text=text, font=font, fill=fill,
                                       anchor=anchor, tags=tag)

    def _draw_keycaps(self):
        keys = self._hotkey_keys()
        if not keys:
            return
        fnt = tkfont.Font(font=self._f_kbd)
        pad = max(4, self._px(7))
        gap = self._px(4)
        h = self._px(21)
        widths = [max(self._px(24), fnt.measure(k) + 2 * pad) for k in keys]
        total = sum(widths) + gap * (len(widths) - 1)
        x = self.W - self._px(16) - total
        cy = self._px(35)
        for k, w in zip(keys, widths):
            img_id = self.canvas.create_image(x, cy - h // 2, anchor='nw', image=self._keycap_image(w, h), tags='dyn')
            self.canvas.create_text(x + w // 2, cy - self._px(1.0), text=k, font=self._f_kbd,
                                    fill=self.pal['kbd_text'], tags='dyn')
            x += w + gap

    def _hotkey_keys(self):
        name = self.app.cfg.hotkey_name or ''
        if '+' in name and not name.startswith('Custom'):
            return [k.strip() for k in name.split('+') if k.strip()]
        return [name.split(' ')[0]] if name else []

    def _clip(self, text, limit):
        return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'

    # ----- state API --------------------------------------------------------
    def _schedule_transient(self, ms, seq):
        def fire():
            if seq == self._transient_seq and self._kind in ('done', 'copied', 'empty', 'error'):
                self.set_status('Ready')
        try:
            self.window.after(ms, fire)
        except Exception:
            pass

    def show_result(self, text='', copied=False):
        self._transient_seq += 1
        self._kind = 'copied' if copied else 'done'
        self._dots_on = False
        self._title = 'Copied to clipboard' if copied else 'Pasted at your cursor'
        if copied:
            self._sub = 'Paste anywhere with Ctrl+V'
        else:
            words = len(text.split()) if text else 0
            elapsed = (time.monotonic() - self._process_t0) if self._process_t0 else 0.0
            self._sub = f'{words} words · {elapsed:.1f} s' if words else 'Text is at your cursor'
        self._schedule_transient(1700, self._transient_seq)
        self._render()

    def set_status(self, s):
        s = s or ''
        now = time.monotonic()
        self._transient_seq += 1
        seq = self._transient_seq
        self._status = s
        self._dots_on = False
        if s == 'recording':
            self._kind = 'recording'
            self._rec_started = now
            self._levels = None
            self._live_words = 0
            self._title = ''
            self._sub = ''
        elif s == 'transcribing':
            self._kind = 'busy'
            self._process_t0 = now
            cfg = self.app.cfg
            lang = LANG_LABELS.get(cfg['lang'], cfg['lang'])
            self._title = 'Transcribing'
            if _connector_active(cfg):
                self._sub = self._clip(f'{_connector_display(cfg)} · {lang}', 30)
            else:
                self._sub = f'{cfg["model"]} · {lang}'
            self._dots_on = True
        elif s == 'polishing':
            self._kind = 'busy'
            label = POLISH_MODEL_LABELS.get(self.app.cfg['polish_model'], self.app.cfg['polish_model'])
            self._title = 'Polishing your words'
            self._sub = f'{label} · running locally'
            self._dots_on = True
        elif s == 'cleaning':
            self._kind = 'busy'
            self._title = 'Cleaning up'
            self._sub = 'Rule-based tidy-up'
            self._dots_on = True
        elif s.startswith('Ready'):
            self._kind = 'idle'
            self._title = 'Ready when you are'
            self._sub = 'Hotkey or tap the mic'
        elif s == 'Done':
            self.show_result('', copied=not self.app.cfg['auto_paste'])
            return
        elif s in ('No speech detected', 'No audio'):
            self._kind = 'empty'
            self._title = 'No speech detected'
            self._sub = 'Try again a little closer to the mic'
            self._schedule_transient(3000, seq)
        elif s.startswith('Mic error'):
            self._kind = 'error'
            self._title = 'Microphone unavailable'
            self._sub = 'Check your input device in Settings'
            self._schedule_transient(3200, seq)
        elif s == 'Error':
            self._kind = 'error'
            self._title = 'Transcription failed'
            self._sub = 'Try again, or pick a smaller speech model'
            self._schedule_transient(3200, seq)
        elif s.startswith('Downloading') or s.startswith('Loading'):
            self._kind = 'busy'
            self._title = self._clip(s.rstrip('. '), 34)
            self._sub = 'One-time download · runs offline'
        elif 'failed' in s.lower() or 'error' in s.lower():
            self._kind = 'error'
            self._title = self._clip(s.rstrip('. '), 38)
            self._sub = 'Check your connection and try again'
            self._schedule_transient(3800, seq)
        else:
            self._kind = 'busy'
            self._title = self._clip(s, 36)
            self._sub = 'Working on it'
        self._render()

    def _rec_text(self):
        n = self._live_words
        if n <= 0:
            return 'RECORDING'
        return f'RECORDING · {n} WORD' + ('' if n == 1 else 'S')

    def set_live_words(self, n):
        """Show how many words are already transcribed while still recording."""
        try:
            n = max(0, int(n))
        except Exception:
            return
        if n == self._live_words:
            return
        self._live_words = n
        if self._kind == 'recording' and self._rec_label_id is not None:
            try:
                self.canvas.itemconfig(self._rec_label_id, text=self._rec_text())
            except Exception:
                pass

    # ----- rendering --------------------------------------------------------
    def _render(self):
        c = self.canvas
        pal = self.pal
        kind = self._kind
        cat = {'idle': 'idle', 'recording': 'rec', 'busy': 'proc', 'done': 'done',
               'copied': 'done', 'empty': 'warn', 'error': 'warn'}.get(kind, 'idle')
        if self._collapsed:
            c.configure(bg=pal['pill_bg_solid'])
            if kind == 'recording':
                # While recording the whole circle is the stop button — as in
                # the original compact design. No waveform, no pulse ring.
                c.itemconfig(self._bg_id, image=self._mic_image('rec', self._px(68)))
                c.itemconfig(self._mic_id, state='hidden')
            else:
                # Mic disc at its pill size + glass body ring around it
                # (click the ring to expand, the disc to dictate).
                c.itemconfig(self._bg_id, image=self._bubble_image(kind))
                c.itemconfig(self._mic_id, image=self._mic_image(cat))
                c.itemconfig(self._mic_id, state='normal')
            c.delete('dyn')
            c.delete('wave')
            self._dyn = {}
            c.itemconfig(self._pulse_id, state='hidden')
            c.itemconfig(self._spin_id, state='hidden')
            self._rec_label_id = None
            if kind == 'busy':
                self._draw_spinner()
            return
            c.delete('dyn')
            c.delete('wave')
            self._dyn = {}
            c.itemconfig(self._pulse_id, state='hidden')
            c.itemconfig(self._spin_id, state='hidden')
            self._rec_label_id = None
            if kind == 'busy':
                self._draw_spinner()
            elif kind == 'recording':
                self._draw_wave([0.0] * 24)
            return
        c.configure(bg=pal['pill_bg_solid'])
        c.itemconfig(self._bg_id, image=self._pill_image(kind))
        c.itemconfig(self._mic_id, image=self._mic_image(cat))
        c.itemconfig(self._mic_id, state='normal')
        c.delete('dyn')
        c.delete('wave')
        self._dyn = {}
        c.itemconfig(self._pulse_id, state='hidden')
        c.itemconfig(self._spin_id, state='hidden')

        if kind == 'idle':
            self._txt(69, 26.5, self._title or 'Ready when you are', self._f_title, pal['pill_title'])
            self._txt(69, 44.5, self._sub or 'Hotkey or tap the mic', self._f_sub, pal['pill_sub'])
            self._draw_keycaps()
        elif kind == 'recording':
            self._draw_wave([0.0] * 24)
            self._rec_label_id = self._txt(368, 25, self._rec_text(), self._f_rec, pal['rec_label'], anchor='e')
            self._dyn['timer'] = self._txt(368, 45, '00:00', self._f_timer, pal['timer_text'], anchor='e')
            self._draw_pulse(time.monotonic())
        elif kind == 'busy':
            title_fill = pal['spin'] if self._title == 'Polishing your words' else pal['pill_title']
            self._dyn['title'] = self._txt(69, 26.5, self._title, self._f_title, title_fill)
            if self._sub:
                self._txt(69, 44.5, self._sub, self._f_sub, pal['pill_sub'])
            self._draw_spinner()
        elif kind in ('done', 'copied'):
            self._txt(69, 26.5, self._title, self._f_title, pal['pill_title'])
            self._txt(69, 44.5, self._sub, self._f_sub, pal['pill_sub'])
        else:  # empty / error
            self._txt(69, 26.5, self._title, self._f_title, pal['pill_warn_title'])
            self._txt(69, 44.5, self._sub, self._f_sub, pal['pill_sub'])

    def _draw_spinner(self, angle=None):
        cx, cy = self._px(34), self._px(35)
        r = self._px(27.5)
        self.canvas.coords(self._spin_id, cx - r, cy - r, cx + r, cy + r)
        self.canvas.itemconfig(self._spin_id, outline=self.pal['spin'], state='normal',
                               start=angle if angle is not None else self._spin_angle)

    def _draw_pulse(self, now):
        if self._kind != 'recording' or self._rec_started is None or self._collapsed:
            self.canvas.itemconfig(self._pulse_id, state='hidden')
            return
        p = ((now - self._rec_started) % 1.7) / 1.7
        cx, cy = self._px(34), self._px(35)
        r = self._px(23 + 8.0 * p)
        col = _mix(self.pal['pulse_color'], self.pal['pill_bg_solid'], min(1.0, p * 1.05))
        self.canvas.coords(self._pulse_id, cx - r, cy - r, cx + r, cy + r)
        self.canvas.itemconfig(self._pulse_id, outline=col, state='normal')

    def _draw_wave(self, levels):
        c = self.canvas
        c.delete('wave')
        if self._kind != 'recording' or self._collapsed:
            return
        pal = self.pal
        n = 24
        bw = max(2, self._px(3))
        gap = self._px(2.5)
        if self._collapsed:
            # Compact mode: wrap the live waveform around the stop disc,
            # inside the body ring — mirrors the full pill's waveform.
            bw2 = max(2, self._px(2.2))
            cx = cy = self._px(34)
            r_mid = self._px(28)
            for i in range(n):
                lv = max(0.0, min(1.0, levels[i] if i < len(levels) else 0.0))
                half = max(self._px(1.2), self._px(3.5) * (0.3 + 0.7 * lv))
                ang = 2 * math.pi * i / n - math.pi / 2
                x1 = cx + (r_mid - half) * math.cos(ang)
                y1 = cy + (r_mid - half) * math.sin(ang)
                x2 = cx + (r_mid + half) * math.cos(ang)
                y2 = cy + (r_mid + half) * math.sin(ang)
                col = pal['wave_b'] if i % 2 == 0 else pal['wave_a']
                c.create_line(x1, y1, x2, y2, width=bw2, fill=col, capstyle='round', tags='wave')
            return
        x0 = self._px(69)
        cy = self._px(35)
        max_half = self._px(28) / 2.0
        for i in range(n):
            lv = levels[i] if i < len(levels) else 0.0
            lv = max(0.0, min(1.0, lv))
            half = max(self._px(2.0), max_half * (0.18 + 0.82 * lv))
            x = x0 + i * (bw + gap) + bw / 2.0
            col = pal['wave_b'] if i % 2 == 0 else pal['wave_a']
            c.create_line(x, cy - half, x, cy + half, width=bw, fill=col, capstyle='round', tags='wave')

    def _calc_levels(self):
        rec = self.app.rec
        try:
            with rec._wave_lock:
                chunks = list(rec.wave_audio)
            if not chunks:
                return [0.0] * 24
            audio = np.concatenate(chunks, axis=0).flatten()
        except Exception:
            return [0.0] * 24
        n, seg = 24, 400
        need = n * seg
        if audio.size < need:
            audio = np.concatenate([np.zeros(need - audio.size, dtype=audio.dtype), audio])
        else:
            audio = audio[-need:]
        rms = np.sqrt(np.mean(audio.reshape(n, seg) ** 2, axis=1))
        vals = np.clip((rms * 16.0) ** 0.6, 0.0, 1.0)
        return [float(v) for v in vals]

    def _refresh_timer(self, now):
        tid = self._dyn.get('timer')
        if tid is None or self._rec_started is None:
            return
        total = int(max(0.0, now - self._rec_started))
        self.canvas.itemconfig(tid, text=f'{total // 60:02d}:{total % 60:02d}')

    def update_waveform(self):
        _drain_deferred_tk()
        try:
            self._tick()
        except Exception:
            pass
        try:
            self.app.root.after(60, self.update_waveform)
        except Exception:
            pass

    def _tick(self):
        if not self.canvas.winfo_exists():
            return
        now = time.monotonic()
        if self._kind == 'recording':
            self._draw_pulse(now)
            self._refresh_timer(now)
            levels = self._calc_levels()
            if self._levels is None:
                self._levels = levels
            else:
                self._levels = [0.6 * n + 0.4 * p for n, p in zip(levels, self._levels)]
            self._draw_wave(self._levels)
        elif self._kind == 'busy':
            self._spin_angle = (self._spin_angle - 20) % 360
            self._draw_spinner()
            if self._dots_on and 'title' in self._dyn:
                n = int((now * 2.4) % 4)
                self.canvas.itemconfig(self._dyn['title'], text=self._title + '.' * n)

    # ----- theme ------------------------------------------------------------
    def set_theme(self, theme):
        if theme not in PALETTES:
            return
        self.theme = theme
        self.pal = PALETTES[theme]
        if self.visible:
            self._apply_effects()
        self._render()

    def refresh(self):
        """Re-read config-dependent bits (hotkey, model, language) and redraw."""
        self._render()


def _err_line(e):
    s = ' '.join(str(e).split())
    if not s:
        s = type(e).__name__
    if len(s) > 60:
        s = s[:57].rstrip() + '…'
    return s


class ModelLoader:
    """Topmost progress card for checking / downloading / loading a model.

    Used for both speech models (Transcription tab) and AI polish models
    (Polish tab).  Pass `kind='polish'` + a `load_fn` for polish downloads;
    otherwise it loads a speech model via `app.trans.load_model`.
    """
    W_LOGICAL, H_LOGICAL, RADIUS = 480, 228, 24

    def __init__(self, app, model, *, modal=False, context='startup', on_ready=None,
                 on_cancel=None, cancel_label='Cancel', kind='speech', load_fn=None,
                 label=None):
        self.app = app
        self.model = model
        self.label = label or model
        self.modal = modal
        self.context = context
        self.on_ready = on_ready
        self.on_cancel = on_cancel
        self.cancel_label = cancel_label
        self.kind = kind                       # 'speech' | 'polish'
        self.load_fn = load_fn                 # optional custom download fn(progress_cb) -> bool
        self.theme = app.theme if app.theme in PALETTES else 'light'
        self.pal = PALETTES[self.theme]
        self.S = _dpi_scale(app.root)
        self.W = self._px(self.W_LOGICAL)
        self.H = self._px(self.H_LOGICAL)
        self.R = self._px(self.RADIUS)
        self.info = MODEL_INFO.get(model, {'size': '—', 'speed': '—', 'lang': '—', 'multi': False})
        self.alive = False
        self._closed = False
        self._grab = False
        self._after_id = None
        self._ready_wm = None
        self._ready_at = None
        self._worker = None
        self._gen = 0
        self._lock = threading.Lock()
        self._state = {'phase': 'checking', 'done': 0, 'total': 0}
        self._job = None
        self._phase = ''
        self._last_phase = 'checking'
        self._indet_t0 = time.monotonic()
        self._indet = False
        self._samples = []
        self._speed = 0.0
        self._last_pct = None
        self._last_stats = None
        self._last_speed_txt = None
        self._fill_cache = {}
        self._badge_icons = {}
        self._buttons = {}
        self._show_buttons = False
        self._error_title = ''
        self._error_msg = ''
        self._last_settings_push = 0.0
        self._build()

    # ----- geometry helpers -------------------------------------------------
    def _px(self, v):
        return int(round(v * self.S))

    def _meta_line(self):
        if self.kind == 'polish':
            size = polish_size_hint(self.model)
            return f"{self.label} · {size} · runs offline" if size else f"{self.label} · runs offline"
        return f"{self.model} · {self.info.get('lang', '—')} · {self.info.get('size', '—')}"

    def _hwnd(self):
        try:
            return ctypes.windll.user32.GetParent(self.window.winfo_id()) or None
        except Exception:
            return None

    def _set_region(self):
        try:
            hwnd = self._hwnd()
            if not hwnd:
                return
            _make_hud_window(hwnd)
            rgn = ctypes.windll.gdi32.CreateRoundRectRgn(0, 0, self.W + 1, self.H + 1, 2 * self.R, 2 * self.R)
            if rgn:
                ctypes.windll.user32.SetWindowRgn(hwnd, rgn, True)
        except Exception:
            pass

    # ----- construction -----------------------------------------------------
    def _build(self):
        pal, S, px = self.pal, self.S, self._px
        self.window = tk.Toplevel(self.app.root)
        self.window.withdraw()
        self.window.overrideredirect(True)
        self.window.configure(bg=pal['pill_bg_solid'])
        wa = _work_area()
        if wa:
            l, t, r, b = wa
        else:
            l, t, r, b = 0, 0, self.window.winfo_screenwidth(), self.window.winfo_screenheight()
        x = y = None
        if self.modal:
            sw = getattr(self.app, 'settings_win', None)
            try:
                if sw is not None and sw.win.winfo_exists() and sw.win.winfo_viewable():
                    sww, swh = sw.win.winfo_width(), sw.win.winfo_height()
                    if sww > 1 and swh > 1:
                        x = sw.win.winfo_rootx() + (sww - self.W) // 2
                        y = sw.win.winfo_rooty() + (swh - self.H) // 2
            except Exception:
                x = y = None
        if x is None or y is None:
            x = l + (r - l - self.W) // 2
            y = t + int((b - t - self.H) * 0.40)
        x = max(l, min(int(x), max(l, r - self.W)))
        y = max(t, min(int(y), max(t, b - self.H)))
        self.window.geometry(f'{self.W}x{self.H}+{x}+{y}')
        self.canvas = tk.Canvas(self.window, width=self.W, height=self.H, bg=pal['pill_bg_solid'],
                                highlightthickness=0, bd=0)
        self.canvas.pack(fill='both', expand=True)
        self._draw_static()
        self._apply_phase('checking')

    def _draw_static(self):
        c, pal, S, px = self.canvas, self.pal, self.S, self._px
        grad = _gradient(self.W, self.H, pal['pill_top'], pal['pill_bot'])
        bg = _composite_rounded(self.W, self.H, self.R, grad, border=pal['pill_border'],
                                border_w=max(1.0, 1.2 * S))
        self._bg_photo = ImageTk.PhotoImage(bg)
        c.create_image(0, 0, anchor='nw', image=self._bg_photo)
        # brand strip
        self._mark_photo = ImageTk.PhotoImage(_brand_mark(self.theme, px(22)))
        c.create_image(px(28), px(20), anchor='nw', image=self._mark_photo)
        c.create_text(px(57), px(31), text='ZeroKeys', anchor='w', font=_ui_font(12.5 * S, bold=True),
                      fill=pal['pill_title'])
        c.create_text(px(452), px(31), text=('AI POLISH' if self.kind == 'polish' else 'SPEECH MODEL'),
                      anchor='e', font=_ui_font(9.5 * S, bold=True),
                      fill=pal['accent_deep'] if self.theme == 'light' else pal['accent'])
        # icon badge
        self._badge_bg = c.create_oval(px(28), px(62), px(80), px(114), outline='', fill=pal['accent_tint'])
        self._badge_icon_id = c.create_image(px(54), px(88), anchor='center')
        # headline block
        self._title_id = c.create_text(px(96), px(78), text='', anchor='w',
                                       font=_ui_font(17.5 * S, bold=True), fill=pal['pill_title'])
        self._sub_id = c.create_text(px(96), px(101), text='', anchor='w',
                                     font=_ui_font(12 * S), fill=pal['pill_sub'])
        self._pct_id = c.create_text(px(452), px(88), text='', anchor='e',
                                     font=_ui_font(19 * S, bold=True), fill=pal['accent_deep'])
        # progress bar
        bx0, bx1, by, bh = px(28), px(452), px(126), max(6, px(8))
        self._bar_x, self._bar_y, self._bar_w, self._bar_h = bx0, by, bx1 - bx0, bh
        self._bar_grad = _gradient(self._bar_w, bh, pal['meter_a'], pal['meter_b'], 'horizontal')
        track_fill = Image.new('RGBA', (self._bar_w, bh), pal['meter_dim'])
        self._track_photo = ImageTk.PhotoImage(_composite_rounded(self._bar_w, bh, bh / 2.0, track_fill))
        c.create_image(bx0, by, anchor='nw', image=self._track_photo)
        self._bar_fill_id = c.create_image(bx0, by, anchor='nw', state='hidden')
        # stats, speed and footnote
        self._stats_id = c.create_text(px(28), px(150), text='', anchor='w',
                                       font=_ui_font(11.5 * S), fill=pal['pill_sub'])
        self._speed_id = c.create_text(px(452), px(150), text='', anchor='e',
                                       font=_ui_font(11.5 * S), fill=pal['pill_sub'])
        self._note_id = c.create_text(px(28), px(202), text='', anchor='w',
                                      font=_ui_font(10.5 * S), fill=pal['text_faint'])
        # error buttons (hidden until a failure)
        cancel_x = self._make_button('cancel', self.cancel_label, False, px(452))
        self._make_button('retry', 'Retry', True, cancel_x - px(8))

    def _make_button(self, key, label, primary, right_x):
        c, pal, S, px = self.canvas, self.pal, self.S, self._px
        fnt = _ui_font(12.5 * S, bold=True)
        tw = tkfont.Font(font=fnt).measure(label)
        w = max(px(84), int(round(tw + px(34))))
        h = px(34)
        r = px(10)
        bw = max(1, int(round(1.0 * S)))
        if primary:
            bg, hover = pal['btn_primary_bg'], pal['btn_primary_hover']
            bd, fg = bg, pal['btn_primary_text']
        else:
            bg, hover = pal['btn_ghost_bg'], pal['btn_ghost_hover']
            bd, fg = pal['btn_ghost_border'], pal['btn_ghost_text']
        imgs = {}
        for state, col in (('normal', bg), ('hover', hover)):
            border = bd if (primary or state == 'normal') else pal['input_hover']
            fill = Image.new('RGBA', (w, h), col)
            imgs[state] = ImageTk.PhotoImage(_composite_rounded(w, h, r, fill, border=border, border_w=bw))
        x = right_x - w
        y = px(184)
        img_id = c.create_image(x, y, anchor='nw', image=imgs['normal'], state='hidden', tags=('errbtn', key))
        txt_id = c.create_text(x + w // 2, y + h // 2, text=label, font=fnt, fill=fg, state='hidden',
                               tags=('errbtn', key))
        for item in (img_id, txt_id):
            c.tag_bind(item, '<Button-1>', lambda e, k=key: self._click_button(k))
            c.tag_bind(item, '<Enter>', lambda e, k=key: self._hover_button(k, True))
            c.tag_bind(item, '<Leave>', lambda e, k=key: self._hover_button(k, False))
        self._buttons[key] = {'img': img_id, 'txt': txt_id, 'imgs': imgs,
                              'label': label, 'visible': False}
        return x

    # ----- lifecycle --------------------------------------------------------
    def start(self):
        if self.alive or self._closed:
            return
        self.alive = True
        try:
            self.window.deiconify()
            self.window.update_idletasks()
            self.window.attributes('-topmost', True)
            self.window.lift()
            self.window.update_idletasks()
        except Exception:
            pass
        self._set_region()
        if self.modal:
            try:
                self.window.grab_set()
                self._grab = True
            except Exception:
                self._grab = False
        self._indet_t0 = time.monotonic()
        self._start_worker()
        self._tick()

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.alive = False
        job = self._after_id
        self._after_id = None
        if job is not None:
            try:
                self.window.after_cancel(job)
            except Exception:
                pass
        if self._grab:
            try:
                self.window.grab_release()
            except Exception:
                pass
            self._grab = False
        try:
            self.window.destroy()
        except Exception:
            pass
        if getattr(self.app, 'model_loader', None) is self:
            self.app.model_loader = None
        sw = getattr(self.app, 'settings_win', None)
        if sw is not None:
            try:
                if sw.win.winfo_exists():
                    if self.kind == 'polish':
                        if sw.active_tab == 'polish':
                            sw._refresh_polish_model_status(force=True)
                    elif sw.active_tab == 'transcription':
                        sw._refresh_transcription_dyn()
            except Exception:
                pass

    # ----- worker -----------------------------------------------------------
    def _set_state(self, phase, done=0, total=0):
        with self._lock:
            self._state = {'phase': phase, 'done': int(done or 0), 'total': int(total or 0)}

    def _start_worker(self):
        self._gen += 1
        gen = self._gen
        self._ready_at = None
        self._ready_wm = None
        self._samples = []
        self._speed = 0.0
        self._last_phase = 'checking'
        self._set_state('checking')
        with self._lock:
            self._job = None

        def progress(phase, done=0, total=0):
            with self._lock:
                if self._closed or self._gen != gen:
                    return
                self._state = {'phase': phase, 'done': int(done or 0), 'total': int(total or 0)}

        def run():
            last = {'phase': 'checking'}

            def wprog(phase, done=0, total=0):
                last['phase'] = phase
                progress(phase, done, total)

            try:
                if self.load_fn is not None:
                    ok = bool(self.load_fn(wprog))
                    res = {'ok': ok, 'wm': None, 'error': None, 'phase': last['phase']}
                    if not ok:
                        res = {'ok': False, 'wm': None,
                               'error': RuntimeError('Download failed'), 'phase': last['phase']}
                else:
                    wm = self.app.trans.load_model(self.model, wprog)
                    res = {'ok': True, 'wm': wm, 'error': None, 'phase': last['phase']}
            except Exception as e:
                res = {'ok': False, 'wm': None, 'error': e, 'phase': last['phase']}
            with self._lock:
                if self._closed or self._gen != gen:
                    return
                self._job = {'gen': gen, 'handled': False, **res}

        self._worker = threading.Thread(target=run, daemon=True)
        self._worker.start()

    def progress_snapshot(self):
        with self._lock:
            st = dict(self._state)
        return {'model': self.model, 'phase': self._phase or st.get('phase', 'checking'),
                'done': st.get('done', 0), 'total': st.get('total', 0)}

    def _push_settings(self):
        sw = getattr(self.app, 'settings_win', None)
        if sw is None:
            return
        try:
            if not (sw.win.winfo_exists() and sw.win.winfo_viewable()):
                return
            if self.kind == 'polish':
                if sw.active_tab == 'polish':
                    sw._refresh_polish_model_status(force=True)
            elif sw.active_tab == 'transcription' and sw.model_var.get() == self.model:
                sw._refresh_transcription_dyn()
        except Exception:
            pass

    # ----- button handlers --------------------------------------------------
    def _hover_button(self, key, on):
        b = self._buttons.get(key)
        if not b or not b.get('visible'):
            return
        try:
            self.canvas.itemconfig(b['img'], image=b['imgs']['hover' if on else 'normal'])
            self.canvas.configure(cursor='hand2' if on else '')
        except Exception:
            pass

    def _click_button(self, key):
        b = self._buttons.get(key)
        if self._closed or not b or not b.get('visible'):
            return
        if key == 'retry':
            self._on_retry()
        elif key == 'cancel':
            self._on_cancel()

    def _set_buttons_visible(self, keys):
        c = self.canvas
        for key, b in self._buttons.items():
            vis = key in keys
            b['visible'] = vis
            c.itemconfig(b['img'], state='normal' if vis else 'hidden', image=b['imgs']['normal'])
            c.itemconfig(b['txt'], state='normal' if vis else 'hidden')
            if vis:
                c.tag_raise(b['img'])
                c.tag_raise(b['txt'])
        if not keys:
            try:
                c.configure(cursor='')
            except Exception:
                pass

    def _show_phase_buttons(self, phase):
        if phase == 'error':
            self._set_buttons_visible(set(self._buttons.keys()))
        elif phase in ('checking', 'downloading', 'loading') and self.on_cancel is not None:
            self._set_buttons_visible({'cancel'})
        else:
            self._set_buttons_visible(set())

    def _reveal_buttons(self):
        self._set_buttons_visible(set(self._buttons.keys()))

    def _hide_buttons(self):
        self._set_buttons_visible(set())

    def _on_retry(self):
        if self._phase != 'error' or self._closed:
            return
        self._hide_buttons()
        self._error_title = ''
        self._error_msg = ''
        self._last_pct = self._last_stats = self._last_speed_txt = None
        self._phase = ''
        self._indet_t0 = time.monotonic()
        self._start_worker()

    def _on_cancel(self):
        if self._closed:
            return
        cb = self.on_cancel
        self.close()
        if cb is not None:
            try:
                cb()
            except Exception:
                pass

    # ----- state transitions ------------------------------------------------
    def _begin_ready(self, wm, now):
        self._ready_wm = wm
        self._ready_at = now + 0.6
        self._set_state('ready')
        self._phase = ''

    def _finish_ready(self):
        wm = self._ready_wm
        cb = self.on_ready
        self.close()
        if cb is not None:
            try:
                cb(wm if self.kind == 'speech' else True)
            except Exception:
                pass

    def _show_error(self, err, last_phase, now):
        lp = last_phase or self._last_phase
        self._last_phase = lp
        detail = _err_line(err)
        if lp == 'downloading':
            self._error_title = 'Download failed'
            self._error_msg = (f'Could not download {self.model}. Check your connection and try again.'
                               f'\n{detail}')
        elif lp == 'loading':
            self._error_title = "Couldn't load the model"
            self._error_msg = (f'Could not load {self.model}. Try again, or pick a smaller model.'
                               f'\n{detail}')
        else:
            self._error_title = "Couldn't prepare the model"
            self._error_msg = f'Could not prepare {self.model}. Try again.\n{detail}'
        self._set_state('error')
        self._phase = ''

    # ----- rendering --------------------------------------------------------
    def _set_badge(self, name, tone='accent'):
        pal = self.pal
        if tone == 'error':
            bg, bd, ic = pal['amber_bg'], pal['amber_border'], pal['amber_icon']
        else:
            bg, bd = pal['accent_tint'], pal['accent_tint_border']
            ic = pal['accent_deep'] if self.theme == 'light' else pal['accent']
        self.canvas.itemconfig(self._badge_bg, fill=bg, outline=bd)
        key = (name, ic)
        photo = self._badge_icons.get(key)
        if photo is None:
            photo = ImageTk.PhotoImage(_pil_icon(name, ic, self._px(24), stroke=2.1))
            self._badge_icons[key] = photo
        self.canvas.itemconfig(self._badge_icon_id, image=photo)

    def _apply_phase(self, phase):
        c, pal, px = self.canvas, self.pal, self._px
        self._phase = phase
        self._last_pct = self._last_stats = self._last_speed_txt = None
        self._indet_t0 = time.monotonic()
        self._show_phase_buttons(phase)
        c.itemconfig(self._title_id, fill=pal['pill_title'])
        c.itemconfig(self._stats_id, fill=pal['pill_sub'], width=0, anchor='w')
        c.coords(self._stats_id, px(28), px(150))
        c.itemconfig(self._note_id, state='normal')
        c.itemconfig(self._pct_id, state='normal')
        c.itemconfig(self._speed_id, text='')
        polish = self.kind == 'polish'
        verb = 'AI polish model' if polish else 'speech model'
        if phase == 'checking':
            self._set_badge('mic')
            c.itemconfig(self._title_id, text=f'Preparing {verb}')
            c.itemconfig(self._sub_id, text=self._meta_line())
            c.itemconfig(self._pct_id, state='hidden')
            c.itemconfig(self._stats_id, text='Checking downloaded files…')
            c.itemconfig(self._note_id, text='One-time setup · stored on this PC')
            self._indet = True
        elif phase == 'downloading':
            self._set_badge('download')
            c.itemconfig(self._title_id, text=f'Downloading {verb}')
            c.itemconfig(self._sub_id, text=self._meta_line())
            c.itemconfig(self._pct_id, state='hidden')
            c.itemconfig(self._stats_id, text='Starting download…')
            c.itemconfig(self._note_id, text='One-time download · stored on this PC')
            self._indet = True
        elif phase == 'loading':
            self._set_badge('mic')
            c.itemconfig(self._title_id, text=f'Loading {verb}')
            c.itemconfig(self._sub_id, text=self._meta_line())
            c.itemconfig(self._pct_id, state='hidden')
            c.itemconfig(self._stats_id, text='Reading model into memory — this can take a few seconds')
            c.itemconfig(self._note_id, text='Runs on your CPU · nothing is uploaded')
            self._indet = True
        elif phase == 'ready':
            self._set_badge('check')
            c.itemconfig(self._title_id, text=f'{verb.title()} ready')
            c.itemconfig(self._sub_id, text=self._meta_line())
            c.itemconfig(self._pct_id, text='100%', state='normal')
            c.itemconfig(self._stats_id, text=f'{self.label} is ready — you can use it now')
            c.itemconfig(self._note_id, text='Stored on this PC · runs fully offline')
            self._indet = False
            self._show_fill(1.0)
        elif phase == 'error':
            self._set_badge('alert', 'error')
            c.itemconfig(self._title_id, text=self._error_title or 'Something went wrong',
                         fill=pal['pill_warn_title'])
            c.itemconfig(self._sub_id, text=self._meta_line())
            c.itemconfig(self._pct_id, state='hidden')
            c.itemconfig(self._stats_id, text=self._error_msg, fill=pal['warn_text'],
                         anchor='nw', width=px(424))
            c.coords(self._stats_id, px(28), px(143))
            c.itemconfig(self._note_id, state='hidden')
            self._indet = False
            self._hide_fill()
            self._reveal_buttons()

    def _bar_fill_image(self, wpx):
        wpx = int(max(self._bar_h, min(self._bar_w, wpx)))
        wpx = max(self._bar_h, (wpx // 2) * 2)
        cached = self._fill_cache.get(wpx)
        if cached is not None:
            return cached
        cropped = self._bar_grad.crop((0, 0, min(wpx, self._bar_w), self._bar_h))
        if cropped.size[0] < wpx:
            cropped = cropped.resize((wpx, self._bar_h))
        img = _composite_rounded(wpx, self._bar_h, self._bar_h / 2.0, cropped)
        photo = ImageTk.PhotoImage(img)
        self._fill_cache[wpx] = photo
        return photo

    def _show_fill(self, frac):
        c = self.canvas
        frac = max(0.0, min(1.0, float(frac)))
        if frac <= 0.0:
            self._hide_fill()
            return
        wpx = int(round(frac * self._bar_w))
        if frac >= 1.0:
            wpx = self._bar_w
        wpx = max(self._bar_h, wpx)
        c.itemconfig(self._bar_fill_id, image=self._bar_fill_image(wpx), state='normal')
        c.coords(self._bar_fill_id, self._bar_x, self._bar_y)

    def _hide_fill(self):
        self.canvas.itemconfig(self._bar_fill_id, state='hidden')

    def _render_download(self, done, total):
        c = self.canvas
        if total <= 0:
            if self._indet is not True:
                self._indet_t0 = time.monotonic()
            self._indet = True
            if self._last_pct is not None:
                self._last_pct = None
                c.itemconfig(self._pct_id, state='hidden')
            stats = 'Starting download…' if done <= 0 else f'{_fmt_bytes(done)} downloaded'
            if stats != self._last_stats:
                self._last_stats = stats
                c.itemconfig(self._stats_id, text=stats)
            self._set_speed_text('')
            return
        frac = max(0.0, min(1.0, done / float(total)))
        # 100% is reserved for the ready state; while still downloading cap at 99%.
        pct = min(99, int(frac * 100))
        txt = f'{pct}%'
        if txt != self._last_pct:
            self._last_pct = txt
            c.itemconfig(self._pct_id, text=txt, state='normal')
        stats = f'{_fmt_bytes(done)} of {_fmt_bytes(total)}'
        if stats != self._last_stats:
            self._last_stats = stats
            c.itemconfig(self._stats_id, text=stats)
        self._indet = False
        self._show_fill(min(frac, 0.995))
        self._set_speed_text(f'{_fmt_bytes(self._speed)}/s' if self._speed > 1024 else '')

    def _set_speed_text(self, txt):
        if txt != self._last_speed_txt:
            self._last_speed_txt = txt
            self.canvas.itemconfig(self._speed_id, text=txt)

    def _render_state(self, st, phase, now):
        done = int(st.get('done') or 0)
        total = int(st.get('total') or 0)
        if phase != self._phase:
            self._apply_phase(phase)
        if phase == 'downloading':
            self._render_download(done, total)
        self._animate_bar(phase, now)

    def _animate_bar(self, phase, now):
        c = self.canvas
        if phase == 'ready':
            self._show_fill(1.0)
            return
        if phase == 'error':
            self._hide_fill()
            return
        if phase == 'downloading' and not self._indet:
            return
        if phase in ('checking', 'downloading', 'loading'):
            seg_w = min(self._bar_w, max(self._bar_h * 3, int(self._bar_w * 0.30)))
            photo = self._bar_fill_image(seg_w)
            t = now - self._indet_t0
            p = 0.5 - 0.5 * math.cos(2.0 * math.pi * t / 1.7)
            x = self._bar_x + int(round(p * (self._bar_w - seg_w)))
            c.itemconfig(self._bar_fill_id, image=photo, state='normal')
            c.coords(self._bar_fill_id, x, self._bar_y)

    def _tick(self):
        self._after_id = None
        if self._closed:
            return
        _drain_deferred_tk()
        finished = None
        try:
            now = time.monotonic()
            with self._lock:
                job = self._job
                if job is not None and not job.get('handled'):
                    job['handled'] = True
                    finished = dict(job)
                st = dict(self._state)
            phase = st.get('phase', 'checking')
            if phase == 'downloading':
                done_i = int(st.get('done') or 0)
                if not self._samples or self._samples[-1][1] != done_i:
                    self._samples.append((now, done_i))
                while len(self._samples) > 2 and now - self._samples[0][0] > 1.8:
                    self._samples.pop(0)
                if len(self._samples) >= 2:
                    t0, d0 = self._samples[0]
                    t1, d1 = self._samples[-1]
                    if t1 - t0 >= 0.35 and d1 >= d0:
                        inst = (d1 - d0) / float(t1 - t0)
                        self._speed = inst if self._speed <= 0 else 0.65 * self._speed + 0.35 * inst
                    elif d1 == d0 and now - t1 > 1.2:
                        self._speed *= 0.6
            else:
                self._samples = []
                self._speed = 0.0
            if finished is not None:
                if finished.get('ok'):
                    self._begin_ready(finished.get('wm'), now)
                else:
                    self._show_error(finished.get('error'),
                                     finished.get('phase') or self._last_phase, now)
                with self._lock:
                    st = dict(self._state)
                phase = st.get('phase', 'checking')
            if phase not in ('checking', 'downloading', 'loading', 'ready', 'error'):
                phase = 'checking'
            self._render_state(st, phase, now)
            if phase in ('checking', 'downloading', 'loading'):
                self._last_phase = phase
            if phase == 'ready' and self._ready_at is not None and now >= self._ready_at:
                self._finish_ready()
                return
            if now - self._last_settings_push > 0.3:
                self._last_settings_push = now
                self._push_settings()
        except Exception:
            pass
        if not self._closed:
            try:
                self._after_id = self.window.after(33, self._tick)
            except Exception:
                self._after_id = None


class SettingsWindow:
    """980x700 sidebar settings window, light/dark aware."""
    TABS = [('general', 'General', 'sliders', None),
            ('transcription', 'Transcription', 'wave', None),
            ('input', 'Input', 'keyboard', None),
            ('polish', 'AI Polish', 'sparkle', 'local'),
            ('about', 'About', 'info', None)]
    NOTES = {'auto': 'Tries Ollama first, then falls back to the built-in engine.',
             'ollama': 'Requires a local Ollama install; missing models are pulled automatically on first use.',
             'bundled': 'Uses the built-in llama.cpp engine — no extra software needed.',
             'off': 'No LLM is used — only fast rule-based cleanup runs.'}

    def __init__(self, app):
        self.app = app
        self.theme = app.theme if app.theme in PALETTES else 'light'
        self.pal = PALETTES[self.theme]
        self.S = _dpi_scale(app.root)
        self.win = ctk.CTkToplevel(app.root)
        self.win.title('ZeroKeys — Settings')
        self.win.resizable(True, True)
        self.win.configure(fg_color=self.pal['win_bg'])
        # ---- size + centre within the monitor work area (logical px) --------
        try:
            ws = float(ctk.ScalingTracker.get_window_scaling(app.root)) or self.S
        except Exception:
            ws = self.S
        wa = _work_area()
        if wa:
            wl, wt, wr, wb = wa
            avail_w, avail_h = (wr - wl) / ws, (wb - wt) / ws
        else:
            wl = wt = 0.0
            avail_w, avail_h = self.win.winfo_screenwidth() / ws, self.win.winfo_screenheight() / ws
        w = int(max(820, min(980, avail_w - 36)))
        h = int(max(520, min(700, avail_h - 60)))
        x = int(wl + (avail_w - w) / 2.0)
        y = int(wt + (avail_h - h) / 2.0 - 6)
        self.win.geometry(f'{w}x{h}+{x}+{y}')
        self.win.minsize(840, 520)
        # ---- state ------------------------------------------------------------
        self.active_tab = 'general'
        self._loading = True
        self._dirty = False
        self._saved_flash = False
        self._imgs_keep = []
        self._nav_items = {}
        self._toggles = []
        self._meta_lang = self._meta_size = self._meta_speed = self._meta_status = None
        self._meta_note = None
        self._lang_btns = {}
        self._lang_seg = None
        self._lang_single = None
        self._lang_single_note = None
        self._lang_box = None
        self._lang_holder = None
        self._warn_box = None
        self._multi_lang = 'en'
        self._lang_prev_model = None
        self._lang_prev_ctx = None
        # custom connector widgets / state
        self._builtin_field = None
        self._conn_field = None
        self._lang_field = None
        self._src_btns = {}
        self._conn_kind_btns = {}
        self._conn_status = None
        self._conn_note = None
        self._conn_url_entry = None
        self._conn_url_hint = None
        self._conn_model_entry = None
        self._conn_key_entry = None
        self._conn_test_btn = None
        self._conn_test_lbl = None
        self._conn_live_btn = None
        self._conn_live_lbl = None
        self._conn_test_running = False
        self._conn_test_token = 0
        self._conn_test_sig = None
        self._privacy_box = None
        self._privacy_title_lbl = None
        self._privacy_body_lbl = None
        self._icon_cache = {}
        self._ring_cache = {}
        self._imgs_keep = []
        self._polish_body = None
        self._keycap_canvas = None
        self._meter_canvas = None
        self._note_lbl = None
        self._save_btn = None
        self._cancel_btn = None
        self._theme_toggle = None
        self._toast_win = None
        self._toast_job = None
        self._saved_job = None
        self._polish_job = None
        self._pl_check_token = 0
        self._pl_check_sig = None
        self._pl_check_state = None
        self._conn_live_token = 0
        self._conn_live_running = False
        self._conn_live_sig = None
        self._conn_live_res = None
        self._conn_probe_job = None
        self._pl_check_job = None
        self._meter_stream = None
        self._meter_after = None
        self._meter_amp = 0.0
        self._meter_level = 0.0
        self._meter_retry_at = 0.0
        self._meter_resume = False
        self._devices = ['System default']
        self._make_vars()
        self._reset_lang_memory()
        self._baseline = self._snapshot()
        self._loading = False
        self._bind_traces()
        self._build()
        self.win.bind('<Control-s>', lambda e: (self.save(), 'break')[1])
        self.win.bind('<Control-S>', lambda e: (self.save(), 'break')[1])
        self.win.bind('<Escape>', lambda e: (self.cancel(), 'break')[1])
        self.win.protocol('WM_DELETE_WINDOW', self.cancel)
        self.app._settings_active = True

    # ------------------------------------------------------------------ vars
    def _make_vars(self):
        cfg = self.app.cfg
        m = self.win
        self.model_var = tk.StringVar(master=m, value=cfg['model'])
        self.lang_var = tk.StringVar(master=m, value=cfg['lang'])
        self.hotkey_var = tk.StringVar(master=m, value=cfg.hotkey_name)
        self.mic_var = tk.StringVar(master=m, value='System default')
        self.polish_var = tk.BooleanVar(master=m, value=bool(cfg['polish_enabled']))
        self.pmode_var = tk.StringVar(master=m, value=cfg['polish_mode'])
        self.pmodel_var = tk.StringVar(master=m, value=cfg['polish_model'])
        self.autopaste_var = tk.BooleanVar(master=m, value=bool(cfg['auto_paste']))
        self.ontop_var = tk.BooleanVar(master=m, value=bool(cfg['ontop']))
        self.agg_var = tk.BooleanVar(master=m, value=bool(cfg['aggressive_clean']))
        self.auto_var = tk.BooleanVar(master=m, value=bool(autostart_get()))
        mode = _cfg_get(cfg, 'connector_mode', 'builtin')
        self.connector_mode_var = tk.StringVar(master=m, value=mode if mode in CONNECTOR_MODES else 'builtin')
        kind = _cfg_get(cfg, 'connector_kind', 'local')
        self.connector_kind_var = tk.StringVar(master=m, value=kind if kind in CONNECTOR_KINDS else 'local')
        provider = _cfg_get(cfg, 'connector_provider', 'custom')
        self.connector_provider_var = tk.StringVar(
            master=m, value=provider if provider in CONNECTOR_PROVIDER_KEYS else 'custom')
        self.connector_url_var = tk.StringVar(master=m, value=str(_cfg_get(cfg, 'connector_url', '') or ''))
        self.connector_model_var = tk.StringVar(master=m, value=str(_cfg_get(cfg, 'connector_model', '') or ''))
        self.connector_api_key_var = tk.StringVar(master=m, value=str(_cfg_get(cfg, 'connector_api_key', '') or ''))
        self.connector_live_var = tk.BooleanVar(master=m, value=bool(_cfg_get(cfg, 'connector_live', True)))
        self._load_devices()

    def _load_devices(self):
        devices = ['System default']
        sel = 'System default'
        want = self.app.cfg['device']
        try:
            raw = list(sd.query_devices())
        except Exception:
            raw = []
        kept = _list_input_devices()
        by_index = {}
        for idx, name in kept:
            s = f'{idx}: {name}'
            devices.append(s)
            by_index[idx] = s
        if want is not None:
            try:
                wi = int(want)
            except Exception:
                wi = None
            if wi in by_index:
                sel = by_index[wi]
            elif wi is not None:
                # Old configs may point at a duplicate host-API entry or at a
                # pseudo/output device: migrate by name when the same mic is
                # still listed, otherwise fall back to the system default.
                try:
                    wd = raw[wi]
                    if int(wd.get('max_input_channels') or 0) > 0:
                        wn = _clean_device_name(wd.get('name')).casefold()
                        for idx, name in kept:
                            if name.casefold() == wn:
                                sel = by_index[idx]
                                break
                except Exception:
                    pass
        self._devices = devices
        self.mic_var.set(sel)

    def _lang_context(self):
        """What determines the language choices: built-in model + source mode."""
        return (self.model_var.get(), self.connector_mode_var.get() == 'custom')

    def _effective_multi(self):
        """Custom connectors handle any language, like multilingual models."""
        if self.connector_mode_var.get() == 'custom':
            return True
        return _model_is_multilingual(self.model_var.get())

    def _reset_lang_memory(self):
        """Sync the language var and the remembered multilingual choice with the model/source."""
        model = self.model_var.get()
        lang = self.lang_var.get()
        was_loading = self._loading
        if self._effective_multi():
            if lang not in ('en', 'hi', 'auto'):
                lang = 'en'
                self._loading = True
                try:
                    self.lang_var.set(lang)
                finally:
                    self._loading = was_loading
            self._multi_lang = lang
        else:
            if lang != 'en':
                self._loading = True
                try:
                    self.lang_var.set('en')
                finally:
                    self._loading = was_loading
            self._multi_lang = 'en'
        self._lang_prev_model = model
        self._lang_prev_ctx = self._lang_context()

    def _sync_lang_for_model(self):
        """English-only models speak English only: lock the language to English.

        Multilingual models and custom connectors keep all three choices;
        switching to an English-only model remembers the multilingual choice so
        switching back restores it.
        """
        ctx = self._lang_context()
        prev_ctx = getattr(self, '_lang_prev_ctx', None)
        multi = self._effective_multi()
        prev_multi = None
        if prev_ctx is not None:
            prev_model, prev_custom = prev_ctx
            prev_multi = True if prev_custom else _model_is_multilingual(prev_model)
        lang = self.lang_var.get()
        new_lang = lang
        if multi:
            if lang not in ('en', 'hi', 'auto'):
                new_lang = getattr(self, '_multi_lang', 'en')
            elif prev_ctx is not None and not prev_multi and lang == 'en':
                saved = getattr(self, '_multi_lang', 'en')
                new_lang = saved if saved in ('en', 'hi', 'auto') else 'en'
            if new_lang not in ('en', 'hi', 'auto'):
                new_lang = 'en'
            self._multi_lang = new_lang
        else:
            if prev_ctx is not None and prev_multi and lang in ('en', 'hi', 'auto'):
                self._multi_lang = lang
            new_lang = 'en'
        if new_lang != lang:
            self._loading = True
            try:
                self.lang_var.set(new_lang)
            finally:
                self._loading = False
        self._lang_prev_model = ctx[0]
        self._lang_prev_ctx = ctx

    def _toggle_packed(self, widget, show, **pack_kw):
        if widget is None:
            return
        try:
            if not widget.winfo_exists():
                return
            packed = bool(widget.winfo_manager())
            if show and not packed:
                widget.pack(**pack_kw)
            elif not show and packed:
                widget.pack_forget()
        except Exception:
            pass

    def _bind_traces(self):
        for name in ('model', 'lang', 'hotkey', 'mic', 'polish', 'pmode', 'pmodel',
                     'autopaste', 'ontop', 'agg', 'auto',
                     'connector_mode', 'connector_kind', 'connector_provider', 'connector_url',
                     'connector_model', 'connector_api_key', 'connector_live'):
            getattr(self, name + '_var').trace_add('write', self._on_var_change)

    def _snapshot(self):
        keys = ('model', 'lang', 'hotkey', 'mic', 'polish', 'pmode', 'pmodel',
                'autopaste', 'ontop', 'agg', 'auto',
                'connector_mode', 'connector_kind', 'connector_provider', 'connector_url',
                'connector_model', 'connector_api_key', 'connector_live')
        d = {k: getattr(self, k + '_var').get() for k in keys}
        for k in ('polish', 'autopaste', 'ontop', 'agg', 'auto', 'connector_live'):
            d[k] = bool(d[k])
        return d

    def _on_var_change(self, *_):
        if self._loading:
            return
        if self._saved_flash:
            self._reset_saved_btn()
        self._sync_lang_for_model()
        for tg in list(getattr(self, '_toggles', [])):
            try:
                if tg.winfo_exists():
                    tg._render()
            except Exception:
                pass
        snap = self._snapshot()
        self._dirty = (snap != self._baseline)
        self._update_note()
        try:
            if self.active_tab == 'transcription':
                self._refresh_transcription_dyn()
            elif self.active_tab == 'input':
                self._refresh_keycaps()
            elif self.active_tab == 'polish':
                if self._polish_job is None:
                    self._polish_job = self.win.after_idle(self._run_polish_job)
        except Exception:
            pass

    def _run_polish_job(self):
        self._polish_job = None
        try:
            self._render_polish_body()
        except Exception:
            pass

    # ------------------------------------------------------- lifecycle hooks
    def reopen(self):
        """Reload vars from the saved config, discard edits and rebuild."""
        self._cancel_jobs()
        self._hide_toast()
        cfg = self.app.cfg
        self._loading = True
        try:
            self.model_var.set(cfg['model'])
            self.lang_var.set(cfg['lang'])
            self.hotkey_var.set(cfg.hotkey_name)
            self.polish_var.set(bool(cfg['polish_enabled']))
            self.pmode_var.set(cfg['polish_mode'])
            self.pmodel_var.set(cfg['polish_model'])
            self.autopaste_var.set(bool(cfg['auto_paste']))
            self.ontop_var.set(bool(cfg['ontop']))
            self.agg_var.set(bool(cfg['aggressive_clean']))
            self.auto_var.set(bool(autostart_get()))
            self.connector_mode_var.set(_cfg_get(cfg, 'connector_mode', 'builtin'))
            self.connector_kind_var.set(_cfg_get(cfg, 'connector_kind', 'local'))
            self.connector_url_var.set(str(_cfg_get(cfg, 'connector_url', '') or ''))
            self.connector_model_var.set(str(_cfg_get(cfg, 'connector_model', '') or ''))
            self.connector_api_key_var.set(str(_cfg_get(cfg, 'connector_api_key', '') or ''))
            self.connector_live_var.set(bool(_cfg_get(cfg, 'connector_live', True)))
            self._load_devices()
            self._reset_lang_memory()
        finally:
            self._loading = False
        self._saved_flash = False
        self._dirty = False
        self._baseline = self._snapshot()
        self.theme = self.app.theme if self.app.theme in PALETTES else 'light'
        self.pal = PALETTES[self.theme]
        self.app._settings_active = True
        self._build()

    def cancel(self):
        """Close button / Cancel: discard unsaved edits (with confirmation) and withdraw."""
        self._stop_meter()
        self._cancel_jobs()
        self._hide_toast()
        if self._dirty:
            try:
                import tkinter.messagebox as _mb
                want = _mb.askyesno('ZeroKeys — Unsaved changes',
                                    'You have unsaved changes. Close and discard them?',
                                    icon='warning', parent=self.win)
            except Exception:
                want = True
            if not want:
                return  # stay open, keep edits
        self._loading = True
        try:
            self.reopen_vars_silent()
        except Exception:
            pass
        finally:
            self._loading = False
        self._dirty = False
        self._saved_flash = False
        try:
            self.win.withdraw()
            self.win.update_idletasks()
        except Exception:
            pass
        self.app._settings_active = False
        try:
            self.app._sync_overlay_topmost()
        except Exception:
            pass

    def reopen_vars_silent(self):
        # helper used by cancel to make the Tk vars match the saved config again
        cfg = self.app.cfg
        self.model_var.set(cfg['model'])
        self.lang_var.set(cfg['lang'])
        self.hotkey_var.set(cfg.hotkey_name)
        self.polish_var.set(bool(cfg['polish_enabled']))
        self.pmode_var.set(cfg['polish_mode'])
        self.pmodel_var.set(cfg['polish_model'])
        self.autopaste_var.set(bool(cfg['auto_paste']))
        self.ontop_var.set(bool(cfg['ontop']))
        self.agg_var.set(bool(cfg['aggressive_clean']))
        self.auto_var.set(bool(autostart_get()))
        self.connector_mode_var.set(_cfg_get(cfg, 'connector_mode', 'builtin'))
        self.connector_kind_var.set(_cfg_get(cfg, 'connector_kind', 'local'))
        self.connector_provider_var.set(_cfg_get(cfg, 'connector_provider', 'custom'))
        self.connector_url_var.set(str(_cfg_get(cfg, 'connector_url', '') or ''))
        self.connector_model_var.set(str(_cfg_get(cfg, 'connector_model', '') or ''))
        self.connector_api_key_var.set(str(_cfg_get(cfg, 'connector_api_key', '') or ''))
        self.connector_live_var.set(bool(_cfg_get(cfg, 'connector_live', True)))
        self._load_devices()
        self._reset_lang_memory()
        self._baseline = self._snapshot()
        self._dirty = False

    def apply_theme(self, theme):
        if theme not in PALETTES or theme == self.theme:
            return
        self._stop_meter()
        self._cancel_jobs()
        self._hide_toast()
        self.theme = theme
        self.pal = PALETTES[theme]
        self.win.configure(fg_color=self.pal['win_bg'])
        self._build()

    def toggle_theme(self):
        self.app.toggle_theme()

    def select_tab(self, key):
        if key not in [t[0] for t in self.TABS] or key == self.active_tab:
            return
        self._stop_meter()
        self._cancel_jobs()
        self.active_tab = key
        self._build()

    # ------------------------------------------------------------ primitives
    def _cancel_jobs(self):
        for attr in ('_polish_job', '_saved_job', '_pl_check_job', '_conn_probe_job'):
            job = getattr(self, attr, None)
            if job is not None:
                try:
                    self.win.after_cancel(job)
                except Exception:
                    pass
                setattr(self, attr, None)

    def _measure(self, text, px, bold=False):
        fam = UI_FAMILY
        f = tkfont.Font(family=fam, size=-max(6, int(round(px * self.S))),
                        weight='bold' if bold else 'normal')
        return f.measure(text) / float(self.S)

    def _icon(self, name, color, size=18, stroke=1.8):
        cache = getattr(self, '_icon_cache', None)
        if cache is None:
            cache = self._icon_cache = {}
        key = (name, color, size, stroke)
        img = cache.get(key)
        if img is None:
            src = _pil_icon(name, color, int(round(size * 2)), stroke)
            img = ctk.CTkImage(light_image=src, dark_image=src, size=(int(size), int(size)))
            cache[key] = img
        if img not in self._imgs_keep:
            self._imgs_keep.append(img)
        return img

    def _seg_button(self, parent, text, width, command):
        pal = self.pal
        return ctk.CTkButton(parent, text=text, width=width, height=32, corner_radius=8, border_width=0,
                             fg_color='transparent', hover_color=pal['seg_hover'], text_color=pal['seg_text'],
                             font=_ctk_font(12.5), command=command)

    def _style_seg(self, btn, on):
        pal = self.pal
        try:
            btn.configure(fg_color=pal['seg_active_bg'] if on else 'transparent',
                          text_color=pal['seg_active_text'] if on else pal['seg_text'],
                          border_width=1 if on else 0,
                          border_color=pal['seg_active_border'] if on else pal['seg_active_bg'])
        except Exception:
            pass

    def _entry(self, parent, variable, placeholder='', show=None, width=540):
        pal = self.pal
        kw = dict(textvariable=variable, width=width, height=38, corner_radius=10, border_width=1,
                  fg_color=pal['input_bg'], border_color=pal['input_border'], text_color=pal['text'],
                  placeholder_text_color=pal['text_faint'], font=_ctk_font(12.5),
                  placeholder_text=placeholder)
        if show:
            kw['show'] = show
        return ctk.CTkEntry(parent, **kw)

    def _lbl(self, parent, text, px=12.5, color='text', bold=False, wrap=0, justify='left', anchor='w',
             mono=False, **kw):
        # scale hardcoded logical wraplengths so they track DPI scaling
        try:
            wrap = int(round(wrap * self.S)) if wrap > 0 else 0
        except Exception:
            pass
        return ctk.CTkLabel(parent, text=text, font=_ctk_font(px, bold=bold, mono=mono),
                            text_color=self.pal.get(color, color), anchor=anchor, justify=justify,
                            wraplength=wrap, height=0, **kw)

    def _chip(self, parent, text, bg, fg, border, px=11, bold=True, pad=9, h=22, radius=11):
        w = max(24, int(round(self._measure(text, px, bold) + 2 * pad)))
        return ctk.CTkLabel(parent, text=text, width=w, height=h, corner_radius=radius, fg_color=bg,
                            text_color=fg, border_width=1, border_color=border,
                            font=_ctk_font(px, bold=bold), anchor='center')

    def _style_chip(self, lbl, text, bg, fg, border, px=11, bold=True, pad=9):
        w = max(24, int(round(self._measure(text, px, bold) + 2 * pad)))
        lbl.configure(text=text, width=w, fg_color=bg, text_color=fg, border_color=border)

    def _row_line(self, parent):
        ln = tk.Frame(parent, bg=self.pal['line_soft'], height=1)
        ln.place(x=0, y=0, relwidth=1.0, height=1)
        return ln

    def _hairline(self, parent, row):
        ln = tk.Frame(parent, bg=self.pal['line'], height=1)
        ln.grid(row=row, column=0, sticky='ew')
        return ln

    def _combo(self, parent, variable, values, width=320):
        """Rounded field with a uniform hairline border and a crisp chevron."""
        pal, S = self.pal, self.S
        outer = ctk.CTkFrame(parent, fg_color=pal['input_bg'], border_color=pal['input_border'],
                             border_width=1, corner_radius=10, width=width, height=38)
        outer.pack_propagate(False)
        outer.grid_propagate(False)
        cb = ctk.CTkComboBox(outer, variable=variable, values=list(values), state='readonly',
                             width=width - 4, height=34, corner_radius=8, border_width=0,
                             fg_color=pal['input_bg'], border_color=pal['input_bg'],
                             button_color=pal['input_bg'], button_hover_color=pal['input_bg'],
                             dropdown_fg_color=pal['dropdown_bg'], dropdown_hover_color=pal['dropdown_hover'],
                             dropdown_text_color=pal['text'], text_color=pal['text'],
                             font=_ctk_font(13), dropdown_font=_ctk_font(12.5))
        cb.pack(fill='both', expand=True, padx=2, pady=2)
        isz = max(8, int(round(16 * S)))
        src = _pil_icon('chevron', pal['text_muted'], isz * 2, stroke=2.0).resize((isz, isz), Image.LANCZOS)
        photo = ImageTk.PhotoImage(src)
        outer._chevron_photo = photo
        arrow = tk.Label(outer, image=photo, bg=pal['input_bg'], bd=0, highlightthickness=0,
                         cursor='hand2')
        arrow.place(relx=1.0, x=-int(round(11 * S)), rely=0.5, anchor='e')
        outer._arrow = arrow
        outer._combo = cb
        arrow.bind('<Button-1>', lambda e: (cb._open_dropdown_menu(), 'break')[1])
        return outer

    def _make_toggle(self, parent, var):
        tg = _Toggle(parent, var, self.pal, self.S, self.pal['card_bg'])
        self._toggles.append(tg)
        return tg

    # ------------------------------------------------------------ build root
    def _build(self):
        self._stop_meter()
        self._cancel_jobs()
        self._hide_toast()
        self.pal = PALETTES[self.theme]
        self.win.configure(fg_color=self.pal['win_bg'])
        for w in list(self.win.winfo_children()):
            try:
                w.destroy()
            except Exception:
                pass
        self._imgs_keep = []
        self._nav_items = {}
        self._toggles = []
        self._meta_lang = self._meta_size = self._meta_speed = self._meta_status = None
        self._meta_note = None
        self._lang_btns = {}
        self._lang_seg = None
        self._lang_single = None
        self._lang_single_note = None
        self._lang_box = None
        self._lang_holder = None
        self._warn_box = None
        self._polish_body = None
        self._keycap_canvas = None
        self._meter_canvas = None
        self._note_lbl = None
        self._save_btn = None
        self._cancel_btn = None
        self._theme_toggle = None
        self._toast_win = None
        self._builtin_field = None
        self._conn_field = None
        self._lang_field = None
        self._src_btns = {}
        self._conn_kind_btns = {}
        self._conn_status = None
        self._conn_note = None
        self._conn_url_entry = None
        self._conn_url_hint = None
        self._conn_model_entry = None
        self._conn_key_entry = None
        self._conn_test_btn = None
        self._conn_test_lbl = None
        self._conn_test_running = False
        self._conn_test_sig = None
        self._conn_test_token = getattr(self, '_conn_test_token', 0) + 1
        # The panel was rebuilt: drop the cached live-probe so the new dot re-checks.
        self._conn_live_token = getattr(self, '_conn_live_token', 0) + 1
        self._conn_live_running = False
        self._conn_live_sig = None
        self._conn_live_res = None
        self._privacy_box = None
        self._privacy_title_lbl = None
        self._privacy_body_lbl = None
        self.win.grid_columnconfigure(0, weight=0, minsize=int(round(228 * self.S)))
        self.win.grid_columnconfigure(1, weight=1)
        self.win.grid_rowconfigure(0, weight=1)
        self._build_sidebar()
        self._build_main()
        self._refresh_privacy()
        self._update_note()
        if self.active_tab == 'input':
            self._start_meter()

    def _build_sidebar(self):
        pal = self.pal
        sb = ctk.CTkFrame(self.win, fg_color=pal['sidebar_bg'], corner_radius=0, width=228)
        sb.grid(row=0, column=0, sticky='nsew')
        # Pin the 228px logical sidebar: without this the grid would shrink it
        # down to the privacy card's requested width (the canvases request 1px).
        sb.grid_propagate(False)
        sb.grid_columnconfigure(0, weight=1)
        sb.grid_rowconfigure(2, weight=1)
        # brand
        brand = ctk.CTkFrame(sb, fg_color='transparent')
        brand.grid(row=0, column=0, sticky='ew', padx=22, pady=(24, 20))
        brand.grid_columnconfigure(1, weight=1)
        mark_pil = _brand_mark(self.theme, 152)
        self._imgs_keep.append(mark_pil)
        mark_img = ctk.CTkImage(light_image=mark_pil, dark_image=mark_pil, size=(38, 38))
        self._imgs_keep.append(mark_img)
        ctk.CTkLabel(brand, text='', image=mark_img, width=38, height=38).grid(
            row=0, column=0, rowspan=2, sticky='w', padx=(0, 10))
        self._lbl(brand, 'ZeroKeys', 16, 'text', True).grid(row=0, column=1, sticky='w')
        self._lbl(brand, "Don't Type. Just Speak.", 10.5, 'text_faint').grid(row=1, column=1, sticky='w', pady=(2, 0))
        # nav
        nav = ctk.CTkFrame(sb, fg_color='transparent')
        nav.grid(row=1, column=0, sticky='ew', padx=14)
        nav.grid_columnconfigure(0, weight=1)
        for i, (key, label, icon, badge) in enumerate(self.TABS):
            item = _NavItem(nav, self, key, label, icon, badge, self.S)
            item.grid(row=i, column=0, sticky='ew', pady=2)
            self._nav_items[key] = item
        # privacy card
        pr = ctk.CTkFrame(sb, fg_color=pal['privacy_bg'], border_color=pal['privacy_border'],
                          border_width=1, corner_radius=12)
        pr.grid(row=3, column=0, sticky='ew', padx=14, pady=(12, 16))
        pr.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(pr, text='', image=self._icon('shield', pal['accent'], 17), width=18, height=18).grid(
            row=0, column=0, sticky='nw', padx=(12, 8), pady=(13, 0))
        tf = ctk.CTkFrame(pr, fg_color='transparent')
        tf.grid(row=0, column=1, sticky='ew', padx=(0, 10), pady=(11, 11))
        p_title, p_short, _pl, _pb, _pk = _privacy_summary(
            self.connector_mode_var.get(), self.connector_kind_var.get(), self.connector_url_var.get())
        self._privacy_title_lbl = self._lbl(tf, p_title, 12, 'text', True)
        self._privacy_title_lbl.pack(fill='x')
        self._privacy_body_lbl = self._lbl(tf, p_short, 11, 'text_muted', wrap=136)
        self._privacy_body_lbl.pack(fill='x', pady=(2, 0))

    def _build_main(self):
        pal = self.pal
        mainf = ctk.CTkFrame(self.win, fg_color=pal['win_bg'], corner_radius=0)
        mainf.grid(row=0, column=1, sticky='nsew')
        mainf.grid_columnconfigure(0, weight=1)
        mainf.grid_rowconfigure(2, weight=1)
        self._main_frame = mainf
        # slim caption strip
        bar = ctk.CTkFrame(mainf, fg_color=pal['topbar_bg'], corner_radius=0, height=50)
        bar.grid(row=0, column=0, sticky='ew')
        bar.grid_propagate(False)
        bar.grid_columnconfigure(0, weight=1)
        bar.grid_rowconfigure(0, weight=1)
        cap = ctk.CTkFrame(bar, fg_color='transparent')
        cap.grid(row=0, column=0, sticky='w', padx=30)
        ctk.CTkLabel(cap, text='ZeroKeys', font=_ctk_font(12.5, bold=True), text_color=pal['text_2'],
                     height=0).pack(side='left')
        ctk.CTkLabel(cap, text='  —  Settings', font=_ctk_font(12.5), text_color=pal['text_muted'],
                     height=0).pack(side='left')
        self._theme_toggle = _ThemeToggle(bar, self, self.S)
        self._theme_toggle.grid(row=0, column=1, sticky='e', padx=(0, 26))
        self._hairline(mainf, 1)
        scroll = ctk.CTkScrollableFrame(mainf, fg_color=pal['win_bg'], corner_radius=0,
                                        scrollbar_fg_color=pal['win_bg'],
                                        scrollbar_button_color=pal['scroll_thumb'],
                                        scrollbar_button_hover_color=pal['scroll_thumb_hover'])
        scroll.grid(row=2, column=0, sticky='nsew')
        self.scroll = scroll
        content = ctk.CTkFrame(scroll, fg_color='transparent')
        content.pack(fill='both', expand=True, padx=30, pady=(20, 22))
        content.grid_columnconfigure(0, weight=1)
        self._content = content
        builder = {'general': self._panel_general, 'transcription': self._panel_transcription,
                   'input': self._panel_input, 'polish': self._panel_polish,
                   'about': self._panel_about}.get(self.active_tab, self._panel_general)
        builder(content)
        self._hairline(mainf, 3)
        self._build_footer(mainf)

    def _build_footer(self, parent):
        pal = self.pal
        ft = ctk.CTkFrame(parent, fg_color=pal['footer_bg'], corner_radius=0, height=62)
        ft.grid(row=4, column=0, sticky='ew')
        ft.grid_propagate(False)
        ft.grid_columnconfigure(0, weight=1)
        ft.grid_rowconfigure(0, weight=1)
        self._note_lbl = ctk.CTkLabel(ft, text='', font=_ctk_font(11.5), text_color=pal['footer_note'],
                                      anchor='w', height=0)
        self._note_lbl.grid(row=0, column=0, sticky='w', padx=(30, 12))
        self._cancel_btn = ctk.CTkButton(ft, text='Cancel', command=self.cancel, width=80, height=36,
                                         corner_radius=10, fg_color=pal['btn_ghost_bg'],
                                         hover_color=pal['btn_ghost_hover'], border_width=1,
                                         border_color=pal['btn_ghost_border'], text_color=pal['btn_ghost_text'],
                                         font=_ctk_font(12.5))
        self._cancel_btn.grid(row=0, column=1, padx=(0, 8))
        self._save_btn = ctk.CTkButton(ft, text='Save changes', command=self.save, width=124, height=36,
                                       corner_radius=10, fg_color=pal['btn_primary_bg'],
                                       hover_color=pal['btn_primary_hover'], border_width=0,
                                       text_color=pal['btn_primary_text'], font=_ctk_font(12.5, bold=True))
        self._save_btn.grid(row=0, column=2, padx=(0, 26))

    # ---------------------------------------------------- reusable fragments
    def _panel_header(self, parent, eyebrow, title, lede):
        pal = self.pal
        self._lbl(parent, eyebrow.upper(), 10.5, pal['accent'], True).pack(fill='x')
        self._lbl(parent, title, 22, 'text', True).pack(fill='x', pady=(5, 0))
        self._lbl(parent, lede, 13, 'text_muted', wrap=590).pack(fill='x', pady=(6, 14))

    def _card(self, parent, fg=None, border=None, pady=(0, 16)):
        pal = self.pal
        card = ctk.CTkFrame(parent, fg_color=fg or pal['card_bg'], border_color=border or pal['card_border'],
                            border_width=1, corner_radius=14)
        card.pack(fill='x', pady=pady)
        return card

    def _field(self, card, label, desc, divider=False):
        f = ctk.CTkFrame(card, fg_color='transparent', corner_radius=0)
        f.pack(fill='x')
        if divider:
            self._row_line(f)
        self._lbl(f, label, 13.5, 'text', True).pack(fill='x', padx=18, pady=(16, 0))
        self._lbl(f, desc, 12, 'text_muted', wrap=560).pack(fill='x', padx=18, pady=(3, 0))
        return f

    def _row(self, card, icon, title, desc, control=None, danger=False, divider=False, chip=None, wrap=540):
        pal = self.pal
        row = ctk.CTkFrame(card, fg_color='transparent', corner_radius=0)
        row.pack(fill='x')
        if divider:
            self._row_line(row)
        row.grid_columnconfigure(1, weight=1)
        if danger:
            ibg, ibd, ifg = pal['row_icon_danger_bg'], pal['row_icon_danger_border'], pal['row_icon_danger_fg']
        else:
            ibg, ibd, ifg = pal['row_icon_bg'], pal['row_icon_border'], pal['row_icon_fg']
        box = ctk.CTkFrame(row, width=36, height=36, corner_radius=10, fg_color=ibg, border_width=1,
                           border_color=ibd)
        box.grid(row=0, column=0, rowspan=2, sticky='n', padx=(18, 14), pady=(15, 15))
        box.grid_propagate(False)
        ctk.CTkLabel(box, text='', image=self._icon(icon, ifg, 18), width=36, height=36).place(
            relx=0.5, rely=0.5, anchor='center')
        tf = ctk.CTkFrame(row, fg_color='transparent')
        tf.grid(row=0, column=1, sticky='w', pady=(15, 0))
        ctk.CTkLabel(tf, text=title, font=_ctk_font(13.5, bold=True), text_color=pal['text'], anchor='w',
                     height=0).pack(side='left')
        if chip:
            ctext, cstyle = chip
            if cstyle == 'green':
                cbg, cbd, cfgc = pal['chip_green_bg'], pal['chip_green_border'], pal['chip_green_text']
            else:
                cbg, cbd, cfgc = pal['chip_bg'], pal['chip_border'], pal['chip_text']
            self._chip(tf, ctext, cbg, cfgc, cbd, px=10, pad=7, h=20).pack(side='left', padx=(8, 0))
        self._lbl(row, desc, 12, 'text_muted', wrap=wrap).grid(row=1, column=1, sticky='nw', pady=(3, 15),
                                                               padx=(0, 10))
        if control is not None:
            if callable(control):
                control = control(row)
            control.grid(row=0, column=2, rowspan=2, padx=(0, 18), pady=(15, 15), sticky='e')
        return row

    def _callout_make(self, parent, lead, body, kind='info'):
        pal = self.pal
        if kind == 'warn':
            bg, bd, txt = pal['warn_bg'], pal['warn_border'], pal['warn_text']
            lead_c, ico_c, ico = pal['warn_strong'], pal['warn_icon'], 'alert'
        else:
            bg, bd, txt = pal['callout_bg'], pal['callout_border'], pal['callout_text']
            lead_c, ico_c = pal['text'], pal['callout_icon']
            ico = 'shield' if 'private' in lead.lower() else 'info'
        box = ctk.CTkFrame(parent, fg_color=bg, border_color=bd, border_width=1, corner_radius=12)
        box.grid_columnconfigure(1, weight=1)
        ico_lbl = ctk.CTkLabel(box, text='', image=self._icon(ico, ico_c, 17), width=19, height=19)
        ico_lbl.grid(row=0, column=0, sticky='nw', padx=(14, 10), pady=(12, 10))
        tf = ctk.CTkFrame(box, fg_color='transparent')
        tf.grid(row=0, column=1, sticky='ew', padx=(0, 14), pady=(10, 11))
        lead_lbl = self._lbl(tf, lead, 12, lead_c, True)
        lead_lbl.pack(fill='x')
        body_lbl = self._lbl(tf, body, 12, txt, wrap=560)
        body_lbl.pack(fill='x', pady=(2, 0))
        box._lead_lbl = lead_lbl
        box._body_lbl = body_lbl
        box._icon_lbl = ico_lbl
        return box

    def _restyle_callout(self, box, lead, body, kind='info'):
        pal = self.pal
        if box is None or not box.winfo_exists():
            return
        try:
            if kind == 'warn':
                bg, bd, txt = pal['warn_bg'], pal['warn_border'], pal['warn_text']
                lead_c, ico_c, ico = pal['warn_strong'], pal['warn_icon'], 'alert'
            else:
                bg, bd, txt = pal['callout_bg'], pal['callout_border'], pal['callout_text']
                lead_c, ico_c = pal['text'], pal['callout_icon']
                ico = 'shield' if 'private' in lead.lower() or 'endpoint' in lead.lower() else 'info'
            box.configure(fg_color=bg, border_color=bd)
            box._icon_lbl.configure(image=self._icon(ico, ico_c, 17))
            box._lead_lbl.configure(text=lead, text_color=lead_c)
            box._body_lbl.configure(text=body, text_color=txt)
        except Exception:
            pass

    def _callout(self, parent, lead, body, kind='info', pady=(6, 0)):
        box = self._callout_make(parent, lead, body, kind)
        box.pack(fill='x', pady=pady)
        return box

    # -------------------------------------------------------- GENERAL panel
    def _panel_general(self, parent):
        self._panel_header(parent, 'General', 'Behavior',
                           'Small choices that shape how ZeroKeys fits into your day.')
        card = self._card(parent)
        pal = self.pal
        rows = [('paste', 'Auto-paste at cursor',
                 "Inserts finished text with Ctrl+V into the app you're using. Turn off to copy to the clipboard instead.",
                 self.autopaste_var),
                ('layers', 'Keep overlay on top',
                 "Pins the floating bar above other windows so it's always in reach.", self.ontop_var),
                ('power', 'Launch at Windows startup',
                 'Starts ZeroKeys quietly when you sign in, ready for your first hotkey.', self.auto_var),
                ('filter', 'Aggressive filler removal',
                 'Tighter rule-based cleanup: “going to” becomes “gonna”, “want to” becomes “wanna”.', self.agg_var)]
        for i, (icon, title, desc, var) in enumerate(rows):
            self._row(card, icon, title, desc,
                      control=lambda r, v=var: self._make_toggle(r, v),
                      divider=(i > 0))
        self._callout(parent, 'Heads up.',
                      'Overlay position is remembered automatically when you drag the bar — no setting needed.')

    # -------------------------------------------------- TRANSCRIPTION panel
    def _panel_transcription(self, parent):
        pal = self.pal
        self._panel_header(parent, 'Transcription', 'Speech to text',
                           'Pick a speech engine and the language you speak. Built-in models run fully '
                           'offline on your CPU; a custom connector sends audio to the endpoint you configure.')
        card = self._card(parent)
        # ---- source: built-in model vs custom connector ------------------------
        f0 = self._field(card, 'Transcription source',
                         'Use the built-in offline model, or connect any OpenAI-compatible transcription endpoint.')
        self._src_seg = ctk.CTkFrame(f0, fg_color=pal['seg_bg'], border_color=pal['seg_border'],
                                     border_width=1, corner_radius=11)
        self._src_seg.pack(anchor='w', padx=18, pady=(11, 14))
        self._src_btns = {}
        for i, (val, label, w) in enumerate((('builtin', 'Built-in model', 124),
                                             ('custom', 'Custom connector', 138))):
            b = self._seg_button(self._src_seg, label, w, lambda v=val: self.connector_mode_var.set(v))
            b.grid(row=0, column=i, padx=(3 if i == 0 else 0, 3 if i == 1 else 0), pady=3)
            self._src_btns[val] = b
        # ---- built-in model (offline) ------------------------------------------
        f1 = self._field(card, 'Speech model',
                         'Bigger models are more accurate but slower. Each model downloads once, then runs fully offline.',
                         divider=True)
        self._builtin_field = f1
        choices = list(dict.fromkeys(TRANSCRIPTION_MODELS))
        if self.model_var.get() not in choices:
            choices.append(self.model_var.get())
        self._combo(f1, self.model_var, choices).pack(anchor='w', padx=18, pady=(11, 0))
        meta = ctk.CTkFrame(f1, fg_color='transparent')
        meta.pack(anchor='w', padx=18, pady=(10, 16))
        self._meta_lang = self._chip(meta, 'English only', pal['chip_green_bg'], pal['chip_green_text'],
                                     pal['chip_green_border'])
        self._meta_size = self._chip(meta, '—', pal['chip_bg'], pal['chip_text'], pal['chip_border'])
        self._meta_speed = self._chip(meta, '—', pal['chip_bg'], pal['chip_text'], pal['chip_border'])
        self._meta_status = self._chip(meta, 'Checking…', pal['chip_bg'], pal['chip_text'], pal['chip_border'])
        self._meta_lang.pack(side='left', padx=(0, 7))
        self._meta_size.pack(side='left', padx=(0, 7))
        self._meta_speed.pack(side='left', padx=(0, 7))
        self._meta_status.pack(side='left', padx=(0, 9))
        self._meta_note = self._lbl(meta, '', 11, 'text_faint')
        self._meta_note.pack(side='left')
        # ---- custom connector ---------------------------------------------------
        f3 = self._field(card, 'Custom connector',
                         'OpenAI-compatible POST /audio/transcriptions endpoint. Works with local servers '
                         '(faster-whisper-server, Speaches, whisper.cpp) and cloud APIs (OpenAI, Groq).',
                         divider=True)
        self._conn_field = f3
        crow = ctk.CTkFrame(f3, fg_color='transparent')
        crow.pack(anchor='w', padx=18, pady=(10, 0))
        self._conn_status = self._chip(crow, 'Not configured', pal['chip_bg'], pal['chip_text'],
                                       pal['chip_border'])
        self._conn_status.pack(side='left', padx=(0, 8))
        self._conn_note = self._lbl(crow, '', 11, 'text_faint')
        self._conn_note.pack(side='left')
        # Small refresh circle: green when the endpoint answers, red when offline.
        self._conn_live_btn = self._status_button(crow, self._check_connector_live)
        self._conn_live_btn.pack(side='left', padx=(11, 0))
        self._conn_live_lbl = self._lbl(crow, '', 11, 'text_faint', wrap=300)
        self._conn_live_lbl.pack(side='left', padx=(7, 0))
        self._lbl(f3, 'Endpoint type', 12.5, 'text', True).pack(fill='x', padx=18, pady=(12, 0))
        self._conn_kind_seg = ctk.CTkFrame(f3, fg_color=pal['seg_bg'], border_color=pal['seg_border'],
                                           border_width=1, corner_radius=11)
        self._conn_kind_seg.pack(anchor='w', padx=18, pady=(7, 0))
        self._conn_kind_btns = {}
        for i, (val, label, w) in enumerate((('local', 'Local server', 108), ('cloud', 'Cloud API', 100))):
            b = self._seg_button(self._conn_kind_seg, label, w, lambda v=val: self.connector_kind_var.set(v))
            b.grid(row=0, column=i, padx=(3 if i == 0 else 0, 3 if i == 1 else 0), pady=3)
            self._conn_kind_btns[val] = b
        self._lbl(f3, 'Provider', 12.5, 'text', True).pack(fill='x', padx=18, pady=(14, 0))
        self._conn_provider_seg = ctk.CTkFrame(f3, fg_color=pal['seg_bg'],
                                               border_color=pal['seg_border'],
                                               border_width=1, corner_radius=11)
        self._conn_provider_seg.pack(anchor='w', padx=18, pady=(7, 0))
        self._conn_provider_btns = {}
        prov_w = max(100, int(300 / max(1, len(CONNECTOR_PROVIDERS))))
        for i, (pval, plabel, purl) in enumerate(CONNECTOR_PROVIDERS):
            b = self._seg_button(self._conn_provider_seg, plabel, prov_w,
                                 lambda v=pval, u=purl: self._pick_provider(v, u))
            b.grid(row=0, column=i,
                   padx=(3 if i == 0 else 0, 3 if i == len(CONNECTOR_PROVIDERS) - 1 else 0),
                   pady=3)
            self._conn_provider_btns[pval] = b
        self._style_provider_seg()
        self.connector_provider_var.trace_add('write', lambda *a: self._style_provider_seg())
        self._lbl(f3, 'Endpoint URL', 12.5, 'text', True).pack(fill='x', padx=18, pady=(14, 0))
        self._conn_url_entry = self._entry(f3, self.connector_url_var,
                                           placeholder='http://localhost:8000  (path added automatically)')
        self._conn_url_entry.pack(fill='x', padx=18, pady=(6, 0))
        self._conn_url_hint = self._lbl(f3, '', 11, 'text_faint', wrap=560)
        self._conn_url_hint.pack(fill='x', padx=18, pady=(4, 0))
        self._lbl(f3, 'Model name (sent as "model")', 12.5, 'text', True).pack(fill='x', padx=18, pady=(12, 0))
        self._conn_model_entry = self._entry(f3, self.connector_model_var,
                                             placeholder='whisper-1 · whisper-large-v3-turbo · optional for local')
        self._conn_model_entry.pack(fill='x', padx=18, pady=(6, 0))
        self._lbl(f3, 'API key (optional)', 12.5, 'text', True).pack(fill='x', padx=18, pady=(12, 0))
        self._conn_key_entry = self._entry(f3, self.connector_api_key_var,
                                           placeholder='sk-… (stored locally in config.json)', show='•')
        self._conn_key_entry.pack(fill='x', padx=18, pady=(6, 0))
        lr = ctk.CTkFrame(f3, fg_color='transparent')
        lr.pack(fill='x', padx=18, pady=(14, 0))
        lr.grid_columnconfigure(0, weight=1)
        self._lbl(lr, 'Live transcription', 12.5, 'text', True).grid(row=0, column=0, sticky='w')
        self._lbl(lr, 'Send short chunks while you speak so words appear as you talk. Turn off to upload the '
                     'whole recording in one request when you stop.', 11.5, 'text_muted', wrap=440).grid(
            row=1, column=0, sticky='w', pady=(2, 0))
        self._make_toggle(lr, self.connector_live_var).grid(row=0, column=1, rowspan=2, padx=(12, 0), sticky='e')
        tr = ctk.CTkFrame(f3, fg_color='transparent')
        tr.pack(fill='x', padx=18, pady=(14, 16))
        self._conn_test_btn = ctk.CTkButton(tr, text='Test connection', command=self._test_connector,
                                            width=132, height=34, corner_radius=10, border_width=1,
                                            fg_color=pal['btn_ghost_bg'], hover_color=pal['btn_ghost_hover'],
                                            border_color=pal['btn_ghost_border'], text_color=pal['btn_ghost_text'],
                                            font=_ctk_font(12.5, bold=True))
        self._conn_test_btn.pack(side='left')
        self._conn_test_lbl = self._lbl(tr, '', 11.5, 'text_muted', wrap=360)
        self._conn_test_lbl.pack(side='left', padx=(10, 0), fill='x', expand=True)
        # spoken language — English-only models speak only English, so the
        # हिन्दी / Auto-detect choices are hidden for them and language is locked to English.
        f2 = self._field(card, 'Spoken language',
                         'Fix the language for speed, or let auto-detect pick it from your speech.', divider=True)
        self._lang_field = f2
        self._lang_host = ctk.CTkFrame(f2, fg_color='transparent')
        self._lang_host.pack(anchor='w', padx=18, pady=(11, 0))
        # multilingual models: English / हिन्दी / Auto-detect segmented control
        self._lang_seg = ctk.CTkFrame(self._lang_host, fg_color=pal['seg_bg'],
                                      border_color=pal['seg_border'], border_width=1, corner_radius=11)
        self._lang_btns = {}
        for i, (val, label, w) in enumerate((('en', 'English', 82), ('hi', 'हिन्दी', 72), ('auto', 'Auto-detect', 104))):
            b = ctk.CTkButton(self._lang_seg, text=label, width=w, height=32, corner_radius=8, border_width=0,
                              fg_color='transparent', hover_color=pal['seg_hover'], text_color=pal['seg_text'],
                              font=_ctk_font(12.5), command=lambda v=val: self.lang_var.set(v))
            b.grid(row=0, column=i, padx=(3 if i == 0 else 0, 3 if i == 2 else 0), pady=3)
            self._lang_btns[val] = b
        # English-only models: one fixed English pill, no irrelevant choices
        self._lang_single = ctk.CTkFrame(self._lang_host, fg_color='transparent')
        en_seg = ctk.CTkFrame(self._lang_single, fg_color=pal['seg_bg'], border_color=pal['seg_border'],
                              border_width=1, corner_radius=11)
        en_seg.pack(side='left')
        en_pill = ctk.CTkFrame(en_seg, fg_color=pal['seg_active_bg'], border_color=pal['seg_active_border'],
                               border_width=1, corner_radius=8, width=82, height=32)
        en_pill.pack(padx=3, pady=3)
        en_pill.pack_propagate(False)
        ctk.CTkLabel(en_pill, text='English', font=_ctk_font(12.5), text_color=pal['seg_active_text'],
                     height=0).place(relx=0.5, rely=0.5, anchor='center')
        self._lang_single_note = self._lbl(self._lang_single, 'English only · fixed for this model',
                                           11.5, 'text_faint')
        self._lang_single_note.pack(side='left', padx=(10, 0))
        holder = ctk.CTkFrame(f2, fg_color='transparent', height=1)
        holder.pack(fill='x', padx=18)
        self._lang_holder = holder
        self._lang_box = self._callout_make(holder, '', '', 'info')
        ctk.CTkFrame(f2, fg_color='transparent', height=16, width=1).pack()
        self._refresh_transcription_dyn()
        self._privacy_box = self._callout_make(parent, '', '', 'info')
        self._privacy_box.pack(fill='x', pady=(6, 0))
        self._refresh_privacy()

    def _refresh_model_status(self, model, info):
        if self._meta_status is None or not self._meta_status.winfo_exists():
            return
        pal = self.pal
        chip = note = None
        kind = 'neutral'
        loader = getattr(self.app, 'model_loader', None)
        active = (loader is not None and getattr(loader, 'alive', False)
                  and getattr(loader, 'model', None) == model)
        if active:
            try:
                snap = loader.progress_snapshot()
            except Exception:
                snap = {}
            phase = snap.get('phase') or 'checking'
            done = int(snap.get('done') or 0)
            total = int(snap.get('total') or 0)
            if phase == 'downloading':
                kind = 'warn'
                if total > 0:
                    pct = max(0, min(100, int(done * 100 / float(total))))
                    chip = f'Downloading {pct}%'
                    note = f'{_fmt_bytes(done)} of {_fmt_bytes(total)} · progress on top'
                else:
                    chip = 'Downloading…'
                    note = 'Starting download · progress on top'
            elif phase == 'loading':
                kind = 'warn'
                chip = 'Loading…'
                note = 'Reading model into memory · progress on top'
            elif phase == 'ready':
                kind = 'green'
                chip = 'Ready'
                note = 'Applying model · just a moment'
            elif phase == 'error':
                kind = 'danger'
                chip = 'Failed'
                note = 'Use Retry or Cancel on the card on top'
            else:
                kind = 'warn'
                chip = 'Checking…'
                note = 'Verifying downloaded files'
        elif model_downloaded(model):
            loaded_now = (self.app.cfg['model'] == model
                          and getattr(self.app.trans, 'model_name', None) == model
                          and getattr(self.app.trans, 'loaded', False))
            kind = 'green'
            chip = 'Downloaded'
            if loaded_now:
                note = 'Active now · runs offline'
            elif model != self.app.cfg['model']:
                note = 'On this PC · switches when you save'
            else:
                note = 'On this PC · loads when you save'
        else:
            kind = 'warn'
            chip = 'Not downloaded'
            size = info.get('size', '')
            if model == self.app.cfg['model']:
                note = f'Will download on next start ({size})'
            else:
                note = f'Downloads when you save ({size})'
        if kind == 'green':
            self._style_chip(self._meta_status, chip, pal['chip_green_bg'], pal['chip_green_text'],
                             pal['chip_green_border'])
        elif kind == 'warn':
            self._style_chip(self._meta_status, chip, pal['amber_bg'], pal['amber_text'],
                             pal['amber_border'])
        elif kind == 'danger':
            self._style_chip(self._meta_status, chip, pal['danger_bg'], pal['danger_text'],
                             pal['danger_border'])
        else:
            self._style_chip(self._meta_status, chip, pal['chip_bg'], pal['chip_text'], pal['chip_border'])
        if self._meta_note is not None and self._meta_note.winfo_exists():
            self._meta_note.configure(text=note)

    # ---- custom connector: dynamic state, test button, privacy copy ---------
    def _set_conn_test_text(self, text, tone='muted'):
        lbl = self._conn_test_lbl
        if lbl is None:
            return
        try:
            if not lbl.winfo_exists():
                return
            pal = self.pal
            col = {'ok': pal['accent_deep'] if self.theme == 'light' else pal['accent'],
                   'err': pal['danger_text'],
                   'muted': pal['text_muted']}.get(tone, pal['text_muted'])
            lbl.configure(text=text, text_color=col)
        except Exception:
            pass

    def _conn_signature(self):
        return (self.connector_kind_var.get(), self.connector_url_var.get().strip(),
                self.connector_model_var.get().strip(), self.connector_api_key_var.get().strip(),
                self.lang_var.get())

    def _reset_conn_test(self, clear_label=True):
        if self._conn_test_running:
            self._conn_test_token += 1
            self._conn_test_running = False
        self._conn_test_sig = None
        btn = self._conn_test_btn
        if btn is not None:
            try:
                if btn.winfo_exists():
                    btn.configure(state='normal', text='Test connection')
            except Exception:
                pass
        if clear_label:
            self._set_conn_test_text('', 'muted')

    def _pick_provider(self, pval, purl):
        """User chose a provider preset: fill the URL and mark it chosen."""
        self.connector_provider_var.set(pval)
        if purl:
            self.connector_url_var.set(purl)
        self._style_provider_seg()
        try:
            self._dirty = (self._snapshot() != self._baseline)
            self._update_note()
        except Exception:
            pass

    def _style_provider_seg(self):
        pal = self.pal
        seg = getattr(self, '_conn_provider_seg', None)
        if seg is None or not seg.winfo_exists():
            return
        cur = self.connector_provider_var.get()
        for pval, btn in self._conn_provider_btns.items():
            on = (pval == cur)
            btn.configure(fg_color=pal['seg_active_bg'] if on else 'transparent',
                          text_color=pal['seg_active_text'] if on else pal['seg_text'],
                          border_width=1 if on else 0,
                          border_color=pal['seg_active_border'] if on else pal['seg_active_bg'])

    def _test_connector(self):
        if self.connector_mode_var.get() != 'custom' or self._conn_test_running:
            return
        ok, norm, err = _validate_connector_url(self.connector_url_var.get())
        if not ok:
            self._set_conn_test_text(err or 'Enter a valid endpoint URL', 'err')
            return
        model = self.connector_model_var.get().strip()
        key = self.connector_api_key_var.get().strip()
        lang = self.lang_var.get()
        lang_hint = lang if lang in ('en', 'hi') else ''
        self._conn_test_running = True
        self._conn_test_token += 1
        token = self._conn_test_token
        self._conn_test_sig = self._conn_signature()
        btn = self._conn_test_btn
        if btn is not None:
            try:
                btn.configure(state='disabled', text='Testing…')
            except Exception:
                pass
        self._set_conn_test_text('Contacting endpoint…', 'muted')

        def work():
            res = connector_selftest(norm, model=model, api_key=key, lang=lang_hint,
                                     timeout=CONNECTOR_TEST_TIMEOUT)
            try:
                self.app.root.after(0, lambda: self._finish_connector_test(token, res))
            except Exception:
                pass

        threading.Thread(target=work, daemon=True).start()

    def _finish_connector_test(self, token, res):
        if token != self._conn_test_token:
            return
        self._conn_test_running = False
        btn = self._conn_test_btn
        if btn is not None:
            try:
                if btn.winfo_exists():
                    btn.configure(state='normal', text='Test connection')
            except Exception:
                pass
        try:
            ok, msg, secs = res
        except Exception:
            ok, msg, secs = False, 'Unexpected test result', 0.0
        if ok:
            self._set_conn_test_text(f'Connected · {secs:.2f}s', 'ok')
            self._apply_conn_live(True, '')
        else:
            self._set_conn_test_text(f'Failed · {msg}', 'err')

    # ---- custom connector: live endpoint indicator (refresh circle) ---------
    def _conn_live_signature(self):
        return (self.connector_mode_var.get(), self.connector_url_var.get().strip(),
                self.connector_api_key_var.get().strip())

    def _set_conn_live_text(self, text, tone='faint'):
        lbl = getattr(self, '_conn_live_lbl', None)
        try:
            if lbl is None or not lbl.winfo_exists():
                return
            pal = self.pal
            col = {'ok': pal['chip_green_text'], 'err': pal['danger_text'],
                   'warn': pal['amber_text'], 'faint': pal['text_faint']}.get(tone, pal['text_faint'])
            lbl.configure(text=text, text_color=col)
        except Exception:
            pass

    def _reset_conn_live(self):
        """Inputs changed: the last probe result no longer describes this endpoint."""
        if self._conn_live_running:
            self._conn_live_token += 1
            self._conn_live_running = False
        self._conn_live_sig = None
        self._conn_live_res = None
        self._set_status_dot(self._conn_live_btn, 'idle')
        self._set_conn_live_text('', 'faint')

    def _apply_conn_live(self, live, detail, secs=None):
        """Paint the refresh circle: green when the endpoint answered, red when offline."""
        try:
            if live:
                self._set_status_dot(self._conn_live_btn, 'ok')
                note = 'Endpoint live'
                if detail:
                    note += f' · {detail}'
                if isinstance(secs, (int, float)):
                    note += f' · {secs:.2f}s'
                self._set_conn_live_text(note, 'ok')
            else:
                self._set_status_dot(self._conn_live_btn, 'bad')
                self._set_conn_live_text(f'Offline · {detail}' if detail else 'Offline', 'err')
        except Exception:
            pass

    def _check_connector_live(self, auto=False):
        """Probe GET /v1/models on the configured endpoint. Any HTTP reply means live."""
        btn = getattr(self, '_conn_live_btn', None)
        try:
            if btn is None or not btn.winfo_exists():
                return
        except Exception:
            return
        if self.connector_mode_var.get() != 'custom' or self._conn_live_running:
            return
        ok, norm, err = _validate_connector_url(self.connector_url_var.get())
        if not ok:
            self._conn_live_token += 1
            self._conn_live_running = False
            self._conn_live_sig = None
            self._conn_live_res = None
            self._set_status_dot(btn, 'idle')
            self._set_conn_live_text(err or 'Enter an endpoint URL', 'warn')
            return
        sig = self._conn_live_signature()
        if auto and sig == self._conn_live_sig and self._conn_live_res is not None:
            # Same endpoint as the last probe: repaint it instead of probing again.
            live, detail, secs = self._conn_live_res
            self._apply_conn_live(live, detail, secs)
            return
        key = self.connector_api_key_var.get().strip()
        self._conn_live_running = True
        self._conn_live_sig = sig
        self._conn_live_token = getattr(self, '_conn_live_token', 0) + 1
        token = self._conn_live_token
        self._set_status_dot(btn, 'checking')
        self._set_conn_live_text('Checking endpoint…', 'faint')

        def work():
            try:
                res = conn_models_probe(norm, key, timeout=6.0)
            except Exception as e:
                res = (False, str(e), 0.0)
            try:
                self.app.root.after(0, lambda: self._finish_conn_live(token, sig, res))
            except Exception:
                pass

        threading.Thread(target=work, daemon=True).start()

    def _finish_conn_live(self, token, sig, res):
        if token != getattr(self, '_conn_live_token', 0):
            return
        self._conn_live_running = False
        try:
            live, detail, secs = res
        except Exception:
            live, detail, secs = False, 'Unexpected result', 0.0
        self._conn_live_sig = sig
        self._conn_live_res = (live, detail, secs)
        self._apply_conn_live(live, detail, secs)

    def _refresh_connector_dyn(self):
        pal = self.pal
        kind = self.connector_kind_var.get()
        if kind not in CONNECTOR_KINDS:
            kind = 'local'
        url = self.connector_url_var.get().strip()
        model = self.connector_model_var.get().strip()
        key = self.connector_api_key_var.get().strip()
        ok, norm, err = _validate_connector_url(url)
        # Changing any request input invalidates a shown/running connection test.
        if self._conn_test_sig is not None and self._conn_signature() != self._conn_test_sig:
            self._reset_conn_test(True)
        # The live circle describes one specific endpoint: stale results are dropped.
        live_sig = self._conn_live_signature()
        if self._conn_live_sig is not None and self._conn_live_sig != live_sig:
            self._reset_conn_live()
        if self._conn_url_entry is not None and self._conn_url_entry.winfo_exists():
            try:
                ph = ('http://localhost:8000  (path added automatically)' if kind == 'local'
                      else 'https://api.openai.com/v1/audio/transcriptions')
                self._conn_url_entry.configure(placeholder_text=ph)
            except Exception:
                pass
        if getattr(self, '_conn_url_hint', None) is not None and self._conn_url_hint.winfo_exists():
            if kind == 'local':
                hint = ('Host and port are enough — /v1/audio/transcriptions is added automatically. '
                        'Loopback and LAN servers bypass the system proxy.')
            else:
                hint = ('Use the full endpoint URL of your provider. The audio clip is uploaded to this '
                        'host and your API key is sent as a Bearer token.')
            self._conn_url_hint.configure(text=hint)
        cfg = self.app.cfg
        saved_ok = _connector_ready(cfg)
        saved_same = bool(
            saved_ok and ok
            and _connector_kind(cfg) == kind
            and str(_cfg_get(cfg, 'connector_url', '')).strip() == norm
            and str(_cfg_get(cfg, 'connector_model', '') or '').strip() == model
            and str(_cfg_get(cfg, 'connector_api_key', '') or '').strip() == key
            and bool(_cfg_get(cfg, 'connector_live', True)) == bool(self.connector_live_var.get())
            and str(_cfg_get(cfg, 'lang', 'en')) == self.lang_var.get())
        if not ok:
            self._style_chip(self._conn_status, 'Not configured', pal['amber_bg'], pal['amber_text'],
                             pal['amber_border'])
            note = err or 'Enter an endpoint URL'
        elif saved_same:
            self._style_chip(self._conn_status, 'Active', pal['chip_green_bg'], pal['chip_green_text'],
                             pal['chip_green_border'])
            note = (f'{_connector_host(norm) or "endpoint"} · live streaming '
                    f'{"on" if self.connector_live_var.get() else "off"} · next recording uses it')
        else:
            self._style_chip(self._conn_status, 'Ready to save', pal['chip_bg'], pal['chip_text'],
                             pal['chip_border'])
            note = f'{_connector_host(norm) or "endpoint"} · applies when you save'
        if self._conn_note is not None and self._conn_note.winfo_exists():
            self._conn_note.configure(text=note)
        # When the custom card is open with a usable URL, keep the circle honest:
        # probe once per endpoint automatically (debounced while typing), and repaint
        # cached results when nothing changed.
        live_btn = getattr(self, '_conn_live_btn', None)
        if live_btn is not None and live_btn.winfo_exists():
            if self.connector_mode_var.get() == 'custom' and ok:
                job = getattr(self, '_conn_probe_job', None)
                if job is not None:
                    try:
                        if self.win.winfo_exists():
                            self.win.after_cancel(job)
                    except Exception:
                        pass
                self._conn_probe_job = self.win.after(700, lambda: self._check_connector_live(auto=True))
            elif self._conn_live_sig is not None or self._conn_live_running:
                self._reset_conn_live()

    def _refresh_privacy(self):
        mode = self.connector_mode_var.get()
        kind = self.connector_kind_var.get()
        url = self.connector_url_var.get()
        title, short, lead, body, pkind = _privacy_summary(mode, kind, url)
        for lbl, txt in ((self._privacy_title_lbl, title), (self._privacy_body_lbl, short)):
            try:
                if lbl is not None and lbl.winfo_exists():
                    lbl.configure(text=txt)
            except Exception:
                pass
        self._restyle_callout(self._privacy_box, lead, body, pkind)

    def _refresh_transcription_dyn(self):
        if self._meta_lang is None or not self._meta_lang.winfo_exists():
            return
        pal = self.pal
        model = self.model_var.get()
        custom = self.connector_mode_var.get() == 'custom'
        # source + endpoint-type segmented controls
        for val, btn in self._src_btns.items():
            self._style_seg(btn, val == ('custom' if custom else 'builtin'))
        kind = self.connector_kind_var.get()
        for val, btn in self._conn_kind_btns.items():
            self._style_seg(btn, val == kind)
        # swap the built-in model block for the custom connector block
        try:
            if custom:
                if self._builtin_field.winfo_manager():
                    self._builtin_field.pack_forget()
                if not self._conn_field.winfo_manager():
                    self._conn_field.pack(fill='x', before=self._lang_field)
            else:
                if self._conn_field.winfo_manager():
                    self._conn_field.pack_forget()
                if not self._builtin_field.winfo_manager():
                    self._builtin_field.pack(fill='x', before=self._lang_field)
        except Exception:
            pass
        # A custom connector handles any language, like a multilingual model.
        multi = True if custom else _model_is_multilingual(model)
        model_multi = _model_is_multilingual(model)
        info = MODEL_INFO.get(model, {'size': '—', 'speed': '—',
                                      'lang': 'Multilingual' if model_multi else 'English only',
                                      'multi': model_multi})
        if model_multi:
            self._style_chip(self._meta_lang, info['lang'], pal['chip_teal_bg'], pal['chip_teal_text'],
                             pal['chip_teal_border'])
        else:
            self._style_chip(self._meta_lang, info['lang'], pal['chip_green_bg'], pal['chip_green_text'],
                             pal['chip_green_border'])
        self._style_chip(self._meta_size, info['size'], pal['chip_bg'], pal['chip_text'], pal['chip_border'])
        self._style_chip(self._meta_speed, info['speed'], pal['chip_bg'], pal['chip_text'], pal['chip_border'])
        try:
            self._refresh_model_status(model, info)
        except Exception:
            pass
        if custom:
            try:
                self._refresh_connector_dyn()
            except Exception:
                pass
        lang = self.lang_var.get()
        # Language tiles exist only for multilingual models / custom connectors;
        # English-only models get a single fixed English pill and a hint instead.
        self._toggle_packed(self._lang_seg, multi)
        self._toggle_packed(self._lang_single, not multi)
        if multi:
            for val, btn in self._lang_btns.items():
                on = (val == lang)
                btn.configure(fg_color=pal['seg_active_bg'] if on else 'transparent',
                              text_color=pal['seg_active_text'] if on else pal['seg_text'],
                              border_width=1 if on else 0,
                              border_color=pal['seg_active_border'] if on else pal['seg_active_bg'])
        lead = body = ''
        if custom:
            if lang == 'auto':
                lead = 'Auto-detect is on.'
                body = ('The endpoint guesses the language from your first words. Pick English or हिन्दी '
                        'to send a fixed language hint — some servers need one.')
        else:
            shruti = _model_is_shruti(model)
            if not multi:
                lead = 'English-only model.'
                body = ('Language is locked to English. Pick a multilingual model to dictate in हिन्दी '
                        'or let Whisper auto-detect. Small, medium or large-v3 are the most accurate for हिन्दी.')
            elif shruti and lang == 'hi':
                lead = 'Shruti is set to हिन्दी.'
                body = ('Hindi words come out in Devanagari and English words stay in English — good for Hinglish. '
                        'Shruti is built for हिन्दी, but may miss uncommon names and technical terms.')
            elif shruti and lang == 'en':
                lead = 'Shruti is set to English.'
                body = ('Shruti keeps English words in English, but it is tuned for हिन्दी and Hinglish. '
                        'Whisper small or medium is more accurate for pure English.')
            elif shruti:
                lead = 'Auto-detect is on.'
                body = ('Shruti guesses between हिन्दी and English from your first words — Hinglish works too. '
                        'Pick English or हिन्दी to lock it for steadier results.')
            elif lang == 'hi' and model in ('tiny', 'base'):
                lead = f'{model} is fast, but often mishears हिन्दी.'
                body = ('Pick small, medium or large-v3 for much better Hindi accuracy. '
                        'Keep हिन्दी selected so Whisper does not have to guess.')
            elif lang == 'auto':
                lead = 'Auto-detect is on.'
                body = ('Whisper guesses the language from your first words. Pick English or हिन्दी to '
                        'lock it — fixed languages are faster and steadier.')
        if self._lang_box is not None and self._lang_box.winfo_exists():
            if lead:
                try:
                    self._lang_box._lead_lbl.configure(text=lead)
                    self._lang_box._body_lbl.configure(text=body)
                except Exception:
                    pass
            self._toggle_packed(self._lang_box, bool(lead), fill='x', pady=(12, 0))
            if not lead:
                # The hint frame keeps the callout's height after pack_forget;
                # collapse it so the card does not keep a blank band.
                try:
                    self._lang_holder.configure(height=1)
                except Exception:
                    pass
        try:
            self._refresh_privacy()
        except Exception:
            pass

    # ------------------------------------------------------------ INPUT panel
    def _panel_input(self, parent):
        pal = self.pal
        self._panel_header(parent, 'Input', 'Hotkey & microphone',
                           'Choose how you summon ZeroKeys and which microphone listens for your voice.')
        card = self._card(parent)
        f = self._field(card, 'Dictation hotkey',
                        'Press once to start recording, press again to stop and transcribe.')
        choices = list(HOTKEY_PRESETS.keys())
        cur = self.hotkey_var.get()
        if cur not in choices:
            choices.append(cur)
        self._combo(f, self.hotkey_var, choices).pack(anchor='w', padx=18, pady=(11, 14))
        self._keycap_canvas = _KeycapStrip(card, self, self.S, pal, self.theme)
        self._keycap_canvas.pack(fill='x')
        # ---- microphone card ------------------------------------------------
        card2 = self._card(parent)
        f2 = self._field(card2, 'Microphone',
                         'Used for new recordings. Leave on system default unless you use a dedicated mic.')
        ctl = ctk.CTkFrame(f2, fg_color='transparent')
        ctl.pack(anchor='w', padx=18, pady=(11, 16))
        self._combo(ctl, self.mic_var, self._devices, width=300).pack(side='left')
        level = ctk.CTkFrame(ctl, fg_color='transparent')
        level.pack(side='left', padx=(14, 0))
        self._meter_canvas = tk.Canvas(level, width=self._px(88), height=self._px(20), bg=pal['card_bg'],
                                       highlightthickness=0, bd=0)
        self._meter_canvas.pack(side='left')
        ctk.CTkLabel(level, text='Input level', font=_ctk_font(11), text_color=pal['text_faint'],
                     height=0).pack(side='left', padx=(8, 0))
        self._draw_meter(0.0)
        self._callout(parent, 'Prefer clicking?',
                      'You can also start and stop dictation from the tray icon menu or by clicking the mic button on the overlay.')

    # ----------------------------------------------------------- POLISH panel
    def _panel_polish(self, parent):
        pal = self.pal
        self._panel_header(parent, 'AI Polish', 'Make it read well',
                           'A local LLM removes filler words, fixes punctuation and smooths sentences before text reaches your cursor.')
        card = self._card(parent)
        self._row(card, 'sparkle', 'Enable AI polish',
                  'When off, ZeroKeys only applies lightweight rule-based cleanup.',
                  control=lambda r: self._make_toggle(r, self.polish_var),
                  chip=('Recommended', 'green'), wrap=380)
        self._polish_body = ctk.CTkFrame(parent, fg_color='transparent')
        self._polish_body.pack(fill='x')
        self._render_polish_body()
        self._callout(parent, 'Private by design.',
                      'Polishing runs entirely on this PC — nothing is uploaded.', pady=(12, 0))

    def _render_polish_body(self):
        host = self._polish_body
        if host is None or not host.winfo_exists():
            return
        for w in list(host.winfo_children()):
            w.destroy()
        pal = self.pal
        on = bool(self.polish_var.get())
        mode = self.pmode_var.get()
        if mode not in ('auto', 'ollama', 'bundled', 'off'):
            mode = 'auto'
        model = self.pmodel_var.get()
        coerced = False
        if mode == 'bundled' and model not in GGUF_MODELS:
            self._loading = True
            try:
                self.pmodel_var.set('phi3:mini')
            finally:
                self._loading = False
            model = 'phi3:mini'
            coerced = True
        if coerced:
            self._dirty = (self._snapshot() != self._baseline)
            self._update_note()

        def fade(c, t=0.58):
            return _mix(c, pal['win_bg'], t) if not on else c

        def group(title, hint):
            row = ctk.CTkFrame(host, fg_color='transparent')
            row.pack(fill='x', padx=2, pady=(12, 7))
            self._lbl(row, title, 12.5, fade(pal['text_2'], 0.45), True).pack(side='left')
            self._lbl(row, hint, 11.5, fade(pal['text_faint'], 0.45)).pack(side='right')

        # ---- engine grid ----------------------------------------------------
        group('Engine', 'How the model runs')
        grid = ctk.CTkFrame(host, fg_color='transparent')
        grid.pack(fill='x')
        grid.grid_columnconfigure(0, weight=1, uniform='m')
        grid.grid_columnconfigure(1, weight=1, uniform='m')
        for idx, (key, name, desc, icon) in enumerate(POLISH_ENGINES):
            sel = (key == mode)
            bg = pal['mode_sel_bg'] if sel else pal['mode_bg']
            bd = pal['mode_sel_border'] if sel else pal['mode_border']
            if not on:
                bg, bd = fade(bg), fade(bd)
            card = ctk.CTkFrame(grid, fg_color=bg, border_color=bd, border_width=1, corner_radius=12)
            card.grid(row=idx // 2, column=idx % 2, sticky='nsew',
                      padx=(0, 5) if idx % 2 == 0 else (5, 0), pady=5)
            card.grid_columnconfigure(1, weight=1)
            ibg = pal['mode_icon_sel_bg'] if sel else pal['mode_icon_bg']
            ibd = pal['mode_icon_sel_border'] if sel else pal['mode_icon_border']
            ifg = pal['mode_icon_sel_fg'] if sel else pal['mode_icon_fg']
            if not on:
                ibg, ibd, ifg = fade(ibg), fade(ibd), fade(ifg, 0.4)
            box = ctk.CTkFrame(card, width=28, height=28, corner_radius=8, fg_color=ibg, border_width=1,
                               border_color=ibd)
            box.grid(row=0, column=0, sticky='w', padx=(12, 9), pady=(11, 0))
            box.grid_propagate(False)
            ctk.CTkLabel(box, text='', image=self._icon(icon, ifg, 15, 1.9), width=28, height=28).place(
                relx=0.5, rely=0.5, anchor='center')
            nf = ctk.CTkFrame(card, fg_color='transparent')
            nf.grid(row=0, column=1, sticky='w', pady=(11, 0))
            self._lbl(nf, name, 13, fade(pal['text'], 0.45), True).pack(side='left')
            if key == 'auto':
                self._chip(nf, 'Recommended', fade(pal['chip_green_bg']), fade(pal['chip_green_text']),
                           fade(pal['chip_green_border']), px=9, pad=6, h=18, radius=9).pack(side='left', padx=(7, 0))
            rimg = self._radio_ctk(sel, on, 16)
            ctk.CTkLabel(card, text='', image=rimg, width=16, height=16).grid(
                row=0, column=2, sticky='e', padx=(6, 12), pady=(11, 0))
            self._lbl(card, desc, 11.5, fade(pal['text_muted']), wrap=250).grid(
                row=1, column=0, columnspan=3, sticky='nw', padx=12, pady=(6, 11))
            if on:
                self._bind_click(card, lambda k=key: self._pick_mode(k))
                if not sel:
                    self._bind_hover(card, bg, bd, pal['mode_hover_bg'], pal['mode_hover_border'])

        # ---- model grid -----------------------------------------------------
        group('Model', 'All local · downloaded on first use')
        mgrid = ctk.CTkFrame(host, fg_color='transparent')
        mgrid.pack(fill='x')
        mgrid.grid_columnconfigure(0, weight=1, uniform='g')
        mgrid.grid_columnconfigure(1, weight=1, uniform='g')
        grid_dim = (not on) or (mode == 'off')
        for idx, (mkey, minfo) in enumerate(POLISH_MODEL_INFO.items()):
            sel = (mkey == model)
            disabled = (mode == 'bundled' and mkey not in GGUF_MODELS)
            inert = grid_dim or disabled
            if sel and not grid_dim:
                bg, bd = pal['choice_sel_bg'], pal['choice_sel_border']
            else:
                bg, bd = pal['mode_bg'], pal['mode_border']
                if grid_dim:
                    bg, bd = fade(bg), fade(bd)
                elif disabled:
                    bg, bd = fade(bg, 0.6), fade(bd, 0.65)
            card = ctk.CTkFrame(mgrid, fg_color=bg, border_color=bd, border_width=1, corner_radius=11)
            card.grid(row=idx // 2, column=idx % 2, sticky='nsew',
                      padx=(0, 5) if idx % 2 == 0 else (5, 0), pady=5)
            card.grid_columnconfigure(1, weight=1)
            rimg = self._radio_ctk(sel and not grid_dim, not inert, 15)
            ctk.CTkLabel(card, text='', image=rimg, width=15, height=15).grid(
                row=0, column=0, rowspan=2, padx=(11, 9), pady=11)
            self._lbl(card, minfo['name'], 12.5, fade(pal['text'], 0.55) if inert else pal['text'], True).grid(
                row=0, column=1, sticky='w', pady=(9, 0))
            self._lbl(card, minfo['sub'], 11, fade(pal['text_muted'], 0.5) if inert else pal['text_muted']).grid(
                row=1, column=1, sticky='w', pady=(1, 9))
            if sel and not grid_dim:
                tbg, tbd, tfg = pal['tag_sel_bg'], pal['tag_sel_border'], pal['tag_sel_text']
            else:
                tbg, tbd, tfg = pal['tag_bg'], pal['tag_border'], pal['tag_text']
            if inert:
                tbg, tbd, tfg = fade(tbg, 0.5), fade(tbd, 0.5), fade(tfg, 0.45)
            self._chip(card, minfo['tag'].upper(), tbg, tfg, tbd, px=9, pad=6, h=19, radius=6).grid(
                row=0, column=2, rowspan=2, padx=(6, 10), pady=11)
            if not inert:
                self._bind_click(card, lambda k=mkey: self._pick_model(k))
                if not sel:
                    self._bind_hover(card, bg, bd, pal['mode_hover_bg'], pal['mode_hover_border'])
        # ---- model availability ------------------------------------------------
        # Same validation the Transcription tab shows for speech models: is the
        # polish model already on this PC, is Ollama reachable, does the GGUF file exist.
        srow = ctk.CTkFrame(host, fg_color='transparent')
        srow.pack(fill='x', padx=2, pady=(12, 0))
        self._pl_status_row = srow
        self._pl_refresh = self._status_button(srow, self._refresh_polish_check)
        self._pl_refresh.pack(side='right', padx=(0, 7))
        self._lbl(srow, 'Check model', 11, 'text_faint').pack(side='right')
        self._pl_status = self._chip(srow, 'Checking…', pal['chip_bg'], pal['chip_text'],
                                     pal['chip_border'])
        self._pl_status.pack(side='left', padx=(0, 9))
        self._pl_status_note = self._lbl(srow, '', 11, 'text_faint', wrap=340)
        self._pl_status_note.pack(side='left')
        self._refresh_polish_model_status()
        self._lbl(host, POLISH_NOTES.get(mode, ''), 11.5, fade(pal['text_faint']), wrap=600).pack(
            fill='x', padx=2, pady=(8, 0))

    # ---- live status control: refresh ring + state dot -------------------------
    def _status_ring_image(self, kind, size=15):
        """Refresh ring with a state dot inside: idle / checking / ok / bad / warn."""
        pal = self.pal
        size = max(10, int(size))
        cache = getattr(self, '_ring_cache', None)
        if cache is None:
            cache = self._ring_cache = {}
        key = (kind, size, self.theme)
        img = cache.get(key)
        if img is not None:
            return img
        col = {'idle': pal['radio_border'], 'checking': pal['text_faint'],
               'ok': pal['chip_green_text'], 'bad': pal['danger_text'],
               'warn': pal['amber_text']}.get(kind, pal['radio_border'])
        ring = _mix(pal['text_muted'], pal['mode_icon_bg'], 0.30 if kind == 'idle' else 0.05)
        S = size * 4
        art = Image.new('RGBA', (S, S), (0, 0, 0, 0))
        d = ImageDraw.Draw(art)
        cx = cy = (S - 1) / 2.0
        lw = max(2, int(round(1.5 * 4 * (size / 15.0))))
        r = cx - lw / 2.0 - 1.5
        # open arc with a gap at the top-right, drawn as a smooth polyline
        pts = []
        a = 55.0
        while a <= 330.0:
            th = math.radians(a)
            pts.append((cx + r * math.cos(th), cy - r * math.sin(th)))
            a += 6.0
        d.line(pts, fill=ring, width=lw, joint='curve')
        # arrowhead at the open end, pointing along the refresh direction
        th = math.radians(55.0)
        tip = (cx + r * math.cos(th), cy - r * math.sin(th))
        tang = (-math.sin(th), -math.cos(th))          # clockwise travel, screen coords
        norm = (-tang[1], tang[0])
        ln, wn = 3.2 * (size / 15.0) * 4, 2.1 * (size / 15.0) * 4
        tail = (tip[0] - tang[0] * ln, tip[1] - tang[1] * ln)
        d.line([tail, tip], fill=ring, width=lw, joint='curve')
        d.line([(tail[0] + norm[0] * wn, tail[1] + norm[1] * wn), tip,
                (tail[0] - norm[0] * wn, tail[1] - norm[1] * wn)], fill=ring, width=lw, joint='curve')
        dr = S * 0.155
        d.ellipse([cx - dr, cy - dr, cx + dr, cy + dr], fill=col)
        art = art.resize((size * 2, size * 2), Image.LANCZOS)
        img = ctk.CTkImage(light_image=art, dark_image=art, size=(size, size))
        cache[key] = img
        self._imgs_keep.append(img)
        return img

    def _status_button(self, parent, command, size=27):
        """Little refresh circle that shows whether a model or endpoint is live."""
        pal = self.pal
        size = max(20, int(size))
        box = ctk.CTkButton(parent, text='', width=size, height=size, corner_radius=size // 2,
                            fg_color=pal['mode_icon_bg'], hover_color=pal['mode_hover_bg'],
                            border_color=pal['mode_icon_border'], border_width=1,
                            command=command)
        box._dot_state = 'idle'
        box._ring_size = max(10, size - 12)
        box.configure(image=self._status_ring_image('idle', box._ring_size))
        return box

    def _set_status_dot(self, box, kind):
        """Repaint a status button's ring and inner dot for the current state."""
        if box is None:
            return
        try:
            if not box.winfo_exists() or getattr(box, '_dot_state', None) == kind:
                return
            box._dot_state = kind
            box.configure(image=self._status_ring_image(kind, getattr(box, '_ring_size', 15)))
        except Exception:
            pass

    def _polish_check_signature(self):
        return (bool(self.polish_var.get()), self.pmode_var.get(), self.pmodel_var.get())

    def _refresh_polish_check(self):
        """Re-run the availability check now (also used by the refresh ring)."""
        self._pl_check_sig = None
        self._refresh_polish_model_status(force=True)

    def _refresh_polish_model_status(self, force=False):
        """Validate the selected polish model: downloaded / not downloaded / reachable."""
        row = getattr(self, '_pl_status_row', None)
        if row is None or not row.winfo_exists():
            return
        pal = self.pal
        mode = self.pmode_var.get()
        model = self.pmodel_var.get()
        if mode not in ('auto', 'ollama', 'bundled', 'off'):
            mode = 'auto'
        if mode == 'off' or not bool(self.polish_var.get()):
            if row.winfo_manager():
                row.pack_forget()
            return
        if not row.winfo_manager():
            row.pack(fill='x', padx=2, pady=(12, 0))
        sig = self._polish_check_signature()
        polisher = getattr(self.app, 'polisher', None)
        if (not force and getattr(self, '_pl_check_sig', None) == sig
                and getattr(self, '_pl_check_state', None) is not None):
            # Inputs unchanged: reuse the last result instead of shelling out again.
            chip, note, dot, busy = self._pl_check_state
            self._apply_polish_status(chip, note, dot, busy)
            return
        self._pl_check_sig = sig
        token = getattr(self, '_pl_check_token', 0) + 1
        self._pl_check_token = token
        self._apply_polish_status('Checking…', 'Checking this model on your PC', 'checking', False)

        def work():
            try:
                fn = getattr(polisher, 'validate_polish_model', None)
                state = fn(mode, model) if callable(fn) else _polish_model_state(mode, model, polisher)
            except Exception:
                state = _polish_model_state(mode, model)
            try:
                self.app.root.after(0, lambda: self._finish_polish_check(token, sig, state))
            except Exception:
                pass

        threading.Thread(target=work, daemon=True).start()

    def _finish_polish_check(self, token, sig, state):
        if token != getattr(self, '_pl_check_token', 0):
            return
        self._pl_check_sig = sig
        self._pl_check_state = state
        chip, note, dot, busy = state
        self._apply_polish_status(chip, note, dot, busy)
        if busy:
            # A pull/download is in flight: keep the chip live until it settles.
            def repoll():
                self._pl_check_job = None
                try:
                    if self.win.winfo_exists():
                        self._refresh_polish_model_status(force=True)
                except Exception:
                    pass

            try:
                if self.win.winfo_exists():
                    self._pl_check_job = self.win.after(1500, repoll)
            except Exception:
                pass

    def _apply_polish_status(self, chip, note, dot, busy):
        try:
            pal = self.pal
            if dot == 'ok':
                bg, fg, bd = pal['chip_green_bg'], pal['chip_green_text'], pal['chip_green_border']
            elif dot == 'bad':
                bg, fg, bd = pal['danger_bg'], pal['danger_text'], pal['danger_border']
            elif dot == 'warn':
                bg, fg, bd = pal['amber_bg'], pal['amber_text'], pal['amber_border']
            else:
                bg, fg, bd = pal['chip_bg'], pal['chip_text'], pal['chip_border']
            self._style_chip(self._pl_status, chip, bg, fg, bd)
            if self._pl_status_note is not None and self._pl_status_note.winfo_exists():
                self._pl_status_note.configure(text=note)
            self._set_status_dot(self._pl_refresh, 'checking' if busy else dot)
        except Exception:
            pass

    def _pick_mode(self, key):
        if not bool(self.polish_var.get()):
            return
        if key == 'bundled' and self.pmodel_var.get() == 'gemma2:2b':
            self._loading = True
            try:
                self.pmodel_var.set('phi3:mini')
            finally:
                self._loading = False
        self.pmode_var.set(key)

    def _pick_model(self, key):
        if not bool(self.polish_var.get()):
            return
        mode = self.pmode_var.get()
        if mode == 'off':
            return
        if mode == 'bundled' and key not in GGUF_MODELS:
            return
        self.pmodel_var.set(key)

    def _radio_ctk(self, selected, enabled=True, size=16):
        pal = self.pal
        px = int(size * 2)
        ss = 4
        S = px * ss
        img = Image.new('RGBA', (S, S), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        if selected and enabled:
            border = pal['accent']
        elif enabled:
            border = pal['radio_border']
        else:
            border = _mix(pal['radio_border'], pal['win_bg'], 0.55)
        w = max(2, int(round(S * (1.55 / float(size)))))
        m = w / 2.0 + ss / 2.0
        d.ellipse([m, m, S - 1 - m, S - 1 - m], outline=border, width=w)
        if selected and enabled:
            dot_r = S * 0.25
            c = (S - 1) / 2.0
            d.ellipse([c - dot_r, c - dot_r, c + dot_r, c + dot_r], fill=pal['accent'])
        pil = img.resize((px, px), Image.LANCZOS)
        cimg = ctk.CTkImage(light_image=pil, dark_image=pil, size=(int(size), int(size)))
        self._imgs_keep.append(cimg)
        return cimg

    # ------------------------------------------------------------ ABOUT panel
    def _panel_about(self, parent):
        pal = self.pal
        self._panel_header(parent, 'About', 'ZeroKeys',
                           "Offline voice dictation for Windows. Don't type — just speak.")
        # hero card
        hero = ctk.CTkFrame(parent, fg_color=pal['hero_bg'], border_color=pal['hero_border'],
                            border_width=1, corner_radius=16)
        hero.pack(fill='x', pady=(0, 16))
        hero.grid_columnconfigure(1, weight=1)
        mark_pil = _brand_mark(self.theme, 192)
        self._imgs_keep.append(mark_pil)
        mark_img = ctk.CTkImage(light_image=mark_pil, dark_image=mark_pil, size=(48, 48))
        self._imgs_keep.append(mark_img)
        ctk.CTkLabel(hero, text='', image=mark_img, width=48, height=48).grid(
            row=0, column=0, sticky='w', padx=(18, 14), pady=18)
        tf = ctk.CTkFrame(hero, fg_color='transparent')
        tf.grid(row=0, column=1, sticky='ew', pady=18)
        nf = ctk.CTkFrame(tf, fg_color='transparent')
        nf.pack(fill='x')
        self._lbl(nf, 'ZeroKeys', 19, 'text', True).pack(side='left')
        self._chip(nf, f'v{APP_VERSION}', pal['chip_green_bg'], pal['chip_green_text'],
                   pal['chip_green_border'], px=10.5, pad=8, h=21).pack(side='left', padx=(9, 0))
        self._lbl(tf, 'Press a hotkey, speak naturally, and your words appear at the cursor — in any app.',
                  12.5, 'text_muted', wrap=260).pack(fill='x', pady=(4, 0))
        links = ctk.CTkFrame(hero, fg_color='transparent')
        links.grid(row=0, column=2, sticky='e', padx=(8, 18), pady=18)
        for i, (text, url, w) in enumerate((('zerokeys.in ↗', WEBSITE_URL, 100), ('GitHub ↗', GITHUB_URL, 80))):
            ctk.CTkButton(links, text=text, width=w, height=32, corner_radius=9, border_width=1,
                          fg_color=pal['btn_ghost_bg'], hover_color=pal['btn_ghost_hover'],
                          border_color=pal['btn_ghost_border'], text_color=pal['btn_ghost_text'],
                          font=_ctk_font(12), command=lambda u=url: self._open_url(u)).pack(
                side='left', padx=(0, 8) if i == 0 else (0, 0))
        # local data card
        card = self._card(parent)
        head = ctk.CTkFrame(card, fg_color='transparent')
        head.pack(fill='x', padx=18, pady=(10, 10))
        self._lbl(head, 'LOCAL DATA', 10.5, 'text_faint', True).pack(side='left')
        ctk.CTkButton(head, text='Open folder', command=self._open_folder, width=86, height=26,
                      corner_radius=8, border_width=1, fg_color=pal['btn_ghost_bg'],
                      hover_color=pal['btn_ghost_hover'], border_color=pal['btn_ghost_border'],
                      text_color=pal['btn_ghost_text'], font=_ctk_font(11.5)).pack(side='right')
        self._lbl(head, '~\\.dictation', 11, pal['file_code'], mono=True).pack(side='right', padx=(0, 10))
        tk.Frame(card, bg=pal['line_soft'], height=1).pack(fill='x')
        files = [('Preferences', 'config.json', 'Hotkey, model, polish and overlay position'),
                 ('Learned words', 'dict.json', 'Vocabulary collected from your dictations'),
                 ('Polish models', 'models/', 'Downloaded GGUF models for local LLM polishing')]
        for i, (nm, code, desc) in enumerate(files):
            if i:
                tk.Frame(card, bg=pal['line_soft'], height=1).pack(fill='x')
            r = ctk.CTkFrame(card, fg_color='transparent')
            r.pack(fill='x', padx=18, pady=11)
            self._lbl(r, nm, 12, 'text_2', True, width=100).grid(row=0, column=0, sticky='w')
            self._lbl(r, code, 11, pal['file_code'], mono=True, width=86).grid(row=0, column=1, sticky='w', padx=(0, 10))
            self._lbl(r, desc, 11.5, 'text_muted', wrap=250).grid(row=0, column=2, sticky='w')
        # danger card
        dcard = ctk.CTkFrame(parent, fg_color=pal['danger_card_bg'], border_color=pal['danger_card_border'],
                             border_width=1, corner_radius=14)
        dcard.pack(fill='x', pady=(0, 4))
        self._row(dcard, 'trash', 'Uninstall ZeroKeys',
                  'Deletes settings, learned words, downloaded models and the startup entry. Installed files are removed from Windows.',
                  control=lambda r: ctk.CTkButton(r, text='Uninstall…', command=self.app.uninstall, width=96,
                                                  height=36, corner_radius=10, border_width=1,
                                                  fg_color=pal['btn_danger_bg'], hover_color=pal['btn_danger_hover'],
                                                  border_color=pal['btn_danger_border'],
                                                  text_color=pal['btn_danger_text'],
                                                  font=_ctk_font(12.5, bold=True)),
                  danger=True, wrap=360)

    def _open_url(self, url):
        try:
            webbrowser.open(url)
        except Exception:
            pass

    def _open_folder(self):
        try:
            os.startfile(str(CFG))
        except Exception:
            pass

    # ------------------------------------------------------- dynamic refresh
    def _hotkey_keys(self):
        name = self.hotkey_var.get() or ''
        parts = [p.strip() for p in name.split('+') if p.strip()]
        if name.startswith('Custom'):
            return ['Custom']
        return parts or ['Alt', 'X']

    def _refresh_keycaps(self):
        if self._keycap_canvas is not None:
            try:
                self._keycap_canvas.refresh()
            except Exception:
                pass

    def _walk(self, widget):
        yield widget
        try:
            kids = widget.winfo_children()
        except Exception:
            kids = []
        for k in kids:
            for sub in self._walk(k):
                yield sub

    def _bind_click(self, widget, callback):
        def on_click(e):
            try:
                callback()
            except Exception:
                pass
            return 'break'
        for w in self._walk(widget):
            w.bind('<Button-1>', on_click, add='+')
            try:
                w.configure(cursor='hand2')
            except Exception:
                pass

    def _bind_hover(self, widget, normal_bg, normal_bd, hover_bg, hover_bd):
        def inside(e):
            try:
                w = widget.winfo_containing(e.x_root, e.y_root)
            except Exception:
                return False
            while w is not None:
                if w == widget:
                    return True
                w = getattr(w, 'master', None)
            return False

        def enter(e):
            try:
                widget.configure(fg_color=hover_bg, border_color=hover_bd)
            except Exception:
                pass

        def leave(e):
            if not inside(e):
                try:
                    widget.configure(fg_color=normal_bg, border_color=normal_bd)
                except Exception:
                    pass
        for w in self._walk(widget):
            w.bind('<Enter>', enter, add='+')
            w.bind('<Leave>', leave, add='+')

    def _px(self, v):
        return int(round(v * self.S))

    def _draw_meter(self, level):
        c = self._meter_canvas
        if c is None:
            return
        try:
            if not c.winfo_exists():
                return
            c.delete('all')
            pal, S = self.pal, self.S
            n = 16
            bw = self._px(3)
            gap = 2.5 * S
            h = self._px(20)
            cy = h / 2.0
            for i in range(n):
                m = 0.55 + 0.45 * abs(math.sin(i * 1.7 + 0.6))
                lv = max(0.08, min(1.0, level * m))
                half = max(1.8 * S, (0.12 + 0.88 * lv) * 8.5 * S)
                x = i * (bw + gap) + bw / 2.0
                col = _mix(pal['meter_a'], pal['meter_b'], i / float(n - 1))
                c.create_line(x, cy - half, x, cy + half, width=bw, fill=col, capstyle='round')
        except Exception:
            pass

    # ------------------------------------------------------------ live meter
    def pause_meter(self):
        """Stop sharing the mic while ZeroKeys records; the tick loop keeps running
        and reopens the level stream once recording ends."""
        st = self._meter_stream
        self._meter_stream = None
        if st is not None:
            try:
                st.stop()
            except Exception:
                pass
            try:
                st.close()
            except Exception:
                pass
        self._meter_amp = 0.0
        self._meter_level = 0.0
        # Reopen the stream on the first tick after recording ends, even if
        # the failure/retry back-off window has not elapsed yet.
        self._meter_resume = True

    def _sel_device_index(self):
        s = self.mic_var.get() or ''
        if not s or s.startswith('System default'):
            return None
        try:
            return int(s.split(':', 1)[0])
        except Exception:
            return None

    def _stop_meter(self):
        job = self._meter_after
        self._meter_after = None
        if job is not None:
            try:
                self.win.after_cancel(job)
            except Exception:
                pass
        st = self._meter_stream
        self._meter_stream = None
        if st is not None:
            try:
                st.stop()
            except Exception:
                pass
            try:
                st.close()
            except Exception:
                pass
        self._meter_amp = 0.0
        self._meter_level = 0.0
        self._meter_resume = False

    def _meter_cb(self, indata, frames, time_info, status):
        try:
            arr = np.asarray(indata, dtype=np.float32)
            self._meter_amp = float(np.sqrt(np.mean(arr * arr)))
        except Exception:
            pass

    def _start_meter(self):
        self._stop_meter()
        if self.active_tab != 'input':
            return
        self._meter_retry_at = 0.0
        self._ensure_meter_stream(force=True)
        self._meter_tick()

    def _ensure_meter_stream(self, force=False):
        if self._meter_stream is not None:
            return
        try:
            if getattr(self.app.rec, 'is_rec', False):
                return
        except Exception:
            pass
        now = time.monotonic()
        if not force and now < self._meter_retry_at:
            return
        self._meter_retry_at = now + 3.0
        try:
            st = sd.InputStream(samplerate=16000, channels=1, dtype='float32',
                                callback=self._meter_cb, device=self._sel_device_index(), blocksize=1024)
            st.start()
            self._meter_stream = st
        except Exception:
            self._meter_stream = None

    def _meter_tick(self):
        self._meter_after = None
        try:
            if not self.win.winfo_exists() or self.active_tab != 'input' or self._meter_canvas is None:
                return
        except Exception:
            return
        try:
            if getattr(self.app.rec, 'is_rec', False):
                if self._meter_stream is not None:
                    st = self._meter_stream
                    self._meter_stream = None
                    try:
                        st.stop()
                    except Exception:
                        pass
                    try:
                        st.close()
                    except Exception:
                        pass
                self._meter_amp = 0.0
                self._meter_level = 0.0
                self._meter_resume = True
            elif self._meter_stream is None:
                force = bool(self._meter_resume)
                self._meter_resume = False
                self._ensure_meter_stream(force=force)
            now = time.monotonic()
            if self._meter_stream is not None and self._meter_amp >= 0.004:
                target = max(0.12, min(1.0, (self._meter_amp * 14.0) ** 0.55))
                self._meter_level = self._meter_level * 0.55 + target * 0.45
                lvl = self._meter_level
            else:
                # No stream yet or a silent room: gentle idle animation.
                self._meter_level = 0.0
                lvl = 0.68 + 0.15 * math.sin(now * 3.1)
            self._draw_meter(lvl)
        except Exception:
            pass
        try:
            self._meter_after = self.win.after(55, self._meter_tick)
        except Exception:
            self._meter_after = None

    # ---------------------------------------------------------- note + button
    def _update_note(self):
        lbl = self._note_lbl
        if lbl is None:
            return
        try:
            if not lbl.winfo_exists():
                return
        except Exception:
            return
        pal = self.pal
        if self._saved_flash and not self._dirty:
            lbl.configure(text='Saved ✓', text_color=pal['accent_deep'])
        elif self._dirty:
            lbl.configure(text='Unsaved changes — save to apply.', text_color=pal['footer_note_dirty'])
        else:
            lbl.configure(text='Changes apply when you save. Model switches show progress on top.',
                          text_color=pal['footer_note'])

    def _flash_saved_btn(self):
        job = self._saved_job
        if job is not None:
            try:
                self.win.after_cancel(job)
            except Exception:
                pass
            self._saved_job = None
        self._saved_flash = True
        if self._save_btn is not None:
            try:
                self._save_btn.configure(text='Saved ✓', fg_color=self.pal['accent_deep'],
                                         hover_color=self.pal['accent_hover'])
            except Exception:
                pass
        try:
            self._saved_job = self.win.after(1500, self._reset_saved_btn)
        except Exception:
            self._saved_job = None

    def _reset_saved_btn(self):
        job = self._saved_job
        self._saved_job = None
        if job is not None:
            try:
                self.win.after_cancel(job)
            except Exception:
                pass
        self._saved_flash = False
        if self._save_btn is not None:
            try:
                if self._save_btn.winfo_exists():
                    self._save_btn.configure(text='Save changes', fg_color=self.pal['btn_primary_bg'],
                                             hover_color=self.pal['btn_primary_hover'])
            except Exception:
                pass
        self._update_note()

    # ------------------------------------------------------------------- save
    def _collect(self):
        cfg = self.app.cfg
        pmode = self.pmode_var.get()
        if pmode not in ('auto', 'ollama', 'bundled', 'off'):
            pmode = 'auto'
        pmodel = self.pmodel_var.get()
        if pmodel not in POLISH_MODEL_INFO:
            pmodel = 'phi3:mini'
        if pmode == 'bundled' and pmodel not in GGUF_MODELS:
            pmodel = 'phi3:mini'
        model = self.model_var.get()
        if model not in TRANSCRIPTION_MODELS:
            model = cfg['model']
        mode = self.connector_mode_var.get()
        if mode not in CONNECTOR_MODES:
            mode = 'builtin'
        kind = self.connector_kind_var.get()
        if kind not in CONNECTOR_KINDS:
            kind = 'local'
        conn_url = str(self.connector_url_var.get() or '').strip()
        if mode == 'custom':
            _ok, _norm, _err = _validate_connector_url(conn_url)
            if _ok:
                conn_url = _norm
        conn_model = str(self.connector_model_var.get() or '').strip()
        conn_key = str(self.connector_api_key_var.get() or '').strip()
        conn_live = bool(self.connector_live_var.get())
        conn_provider = self.connector_provider_var.get()
        if conn_provider not in CONNECTOR_PROVIDER_KEYS:
            conn_provider = 'custom'
        lang = self.lang_var.get()
        if lang not in ('en', 'hi', 'auto'):
            lang = 'en'
        if mode != 'custom' and not _model_is_multilingual(model):
            lang = 'en'
        hk = self.hotkey_var.get()
        if hk not in HOTKEY_PRESETS:
            hk = cfg.hotkey_name
        return {
            'model': model, 'lang': lang, 'pmode': pmode, 'pmodel': pmodel, 'hk': hk,
            'polish_enabled': bool(self.polish_var.get()),
            'auto_paste': bool(self.autopaste_var.get()),
            'ontop': bool(self.ontop_var.get()),
            'aggressive_clean': bool(self.agg_var.get()),
            'device': self._sel_device_index(),
            'autostart': bool(self.auto_var.get()),
            'connector_mode': mode, 'connector_kind': kind, 'connector_provider': conn_provider,
            'connector_url': conn_url,
            'connector_model': conn_model, 'connector_api_key': conn_key,
            'connector_live': conn_live,
        }

    def save(self):
        if not self.win.winfo_exists():
            return
        loader = getattr(self.app, 'model_loader', None)
        if loader is not None and getattr(loader, 'alive', False):
            self._show_toast('Speech model is still preparing — wait for it to finish', warn=True)
            return
        if self.connector_mode_var.get() == 'custom':
            ok, norm, err = _validate_connector_url(self.connector_url_var.get())
            if not ok:
                self._show_toast('Endpoint URL: ' + (err or 'invalid URL'), warn=True)
                self._set_conn_test_text(err or 'Enter a valid endpoint URL', 'err')
                return
            if norm != self.connector_url_var.get():
                was = self._loading
                self._loading = True
                try:
                    self.connector_url_var.set(norm)
                finally:
                    self._loading = was
        vals = self._collect()
        cfg = self.app.cfg
        trans = self.app.trans
        # speech-model switch takes priority (matches Transcription-tab behaviour)
        if vals['connector_mode'] == 'custom':
            # No local model download/load is needed for a custom connector.
            needs_switch = False
        else:
            needs_switch = (vals['model'] != cfg['model']
                            or getattr(trans, 'model_name', None) != vals['model']
                            or not getattr(trans, 'loaded', False))
        if needs_switch:
            self._begin_model_switch(vals)
            return
        # --- polish model: download if needed before saving (like speech models) ---
        # Only when the user is on the polish tab, where polish model controls live.
        if self.active_tab == 'polish' and self.polish_var.get():
            pmode = vals['pmode']
            pmodel = vals['pmodel']
            if pmode != 'off' and self._polish_needs_download(pmode, pmodel):
                self._begin_polish_download(vals)
                return
        self._apply_save(vals, wm=None, prev=None)

    def _begin_model_switch(self, vals):
        trans = self.app.trans
        prev = (trans.model, trans.model_name, trans.loaded)
        model = vals['model']
        loader = ModelLoader(self.app, model, modal=True, context='settings',
                             on_ready=lambda wm, v=vals, p=prev: self._finish_model_switch(v, wm, p),
                             on_cancel=self._cancel_model_switch,
                             cancel_label='Cancel')
        self.app.model_loader = loader
        try:
            if self.active_tab == 'transcription':
                self._refresh_transcription_dyn()
        except Exception:
            pass
        loader.start()

    def _finish_model_switch(self, vals, wm, prev):
        self.app.trans.use_model(vals['model'], wm)
        self._apply_save(vals, wm=wm, prev=prev)

    def _cancel_model_switch(self):
        cfg = self.app.cfg
        self._loading = True
        try:
            self.model_var.set(cfg['model'])
            self.lang_var.set(cfg['lang'])
            self._reset_lang_memory()
        finally:
            self._loading = False
        self._dirty = (self._snapshot() != self._baseline)
        self._update_note()
        try:
            if self.active_tab == 'transcription':
                self._refresh_transcription_dyn()
        except Exception:
            pass
        self._show_toast(f'Switch cancelled — kept {cfg["model"]}', warn=True)

    # ------------------------------------------------------------ polish download
    def _polish_needs_download(self, mode, model):
        """Return True if the polish model isn't already available locally."""
        if mode == 'off':
            return False
        if mode == 'bundled':
            return not gguf_state(model)[0]
        tags = ollama_tags()
        if tags is None:
            # Ollama not installed: fall back to the bundled GGUF check.
            return not gguf_state(model)[0]
        return not _ollama_has(tags, model)

    def _begin_polish_download(self, vals):
        """Show a download modal for the selected polish model, then continue saving."""
        pmode = vals['pmode']
        pmodel = vals['pmodel']
        polisher = getattr(self.app, 'polisher', None)
        if polisher is None:
            # No polisher available: just proceed with the save.
            self._apply_save(vals, wm=None, prev=None)
            return
        # remember vals so _finish_polish_download can resume the save flow
        self._pending_polish_vals = vals
        if pmode == 'bundled':
            fn = lambda cb: polisher._ensure_bundled(pmodel, progress_cb=cb)
        elif pmode == 'ollama':
            fn = lambda cb: polisher.ensure_ollama_model(pmodel, progress_cb=cb)
        else:  # auto: prefer ollama if installed, else bundled GGUF
            tags = ollama_tags()
            if tags is not None:
                fn = lambda cb: polisher.ensure_ollama_model(pmodel, progress_cb=cb)
            else:
                fn = lambda cb: polisher._ensure_bundled(pmodel, progress_cb=cb)
        # Reuse the same ModelLoader card as the speech model so both look identical.
        loader = ModelLoader(self.app, pmodel, modal=True, context='settings',
                             kind='polish', load_fn=fn, label=POLISH_MODEL_LABELS.get(pmodel, pmodel),
                             on_ready=lambda result: self._finish_polish_download(True, None),
                             on_cancel=self._cancel_polish_download,
                             cancel_label='Cancel')
        self.app.model_loader = loader
        loader.start()

    def _finish_polish_download(self, ok, error):
        """Called when the polish download modal closes. Resumes the save flow."""
        loader = getattr(self.app, 'model_loader', None)
        if loader is not None:
            try:
                loader.close()
            except Exception:
                pass
            self.app.model_loader = None
        vals = getattr(self, '_pending_polish_vals', None)
        self._pending_polish_vals = None
        if not ok:
            self._show_toast(
                'Polish model download failed: ' + (error or 'unknown error'), warn=True)
            return
        # download succeeded: re-enter save. _polish_needs_download is now False,
        # so we proceed to the speech-model switch or straight to _apply_save.
        self.save()

    def _cancel_polish_download(self):
        """User cancelled the polish download: discard pending save."""
        self._pending_polish_vals = None
        self._dirty = (self._snapshot() != self._baseline)
        self._update_note()
        try:
            if self.active_tab == 'polish':
                self._refresh_polish_model_status(force=True)
        except Exception:
            pass
        self._show_toast('Polish download cancelled', warn=True)

    # ------------------------------------------------------------ save / apply
    def _apply_save(self, vals, wm=None, prev=None):
        cfg = self.app.cfg
        old_data = dict(cfg.data)
        model_new = vals['model']
        lang_new = vals['lang']
        mode_new = vals.get('connector_mode', 'builtin')
        if lang_new not in ('en', 'hi', 'auto') or (mode_new != 'custom'
                                                     and not _model_is_multilingual(model_new)):
            lang_new = 'en'
        cfg['model'] = model_new
        cfg['lang'] = lang_new
        cfg['connector_mode'] = mode_new
        cfg['connector_kind'] = vals.get('connector_kind', 'local')
        cfg['connector_provider'] = vals.get('connector_provider', 'custom')
        cfg['connector_url'] = vals.get('connector_url', '')
        cfg['connector_model'] = vals.get('connector_model', '')
        cfg['connector_api_key'] = vals.get('connector_api_key', '')
        cfg['connector_live'] = bool(vals.get('connector_live', True))
        cfg['polish_enabled'] = vals['polish_enabled']
        cfg['polish_mode'] = vals['pmode']
        cfg['polish_model'] = vals['pmodel']
        cfg['auto_paste'] = vals['auto_paste']
        cfg['ontop'] = vals['ontop']
        cfg['aggressive_clean'] = vals['aggressive_clean']
        cfg['device'] = vals['device']
        hk = vals['hk']
        if hk in HOTKEY_PRESETS:
            cfg['hotkey_mod'], cfg['hotkey_vk'] = HOTKEY_PRESETS[hk]
        autostart = vals['autostart']
        cfg['autostart'] = autostart
        try:
            autostart_set(Path(sys.executable), autostart)
        except Exception:
            pass
        try:
            cfg.save()
        except Exception:
            cfg.data = old_data
            if wm is not None and prev is not None:
                self.app.trans.model, self.app.trans.model_name, self.app.trans.loaded = prev
            self._show_toast('Could not save settings', warn=True)
            self._dirty = True
            self._update_note()
            try:
                if self.active_tab == 'transcription':
                    self._refresh_transcription_dyn()
            except Exception:
                pass
            return
        # normalise the vars to exactly what was written
        self._loading = True
        try:
            self.model_var.set(model_new)
            self.lang_var.set(lang_new)
            self.pmode_var.set(vals['pmode'])
            self.pmodel_var.set(vals['pmodel'])
            self.hotkey_var.set(cfg.hotkey_name)
            self.connector_mode_var.set(cfg['connector_mode'])
            self.connector_kind_var.set(cfg['connector_kind'])
            self.connector_provider_var.set(cfg['connector_provider'])
            self.connector_url_var.set(cfg['connector_url'])
            self.connector_model_var.set(cfg['connector_model'])
            self.connector_api_key_var.set(cfg['connector_api_key'])
            self.connector_live_var.set(cfg['connector_live'])
        finally:
            self._loading = False
        self._reset_lang_memory()
        self._baseline = self._snapshot()
        self._dirty = False
        try:
            self.app.reload()
        except Exception:
            pass
        self._flash_saved_btn()
        self._update_note()
        try:
            if self.active_tab == 'transcription':
                self._refresh_transcription_dyn()
            elif self.active_tab == 'polish':
                self._refresh_polish_model_status(force=True)
        except Exception:
            pass
        if wm is not None:
            self._show_toast(f'{vals["model"]} ready · settings saved')
        else:
            self._show_toast('Settings saved')

    # ------------------------------------------------------------------ toast
    def _hide_toast(self):
        job = self._toast_job
        self._toast_job = None
        if job is not None:
            try:
                self.win.after_cancel(job)
            except Exception:
                pass
        t = self._toast_win
        self._toast_win = None
        if t is not None:
            try:
                t.destroy()
            except Exception:
                pass

    def _show_toast(self, message, warn=False):
        self._hide_toast()
        try:
            pal, S = self.pal, self.S
            win = self.win
            if not win.winfo_exists():
                return
            border = pal['toast_warn_border'] if warn else pal['toast_border']
            txt = pal['toast_warn_text'] if warn else pal['toast_text']
            icol = pal['amber_icon'] if warn else pal['toast_icon']
            icon_name = 'alert' if warn else 'check'
            fnt = _ui_font(12.5 * S, bold=True)
            f = tkfont.Font(font=fnt)
            h = int(round(38 * S))
            pad = int(round(15 * S))
            isz = int(round(16 * S))
            gap = int(round(8 * S))
            w = pad * 2 + isz + gap + f.measure(message)
            bgp = _composite_rounded(w, h, h // 2, Image.new('RGBA', (w, h), pal['toast_bg']),
                                     border=border, border_w=max(1.0, 1.1 * S))
            p_bg = ImageTk.PhotoImage(bgp)
            ipil = _pil_icon(icon_name, icol, isz * 2, stroke=2.3).resize((isz, isz), Image.LANCZOS)
            p_ico = ImageTk.PhotoImage(ipil)
            win.update_idletasks()
            wx, wy = win.winfo_rootx(), win.winfo_rooty()
            ww = win.winfo_width()
            px = max(0, wx + (ww - w) // 2)
            py = max(0, wy + int(round(16 * S)))
            t = tk.Toplevel(win)
            t.overrideredirect(True)
            t.attributes('-topmost', True)
            t.configure(bg=pal['toast_bg'])
            c = tk.Canvas(t, width=w, height=h, bg=pal['toast_bg'], highlightthickness=0, bd=0)
            c.pack()
            c.create_image(0, 0, anchor='nw', image=p_bg)
            c.create_image(pad, (h - isz) // 2, anchor='nw', image=p_ico)
            c.create_text(pad + isz + gap, h // 2, text=message, anchor='w', font=fnt, fill=txt)
            t._refs = (p_bg, p_ico)
            t.geometry(f'{w}x{h}+{px}+{py}')
            t.update_idletasks()
            try:
                hwnd = ctypes.windll.user32.GetParent(t.winfo_id())
                rgn = ctypes.windll.gdi32.CreateRoundRectRgn(0, 0, w + 1, h + 1, h, h)
                ctypes.windll.user32.SetWindowRgn(hwnd, rgn, True)
                if hwnd:
                    # A toast must never take the keyboard away from the settings
                    # window (or the app behind it) while it is on screen.
                    _make_hud_window(hwnd)
            except Exception:
                pass
            t.lift()
            self._toast_win = t
            self._toast_job = win.after(2300, self._hide_toast)
        except Exception:
            pass


def main():
    if not single_instance_check():
        mb.showerror('ZeroKeys', 'ZeroKeys is already running.')
        return

    try:
        sd.check_input_settings()
    except Exception as e:
        mb.showerror('Error', f'No microphone found: {e}')
        return

    app = ZeroKeysApp()
    app.start_ui()


if __name__ == '__main__':
    main()
