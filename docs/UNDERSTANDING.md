# ZeroKeys — How It Works (v1.0.0 code map)

> Reference notes for the cloned repo at `dev/ZeroKeys` (commit `1339527`, tag `v1.0.0` + README).
> Line numbers refer to `main.py` in this working copy.

## 1. At a glance

| Piece | Lines | Role |
|---|---|---|
| `main()` | 859-875 | Entry: single-instance mutex → mic sanity check → `ZeroKeysApp().start_ui()` |
| `Config` | 89-118 | Loads/merges `~/.dictation/config.json` over `DEFAULT_CONFIG`, saves JSON, resolves hotkey preset name |
| `Recorder` | 121-153 | `sounddevice.InputStream` at 16 kHz/mono/float32; accumulates audio blocks; keeps 60-block wave buffer |
| `Transcriber` | 156-172 | Wraps `faster_whisper.WhisperModel(model, device='cpu', compute_type='int8')` |
| `Polisher` | 188-286 | Optional LLM polish (Ollama first, bundled GGUF second) + rule-based cleanup fallback |
| `rule_clean()` | 175-185 | Regex filler removal, whitespace collapse, trailing `.`, capitalization |
| `ZeroKeysApp` | 300-524 | Orchestration: hotkey pump, tray, overlay, generation counter, transcription thread, reload, uninstall |
| `ZeroKeysOverlay` | 527-721 | Borderless acrylic 200x60 overlay, mic button, live waveform, drag + position persistence |
| `SettingsWindow` | 724-856 | Built once, hidden on close; Save writes config then calls `app.reload()` |
| `installer.py` | — | Finds/auto-downloads NSIS, writes NSIS script, compiles `dist\ZeroKeys_Setup.exe` |
| `build.bat` | — | PyInstaller onefile → `dist\ZeroKeys.exe` → `python installer.py` |

### Threads

| Thread | Runs | Touches |
|---|---|---|
| Tk main thread | `root.mainloop()`, overlay/settings, waveform ticker (`after(60)`), all `root.after` callbacks | Tk widgets |
| Hotkey pump (daemon) | `run_hotkey_pump()`: `RegisterHotKey` + `GetMessageW` → `on_hotkey()` | calls `overlay.set_status` directly (non-main-thread Tk call) |
| PortAudio callback | `Recorder._cb()` per audio block | `buf`, `wave_audio` (lock) |
| Transcription worker (daemon, one per completed recording) | `_do_transcribe()`: transcribe → polish → save dict | model, polisher, `root.after` |
| Tray (pystray, daemon) | icon + menu events, marshalled through `root.after` | — |
| Ollama probe (daemon, one-shot) | `ollama list` (5 s timeout) → `ollama_ok` | — |

### Files & registry

| Location | Contents |
|---|---|
| `~/.dictation/config.json` | All settings (`DEFAULT_CONFIG` keys) |
| `~/.dictation/dict.json` | Learned words (written from raw transcriptions, loaded at start, **never read back into ASR**) |
| `~/.dictation/models/` | Bundled GGUF polish models (Whisper models live in the Hugging Face cache instead) |
| `HKCU\Software\Microsoft\Windows\CurrentVersion\Run\ZeroKeys` | Autostart value = `Path(sys.executable)` |
| `HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall\ZeroKeys` | Installer metadata (`DisplayName`, `UninstallString`, …, version 1.0.0) |

---

## 2. Defaults

```python
hotkey_mod=0x0001 (MOD_ALT), hotkey_vk=0x58 ('X')   # Alt+X
model='base.en'          lang='en'
auto_paste=True          device=None (system default input)
ontop=True               aggressive_clean=False
polish_enabled=False     polish_mode='auto'    polish_model='phi3:mini'
autostart=False (unused key; real state read from registry)
overlay_x=None           overlay_y=None
```

Hotkey presets: `Alt+X`, `Ctrl+Shift+V`, `Ctrl+Win+V`, `Ctrl+Alt+V`, `Ctrl+Shift+Space`, `Ctrl+Win+Space`, `Win+Shift+V`.

Transcription models offered: `tiny/base/small/medium.en`, `tiny/base/small/medium/large-v3`, `distil-small.en`, `distil-medium.en`, `distil-large-v3`.

Bundled GGUF polish models: `llama3.2:3b`, `llama3.2:1b`, `phi3:mini`. Settings also lists `gemma2:2b` (Ollama-only; not in `GGUF_MODELS`).

---

## 3. Master user journey — launch / open

```mermaid
flowchart TD
    A["Installer finish page / Desktop / Start Menu / Run-key autostart / ZeroKeys.exe"] --> B["main()"]
    B --> C{"Mutex 'ZeroKeysAppMutex' already exists?"}
    C -- "yes (error 183)" --> C1["MessageBox: 'ZeroKeys is already running.'"] --> X0["exit"]
    C -- "no" --> D{"sd.check_input_settings() ok?"}
    D -- "no" --> D1["MessageBox: 'No microphone found: ...'"] --> X0
    D -- "yes" --> E["ZeroKeysApp()"]
    E --> E1["Config(): defaults + merge ~/.dictation/config.json<br/>(bad JSON => rewrite defaults)"]
    E --> E2["Recorder + Transcriber + load dict.json"]
    E1 --> F["start_ui()"]
    E2 --> F
    F --> F1["hidden CTk root<br/>create overlay (hidden; acrylic; 200x60; saved or bottom-center pos)"]
    F --> F2["Polisher(): probe 'ollama list' in background"]
    F --> F3["tray icon thread (drawn programmatically)"]
    F --> F4["root.after(0, _start_bg); root.mainloop()"]
    F4 --> G1["thread: run_hotkey_pump()<br/>RegisterHotKey(Alt+X default)"]
    F4 --> G2["root.after(100, update_waveform) then every 60 ms"]
    F4 --> G3["thread: _bg_load()"]
    G1 --> G1a{"register ok?"}
    G1a -- "no" --> G1b["error dialog with Win error<br/>thread exits (no retry until restart)"]
    G1a -- "yes" --> G1c["GetMessageW loop<br/>WM_HOTKEY(0x0312) -> on_hotkey()<br/>WM_USER(0x0400) -> re-register hotkey"]
    G3 --> G3a["status 'Downloading speech model (first run)...'<br/>WhisperModel(cfg.model, cpu, int8)<br/>first run downloads; later loads from cache"]
    G3a --> G3b["status 'Ready' -> overlay.show() -> _ready=True"]
    G3a -. "exception in thread" .-> G3c["uncaught: stays not-ready, overlay never appears"]
    G3b --> R(["READY STATE"])
```

Launch variations:

| How the user opens it | What happens |
|---|---|
| **Installer finish page / Start Menu / Desktop** | NSIS installs to `Program Files\ZeroKeys`, writes Uninstall + Run registry keys, launches `ZeroKeys.exe` from the finish page |
| **First run ever** | No config → defaults; Whisper model downloads on first load (HF cache) while hotkeys are ignored; overlay appears at bottom-center once model is loaded |
| **Later runs** | config.json merged over defaults; cached model loads; overlay at saved position |
| **Windows startup** | `HKCU\...\Run\ZeroKeys` = exe path → same as manual launch, no window flash (root and overlay hidden until model ready) |
| **Already running** | Mutex check fails → dialog → exits |
| **No input device at all** | `check_input_settings()` fails → dialog → exits |
| **Configured `device` invalid/missing** | Startup proceeds (default device passes the check); first recording start raises → `set_status('Mic error: ...')`; `is_rec` stays True with empty buffer, so the next press produces `'No audio'` and resets |

---

## 4. READY state — every user entry point

```mermaid
flowchart LR
    R(("READY<br/>overlay shown, tray icon, hotkey armed"))
    R --> H1["Global hotkey (default Alt+X)"] --> OH["on_hotkey()<br/>(hotkey thread)"]
    R --> H2["Tray right-click -> Toggle Mic"] --> OH2["root.after -> on_hotkey()<br/>(main thread)"]
    R --> H3["Click mic circle on overlay"] --> OH3["_mic_handler -> on_hotkey()<br/>(main thread)"]
    R --> H4["Tray left-click"] --> TO["toggle_overlay()<br/>visible ? withdraw : deiconify+lift"]
    R --> H5["Tray right-click -> Settings"] --> OS["open_settings()<br/>create once, else deiconify + lift"]
    R --> H6["Drag overlay"] --> DR["Button-1 / B1-Motion / Release<br/>move; save overlay_x/y to config.json"]
    R --> H7["Tray right-click -> Exit"] --> EX["_on_close(): stop+close stream, tray.stop(),<br/>root.destroy(), os._exit(0)"]
    H5 --> SW["SettingsWindow (440x560)"]
    SW --> S1["Save -> write config.json -> withdraw -> app.reload()"]
    SW --> S2["Cancel / X -> withdraw only (no save)"]
    SW --> S3["Uninstall -> confirm -> rmtree ~/.dictation,<br/>remove Run value + Uninstall key -> _on_close()"]
```

Overlay states (`set_status`, lines 670-678):

| Status string | Circle | Icon |
|---|---|---|
| `recording` | red `#E74C3C` with glow | `REC_ICON` (slash mic from Desktop, usually missing) |
| `transcribing`, `polishing`, `cleaning` | dark red `#C0392B` | unchanged from previous state |
| `Done`, `Ready`, `No audio`, `No speech detected`, `Error`, `Mic error: ...`, `Downloading ...`, anything else | idle `#1A1A1A` | `IDLE_ICON` |

There is no status text rendered; status strings only pick images. The "Downloading ..." strings never match the tuple, so they look idle.

---

## 5. Dictation loop (hotkey press → text at cursor)

```mermaid
flowchart TD
    S["on_hotkey()"] --> Q1{"_ready and overlay?"}
    Q1 -- "no" --> IGN["silently ignored"]
    Q1 -- "yes" --> G["gen = ++_gen<br/>(invalidates any in-flight result)"]
    G --> T["r = Recorder.toggle()"]
    T --> T1{"was recording?"}
    T1 -- "no (start)" --> ST["is_rec=True; clear wave buffer;<br/>sd.InputStream(16000 Hz, 1 ch, float32, cb=_cb, device=cfg.device).start()"]
    ST -- "exception" --> ME["overlay.set_status('Mic error: ...')"] --> END1["return"]
    ST --> RT["r = True"]
    T1 -- "yes (stop)" --> SP["is_rec=False; stream.stop(); stream.close(); stream=None"]
    SP --> SP1{"buf empty?"}
    SP1 -- "yes" --> RN["r = None"]
    SP1 -- "no" --> RA["r = np.concatenate(buf, axis=0).flatten()<br/>buf = []"]
    RT --> REC["status 'recording' + MessageBeep(0x30)"] --> END2["recording..."]
    RN --> BE["MessageBeep(0x40); status 'transcribing'"] --> NA["status 'No audio'"] --> END3["done"]
    RA --> BE2["MessageBeep(0x40); status 'transcribing'"] --> TH["thread _do_transcribe(audio, gen)"]
    TH --> TR["text = Transcriber.transcribe(audio)"]
    TR --> E1{"text empty?"}
    E1 -- "yes" --> NS["if gen current: status 'No speech detected'<br/>MessageBeep(0x10)"] --> END4["done"]
    E1 -- "no" --> PS["(main) status 'polishing' if polish_enabled else 'cleaning'"]
    PS --> PO["cleaned = Polisher.polish(text)"]
    PO --> SD["_save_dict(text): add lowercase words len>2<br/>to dict.json (raw text)"]
    SD --> FIN["(main) _finish_transcribe(gen, cleaned)"]
    FIN --> GC{"gen == _gen?"}
    GC -- "no" --> DISC["discard (superseded by newer hotkey press)"]
    GC -- "yes" --> AP{"auto_paste?"}
    AP -- "yes" --> P1["pyperclip.copy(cleaned)<br/>keybd_event Ctrl down, V down, 50 ms, V up, Ctrl up"]
    AP -- "no" --> P2["pyperclip.copy(cleaned) only"]
    P1 --> DN["status 'Done'"]
    P2 --> DN
    TR -- "exception" --> ER["if gen current: status 'Error' + print traceback to console"]
```

Recording callback and waveform (parallel while recording):

- `_cb(indata, frames, time_info, status)` (PortAudio thread): if `is_rec`, append `indata.copy()` to `buf`; append another copy to `wave_audio` (cap 60 blocks, lock-protected).
- `update_waveform()` (Tk thread, every 60 ms): concatenate `wave_audio`; compute RMS; if `rms < 0.004` draw a flat line; else downsample to width, envelope = `|samples|` smoothed by a 3-tap moving average, `gain = min(1, (rms*50)**0.75)`, plot a synthetic `sin(t + env*2) * env * gain * 1.1` line.

Race / sequencing notes:
- Each hotkey press increments `_gen` (start and stop alike). Results, status updates and injection only apply if their `gen` is still current. Compute isn't cancelled — only the output is dropped.
- Pressing the hotkey while a transcription is still running starts a new recording immediately; both threads may run concurrently.
- `on_hotkey()` from the hotkey thread calls Tk (`overlay.set_status`) directly; tray/mic paths call it on the Tk thread.

---

## 6. Polishing decision tree (`Polisher.polish`, lines 263-286)

```mermaid
flowchart TD
    IN["text"] --> E{"text empty?"} -- yes --> RET0["return text"]
    E -- no --> PE{"polish_enabled?"}
    PE -- "False" --> RC["rule_clean(text, aggressive_clean)"]
    PE -- "True" --> M{"polish_mode"}
    M --> O{"mode in (auto, ollama)<br/>AND ollama_ok?"}
    O -- "yes" --> OM{"model present in 'ollama list'?"}
    OM -- "no" --> OP["status 'Downloading X via Ollama...'<br/>ollama pull X (timeout 300 s)"]
    OM -- "yes" --> OG["ollama.generate(model, prompt,<br/>num_predict=512, temperature=0.3)"]
    OP --> OG
    OG -- "success" --> RET1["return response"]
    OG -- "error" --> B
    O -- "no / failed" --> B{"mode in (auto, bundled)?"}
    B -- "no (mode=ollama or off)" --> RC
    B -- "yes" --> GG{"model in GGUF_MODELS?"}
    GG -- "no (e.g. gemma2:2b)" --> RC
    GG -- "yes" --> GF{"file exists in ~/.dictation/models?"}
    GF -- "no" --> GD["status 'Downloading X (~1.5-2.5GB)...'<br/>hf_hub_download(repo, filename, local_dir=models)"]
    GF -- "yes" --> LL
    GD --> LL["lazy-load llama_cpp.Llama(path, n_ctx=1024)<br/>(cached in self.llm after first load)"]
    LL --> LP["Llama-3 chat-template prompt<br/>max_tokens=512, temperature=0.3, stop=['<|eot_id|>']"]
    LP -- "non-empty result" --> RET2["return result"]
    LP -- "empty / load or call error" --> RC
    RC --> RET3["return cleaned text"]
```

`rule_clean(text, aggressive)`:
1. Remove `um+`, `uh+`, `like`, `you know`, `sort of`, `kind of`, `i mean`, `actually`, `basically`, `literally`, `honestly`, `right`, `so` (word-boundary, case-insensitive).
2. If aggressive: `going to→gonna`, `want to→wanna`, `got to→gotta` (others unchanged).
3. Collapse whitespace, strip, append `.` if last char not in `.!?`, uppercase first character.

Prompt for Ollama: "Polish this voice transcription for readability … Output only the polished text." (same instruction idea for bundled, wrapped in Llama-3 header tokens).

---

## 7. Settings → what actually changes (and when)

`SettingsWindow.save()` (831-856) writes the following keys, calls `cfg.save()`, withdraws, `app.reload()` (496-505) re-reads `Config`, swaps `rec.cfg` / `trans.cfg` / `polisher.cfg`, applies `ontop`, and signals the hotkey thread.

| Setting | Key(s) | Applied | Notes / gotchas |
|---|---|---|---|
| Model | `model` | **Next app start only** | `reload()` does not reset `Transcriber.model`; `ensure()` only runs at startup `_bg_load`. Download (first time) happens at startup. |
| Language | `lang` (`en`/`hi`/`auto`) | Next transcription | `auto` passes `language=None` to Whisper. Picking `hi` while model ends with `.en` raises an info dialog. |
| Hotkey | `hotkey_mod`, `hotkey_vk` | Immediate via `reload()` → `_hk_reload` event + `PostThreadMessageW(WM_USER)` → unregister/re-register | Presets only. Registration result on reload is ignored (silent failure if taken). Does nothing if the pump thread already died. |
| Microphone | `device` (int index or None) | Next recording start | Parsed from `"<index>: <name>"`. Startup only validates the default device. |
| Enable AI polish | `polish_enabled` | Next transcription | Unchecked → `rule_clean` only. Checked + mode `off` → also `rule_clean`. |
| Polish mode | `polish_mode` | Next transcription | `auto`: Ollama then bundled; `ollama`: Ollama only; `bundled`: bundled only; `off`: rules only. |
| Polish model | `polish_model` | Next transcription | Ollama tag or GGUF key. `gemma2:2b` has no bundled GGUF → rules fallback in bundled mode. First bundled use downloads then lazily loads; `self.llm` is never replaced once loaded. `ollama_ok` is probed once at startup. |
| Auto-paste | `auto_paste` | Next finished transcription | True: clipboard + simulated Ctrl+V (clipboard is left containing the text). False: clipboard only. |
| Keep window on top | `ontop` | Immediately in `reload()` (`-topmost` attribute) | Initial overlay creation always sets `-topmost True`; config `ontop=False` is only applied after a save/reload. |
| Aggressive filler removal | `aggressive_clean` | Next `rule_clean` | Only affects the contraction rewrites. |
| Launch on Windows startup | (not in JSON) | Immediately | Writes/deletes `HKCU\...\Run\ZeroKeys` = `Path(sys.executable)`. Checkbox state is read from the registry when the window is built. Installer also sets this value. Running from source registers `python.exe` without arguments. |
| Overlay position | `overlay_x`, `overlay_y` | At overlay creation | Written directly on drag release, not via Settings. |
| Uninstall | — | Immediately | Deletes `~/.dictation` (config, dict, models), Run value, Uninstall key, exits. Does not delete files in `Program Files\ZeroKeys`. |

Notes:
- `SettingsWindow` is created once and kept alive (withdraw on close); its variables are not refreshed from disk on reopen.
- `Config.autostart` default key is unused.

---

## 8. Audio → text, code level

### Stage 0 — model load (startup, background thread `_bg_load`, 476-482)

```python
WhisperModel(cfg['model'], device='cpu', compute_type='int8')   # line 164
```

- `faster-whisper` = CTranslate2 Whisper. First use downloads the model from Hugging Face Hub into the HF cache (not `~/.dictation`); later runs load from cache.
- `device='cpu'`, `compute_type='int8'` (quantized). Blocking call inside a daemon thread.
- Until it returns, `_ready` is False → hotkey does nothing, overlay hidden. Then status `Ready`, `overlay.show()`, `_ready=True`.

### Stage 1 — capture (`Recorder`, 121-153)

- Start (`toggle` while not recording):
  `sd.InputStream(samplerate=16000, channels=1, dtype='float32', callback=_cb, device=cfg['device']).start()`
  → 16 kHz, mono, float32 PCM in [-1, 1]. No resampling/VAD/noise handling.
- Blocks: PortAudio calls `_cb(indata, frames, time_info, status)` with `indata` shape `(frames, 1)`.
  - `buf.append(indata.copy())` — full recording.
  - `wave_audio.append(indata.copy())` under `_wave_lock`, trimmed to newest 60 blocks — visualization only.
- Stop: `is_rec=False`, `stream.stop()`, `stream.close()`, `stream=None`; if `buf` empty → `None`; else
  `audio = np.concatenate(buf, axis=0).flatten()` → 1-D `float32` array, `buf=[]`. Nothing is written to disk.

### Stage 2 — dispatch

`on_hotkey` spawns `threading.Thread(target=_do_transcribe, args=(audio, gen), daemon=True)`.

### Stage 3 — inference (`Transcriber.transcribe`, 167-172)

```python
segs, info = self.model.transcribe(
    audio,                              # raw float32 waveform, 16 kHz in memory
    beam_size=1,                        # greedy decoding (fastest)
    language=None if lang == 'auto' else lang,   # None => auto-detect
)
text = ''.join(s.text for s in segs).strip()
```

- faster-whisper converts the waveform to an 80-bin log-Mel spectrogram (16 kHz, 25 ms windows / 10 ms hop), runs the Whisper encoder, then the decoder autoregressively (`beam_size=1`); temperature-fallback and `condition_on_previous_text` stay at library defaults; `vad_filter` stays `False` (no silence trimming); no `initial_prompt`/hotwords.
- Segment texts include leading spaces → joined with `''`, then stripped.
- `self.loaded` False → returns `''` (in practice unreachable because `_ready` gates hotkeys until after `ensure()`).

### Stage 4 — post-process

`Polisher.polish(text)` — see §6. Then `_save_dict(text)`:

```python
for w in re.findall(r"[a-zA-Z']+", text):
    w = w.lower()
    if len(w) > 2: words.add(w)
write sorted(words) -> ~/.dictation/dict.json
```

The learned set is persisted and loaded on startup, but never given back to Whisper.

### Stage 5 — delivery (`_finish_transcribe`, 383-391; `inject`, 329-335)

- Generation check (`gen != _gen` → discard).
- `auto_paste=True`:
  `pyperclip.copy(text)` → `keybd_event` Ctrl↓, V↓, `sleep(0.05)`, V↑, Ctrl↑ → paste goes to whichever window owns keyboard focus; clipboard keeps the text afterwards.
- `auto_paste=False`: `pyperclip.copy(text)` only.
- `overlay.set_status('Done')`.

### Timing / latency contributors

1. Model load (startup, not per utterance).
2. Recording duration (unbounded; whole clip transcribed at once, no streaming).
3. Whisper inference on CPU int8 (model-size dependent).
4. Optional `ollama pull` up to 300 s (first use of a model) or GGUF download (~1.5–2.5 GB, first use), plus llama.cpp load on first bundled polish.
5. LLM polish generation (≤512 tokens, CPU-bound for bundled).

---

## 9. Launch / install build chain

```mermaid
flowchart LR
    A["build.bat"] --> B["pyinstaller --onefile --windowed --name ZeroKeys<br/>--collect-all faster_whisper llama_cpp customtkinter main.py"]
    B --> C["dist\ZeroKeys.exe (~113 MB)"]
    C --> D["python installer.py"]
    D --> E{"makensis found in PATH /<br/>Program Files (x86)\NSIS?"}
    E -- "no" --> F["prompt (Y/N); curl SourceForge<br/>NSIS 3.10 setup -> /S silent install,<br/>or portable zip extracted to %TEMP%\nsis-portable"]
    E -- "yes" --> G["write %TEMP%\dictation_installer.nsi and compile"]
    F --> G
    G --> H["dist\ZeroKeys_Setup.exe (~112 MB)"]
```

Installer script: UAC admin, `$PROGRAMFILES64\ZeroKeys`, MUI pages Welcome → Components → Directory → Install → Finish (finish launches app), sections: required files + uninstaller + HKCU Uninstall keys + **HKCU Run autostart**, optional Desktop shortcut, optional Start Menu shortcuts; uninstall section removes files, shortcuts, registry keys (leaves `~/.dictation`).

---

## 10. Gotchas worth knowing before enhancing

1. **Model change needs a restart** — `reload()` swaps config but `Transcriber.model` is never re-created.
2. **`ctypes.wintypes` is never imported** — `main.py` only does `import ctypes` yet uses `ctypes.wintypes.MSG()`; works only if another library imported it first.
3. **Icons hard-coded to `~/Desktop\*.png`** — the two PNGs in the repo root are unused; in the packaged exe the mic icon is `None` (Tk draws nothing).
4. **Download statuses look idle** — `set_status` exact-matches `'Downloading'`, never the actual longer strings; no text is displayed anywhere.
5. **Hotkey thread death is permanent** — initial registration failure returns from the pump; Settings reload only works while the thread is alive, and reload ignores registration failure.
6. **Tk calls from the hotkey thread** — `on_hotkey` → `overlay.set_status` touches Tk widgets from the pump thread.
7. **Startup failure in `_bg_load`** (e.g., offline first run) is uncaught → `_ready` stays False, app sits in tray, overlay never shows, hotkeys do nothing, no message.
8. **`Transcriber` and `Polisher` caches** — `self.llm` and `self.ollama_ok` are sticky; switching bundled model after first use keeps the old llama object loaded; Ollama started after ZeroKeys isn't detected until restart. `ollama` Python package is imported but not in `requirements.txt`.
9. **Bundled prompt uses Llama-3 chat tokens for every GGUF model** (including Phi-3).
10. **`rule_clean` always runs** without AI polish and removes common real words (`like`, `right`, `so`, `actually`, `literally`…). `aggressive_clean` only rewrites 3 contractions.
11. **Learned dictionary is write-only** — never used for decoding/hotwords.
12. **Clipboard is overwritten** and not restored after auto-paste.
13. **Overlay `ontop` and position quirks** — overlay always created topmost; `ontop=False` applies only after a save; drag-save writes the raw `config.data` dict.
14. **Autostart from source registers `python.exe`** — needs a frozen exe (or a `.bat`/`pythonw main.py` command) to be meaningful in dev.
15. **Settings window is persistent but stale** — combobox values aren't refreshed from config; `Cancel` doesn't revert the `lang` info-dialog side effect.
16. **README mismatch** — `python build.bat` is wrong; LICENSE file referenced but absent; `llama-cpp-python` listed as optional but required in `requirements.txt`; UI offers only `en`/`hi`/`auto` though README says 99+ languages.
```
