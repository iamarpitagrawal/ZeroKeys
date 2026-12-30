<div align="center">
  <img src="zerokeys_tray.png" alt="ZeroKeys" width="80" />
  <h1 align="center">ZeroKeys</h1>
  <p align="center"><b>Don't Type. Just Speak.</b></p>

  <p align="center">
    <a href="https://github.com/iamarpitagrawal/ZeroKeys/releases">
      <img src="https://img.shields.io/badge/Download-Installer-%23079F91?style=for-the-badge&logo=windows" alt="Download" />
    </a>
    <a href="https://github.com/iamarpitagrawal/ZeroKeys/releases/tag/v2.0.0">
      <img src="https://img.shields.io/badge/Version-2.0.0-%2310B981?style=for-the-badge" alt="Version" />
    </a>
    <a href="https://github.com/iamarpitagrawal/ZeroKeys/blob/main/LICENSE">
      <img src="https://img.shields.io/badge/License-MIT-%23052A94?style=for-the-badge" alt="MIT License" />
    </a>
    <a href="https://github.com/iamarpitagrawal/ZeroKeys">
      <img src="https://img.shields.io/badge/Python-3.10%2B-%233776AB?style=for-the-badge&logo=python" alt="Python" />
    </a>
  </p>

  <br />

  <p>
    A voice dictation overlay for <b>Windows</b>. Press a hotkey, speak naturally, and your words appear at the cursor — in any app. <b>100% offline by default. No accounts.</b> Or bring your own local or cloud transcription connector.
  </p>
</div>

<br />

---

<br />

## &#x2728; Features

| Feature | What it does |
|---|---|
| &#x1F3A4; **Live Waveform** | Real-time audio visualization — dances when you speak, flat when silent |
| &#x26A1; **Live Transcription** | Speech is transcribed in chunks while you talk — works with every Whisper model and Shruti, in English and Hindi, so only the last phrase is left when you stop |
| &#x2728; **AI Text Polish** | Removes filler words ("um", "uh"), fixes punctuation & capitalization. Optionally runs through a local LLM, with a live check that tells you whether that model is already on your PC |
| &#x1F4CB; **Auto-Paste** | Text lands at your cursor instantly via simulated keystrokes — the overlay never takes your keyboard, so it pastes where you were typing even after a long transcription, or copy to clipboard, your choice |
| &#x1F310; **99+ Languages** | Choose a fast English-only model or a multilingual model that auto-detects the language |
| &#x1F50C; **Custom Connector** | Point transcription at any OpenAI-compatible endpoint — a local server (faster-whisper-server, Speaches, whisper.cpp) or a cloud API (OpenAI, Groq) — with your own URL, model and API key |
| &#x2328;&#xFE0F; **Customizable Hotkeys** | Alt+X by default. Change anytime in Settings — takes effect immediately, no restart needed |
| &#x1FA9F; **System Tray** | Minimizes to tray. Left-click to toggle overlay, right-click for settings, mic toggle, or exit |
| &#x1F512; **100% Offline by Default** | Built-in models run fully on your machine — your voice never leaves your PC. The optional custom connector is off by default and only sends audio to the endpoint you configure |

<br />

## &#x1F4E5; Download

Grab the latest installer from the **[Releases page](https://github.com/iamarpitagrawal/ZeroKeys/releases)**.

| File | What it is |
|---|---|
| `ZeroKeys_Setup.exe` | &#x1F4E6; Full installer (recommended) |
| `ZeroKeys.exe` | &#x1F4E6; Portable executable (no install) |

<br />

## &#x1F4BB; System Requirements

| Requirement | Minimum |
|---|---|
| &#x1F4BF; **OS** | Windows 10 or 11 (64-bit) |
| &#x1F9E0; **RAM** | 2 GB (4 GB recommended for multilingual / large models) |
| &#x1F5C4;&#xFE0F; **Disk** | 500 MB for base model, up to 3 GB for large-v3 |
| &#x2699;&#xFE0F; **CPU** | Any x64 processor (AVX2 support recommended) |
| &#x1F310; **Internet** | Required only for initial model download (or a cloud connector, if you enable one) |

<br />

## &#x1F6E0;&#xFE0F; Build from Source

### Steps

```bash
# 1. Clone the repo
git clone https://github.com/iamarpitagrawal/ZeroKeys.git
cd ZeroKeys

# 2. Install dependencies
pip install -r requirements.txt

# 3. Build everything (EXE + installer)
python build.bat
```

The installer will be at `dist\ZeroKeys_Setup.exe`.

<br />

## &#x1F9EA; How It Works

```
1. Press Alt+X   &#x2192;   2. Speak naturally   &#x2192;   3. Press Alt+X again
                                      &#x2193;
                            Text appears at your cursor
```

The overlay shows a live waveform and a running word count while you speak. Audio is captured in a background thread and transcribed in chunks as you talk, so long dictation never waits for the whole recording to decode at the end.

**Compact mode:** click the pill's body to collapse it into a small mic circle that stays on screen; click the circle to bring the pill back. The circle reflects the current state (recording / processing / done) and its position and collapsed state are remembered between sessions.

### Custom connector (local or cloud)

In **Settings → Transcription** you can switch the transcription source from **Built-in model** to **Custom connector**. ZeroKeys then sends 16 kHz mono WAV audio to any OpenAI-compatible `POST /audio/transcriptions` endpoint (multipart form with `file`, optional `model`, `language` and `response_format=json`):

- **Local server** — e.g. `faster-whisper-server`, Speaches or a local proxy on `http://localhost:8000`. Host and port are enough; `/v1/audio/transcriptions` is added automatically, and loopback/LAN hosts bypass the system proxy.
- **Cloud API** — e.g. `https://api.openai.com/v1/audio/transcriptions` or Groq. Your API key is sent as `Authorization: Bearer …` and stored only in `config.json` on this PC.

Live transcription works with connectors too (short chunks while you speak) and can be turned off to upload the whole recording in a single request on stop. Built-in models stay available offline; a connector never triggers a model download, and switching back to a built-in model loads it as usual. Use **Test connection** to send a short silent probe before saving.

A small **refresh circle** beside the connector fields answers automatically: it turns **green** when the endpoint replies (a `401` or `404` still proves the server is there) and **red** when it cannot be reached at all. Click it to check again.

### AI polish model check

**Settings → AI Polish** validates the model it would polish with, the same way the Transcription tab validates speech models. The status line tells you whether the model is already on this PC (`Pulled · ready`, `Downloaded`), still needs a one-time download (`Not pulled`, `Not downloaded`), or cannot be used (`Ollama unavailable`), and it shows live progress while a pull or download is running. The refresh circle next to it re-checks on demand.

<br />

## &#x1F46B; Tech Stack

| Component | Library |
|---|---|
| Speech-to-text | [faster-whisper](https://github.com/SYSTRAN/faster-whisper) + [Shruti](https://huggingface.co/udgamlabs/Shruti-ONNX) Hindi/Hinglish model (ONNX Runtime); optional custom connector via OpenAI-compatible HTTP (`urllib`) |
| UI | [customtkinter](https://github.com/TomSchimansky/CustomTkinter) |
| Audio capture | [sounddevice](https://python-sounddevice.readthedocs.io/) |
| System tray | [pystray](https://pypi.org/project/pystray/) |
| Hotkeys | `ctypes` / Windows API |
| Text polish | [llama-cpp-python](https://github.com/abetlen/llama-cpp-python) (optional) |

<br />

## &#x1F4DC; License

[MIT](LICENSE) &mdash; free to use, modify, and distribute.

<br />

---

<div align="center">
  <sub>Built with &#x2764;&#xFE0F; by <a href="https://www.linkedin.com/in/arpit-kumar-agrawal/">Arpit Kumar Agrawal</a></sub>
  <br />
  <sub><a href="https://www.zerokeys.in">zerokeys.in</a></sub>
</div>
