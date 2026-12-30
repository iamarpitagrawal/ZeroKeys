# ZeroKeys — UI plans (HTML previews)

Two self-contained, interactive HTML mockups. No build step, no network, no dependencies — just open them in a browser.

> **Status:** both mockups are ported to the real Python app in `main.py` (light default + dark toggle). See §4 for the native mapping and decisions.

| File | What it shows |
|---|---|
| `overlay.html` | Floating overlay pill — live demo (`Alt+X` / click the mic), all 8 states, gallery, specs |
| `settings.html` | Settings window — 5-tab sidebar layout, all controls working as a mockup |

```powershell
start design\overlay.html
start design\settings.html
```

In `settings.html` you can deep-link a tab: `settings.html#general`, `#transcription`, `#input`, `#polish`, `#about`.

**Light + dark toggle:** both pages open in the bright **light** theme and have a sun/moon switch (floating top-right on `overlay.html`, in the title bar on `settings.html`). The choice is saved in `localStorage` (`zk-theme`) and is shared between the two pages, so flipping either one flips both.

---

## 1. Floating overlay (`overlay.html`)

**Idea:** one compact glass pill, 384 × 70, that never needs explaining. The mic button is the only control; its color, ring/spinner and the body text tell you the whole state.

```
┌──────────────────────────────────────────────────────────────┐
│  (mic)   Ready when you are                       [Alt] [X]  │
│          Hotkey or tap the mic                               │
└──────────────────────────────────────────────────────────────┘
```

| State | Trigger | Mic button | Body | Pill cue |
|---|---|---|---|---|
| **Idle** | app ready / after Done | emerald→sky gradient, white mic icon (dark: dark button, green icon) | "Ready when you are" + hotkey keycaps | neutral |
| **Recording** | hotkey / click while idle | coral-red gradient, white stop square, pulsing ring | 24-bar live waveform + `RECORDING 00:07` | red border + glow |
| **Transcribing** | recording stopped | sky→indigo gradient + conic spinner | "Transcribing…" + `base.en · English` | indigo border + glow |
| **Polishing** | AI polish enabled | sky→indigo spinner | shimmer "Polishing your words" + `Phi-3 Mini · running locally` | indigo border + glow |
| **Done** | text auto-pasted | mint gradient + green check | "Pasted at your cursor" + `18 words · 1.4 s` | green border + glow |
| **Copied** | auto-paste off | mint gradient + green check | "Copied to clipboard" + `Paste anywhere with Ctrl+V` | green border + glow |
| **No speech** | empty transcript | warm amber gradient + alert | "No speech detected" + retry hint | amber border |
| **Mic error** | device/stream failure | warm amber gradient + alert | "Microphone unavailable" + settings hint | amber border |

*(Colors above describe the default light theme; the dark theme keeps the original emerald/teal-on-glass palette.)*

**Motion**
- Recording: ring pulse `1.7s` ease-out; 24 bars, `3 × 28`, staggered `0.72–1.11s` alternate.
- Processing: conic teal spinner `1.05s` linear.
- Polishing: shimmer sweep `1.7s` across the title.
- Done/Copied auto-returns to Idle after ~1.6 s.
- Respects `prefers-reduced-motion`.

**Interactive demo on the page**
- Press `Alt+X` or click the mic → start → stop → transcribing (1.15 s) → polishing (1.15 s) → done → idle.
- State chips jump straight to any state.
- All gallery pills are static copies of the same component (`data-state="…"` drives everything through CSS).

---

## 2. Settings window (`settings.html`)

**Idea:** a real desktop-app layout — 980 × 700 with a left sidebar, a scrollable content column, and a persistent footer with Save/Cancel. Everything the app can configure is in one of five tabs.

| Tab | Contains |
|---|---|
| **General** | Auto-paste at cursor, Keep overlay on top, Launch at Windows startup, Aggressive filler removal (row + toggle cards) |
| **Transcription** | Speech model select (grouped English-only / Multilingual / Distil) with live meta chips (language support, size, speed); Spoken language segmented control (English / हिन्दी / Auto-detect) with an amber warning when an `.en` model is paired with हिन्दी |
| **Input** | Hotkey preset select + tactile keycap preview strip; Microphone select + animated input-level meter |
| **AI Polish** | Master toggle; 2×2 Engine cards (Auto, Ollama, Bundled, Off); 2×2 Model cards (Phi-3 Mini default, Llama 3.2 1B, Llama 3.2 3B, Gemma 2 2B) with size/speed tags; contextual note per engine |
| **About** | App card + version chip, local data files (`~\.dictation`), danger-zone Uninstall card |

**Mock interactions that actually work**
- Sun/moon toggle in the title bar switches the whole window between light and dark instantly.
- Sidebar switches tabs; deep links via hash.
- Switches are real checkboxes; selects are real `<select>` elements.
- Language buttons are a segmented `aria-pressed` group.
- Engine cards are single-select; model cards are single-select.
- Engine = **Bundled** disables Gemma 2 2B (Ollama-only) and falls back to Phi-3 Mini if it was selected.
- Engine = **Off** dims the model grid and updates the note.
- AI polish master toggle off dims and disables the whole engine/model area (`inert`) and says so.
- Any change shows "Unsaved changes — save to apply." in the footer.
- **Save** (or `Ctrl+S`) shows an inline "Saved ✓" + toast and snapshots the form; **Cancel** restores the last saved snapshot and shows "Changes discarded".
- Uninstall button only fires a "preview only" toast.
- Transcription meta chips update from a local model table; हिन्दी + English-only model shows the warning callout (same rule as the current app).

**Deliberate design choices**
- **Sidebar instead of one long scroll:** stops the old 440 × 560 window from becoming an endless column as options grow.
- **Cards over bare rows:** each setting gets an icon, a title and a one-line why; grouped in rounded cards.
- **Engine + model as visible cards:** current mode/model are obvious without opening a dropdown; Gemini/Ollama constraints can be shown inline.
- **Global Save/Cancel stays pinned:** no hunting for the button; the footer also carries the "restart needed" note.
- **Privacy is part of the chrome:** "100% local" card in the sidebar + contextual callouts.

---

## 3. Shared design tokens

Both themes share the same structure; only color changes. **Light is the default.**

### Light — "Bright glass" (default)

| Token | Value | Use |
|---|---|---|
| `--accent` | `#10B981` | Primary brand, switches, selected states |
| `--accent-deep` | `#059669` | Button gradients, active nav icon, eyebrow text |
| `--sky` | `#0EA5E9` | Gradient partner (brand mark, mic, progress), multilingual chips |
| `--teal` (processing) | `#6366F1` → `#0EA5E9` | Processing spinner, transcribing/polishing cues |
| `--danger` | `#FF5C6C` | Recording state, danger zone |
| `--amber` | `#F59E0B` | Warnings, no-speech/error state |
| Canvas | `#F4F8FC` + mint / sky / lilac / peach radial washes | Page backdrop |
| Window / panels | `#FFFFFF` → `#F8FBFE` | Settings frame, content column |
| Sidebar | `#F8FBFE` → `#F0F7FB` | Settings sidebar |
| Card surface | `#FFFFFF` at ~84% + `rgba(15,23,42,.08)` border | Cards, tiles, mode/model choices |
| Selected tint | `#D1FAE5` + `rgba(16,185,129,.48)` border | Active segments, chosen engine/model |
| Glass fill (pill) | `#FFFFFF` at 92→74% + `blur(24px) saturate(160%)` | Overlay pill |
| Hairline | `rgba(15,23,42,.06–.08)` | Borders, dividers |
| Text | `#0F172A` / `#64748B` / `#7B8A9E` | Primary / secondary / faint |

### Dark — "Ember glass" (alternate, original)

| Token | Value | Use |
|---|---|---|
| `--accent` | `#3DDC97` | Primary brand, switches, selected states, idle mic |
| `--accent-deep` | `#10B981` | Button/icon gradients |
| `--teal` | `#5EEAD4` | Processing states, spinner, multilingual chips |
| `--danger` | `#FF6B6B` | Recording state, danger zone |
| `--amber` | `#FFB454` | Warnings, no-speech/error state |
| Window surface | `#0F141A` → `#0B0F14` | Settings frame / sidebar |
| Card surface | `rgba(255,255,255,.024)` + `rgba(255,255,255,.075)` border | Cards, tiles |
| Glass fill (pill) | `#0D1117` at ~86% + `blur(24px) saturate(160%)` | Overlay pill |
| Hairline | `rgba(255,255,255,.08–.12)` | Borders, dividers |
| Text | `#F2F6FA` / `#8E9AAB` / `#5F6B7B` | Primary / secondary / faint |

### Shared

| Token | Value | Use |
|---|---|---|
| Font | Segoe UI Variable → Segoe UI, Inter, system-ui | Windows-native feel, no webfonts needed |
| Mono | Cascadia Code / Consolas | Timer, paths, model names, code |
| Radii | pill `35`, cards `14`, controls `10–12`, chips/badges `999` | |
| Gradients | emerald `#14D49A` → sky `#0EA5E9`; sky `#38BDF8` → indigo `#6366F1`; coral `#FF8A75` → `#FF3D71`; amber `#FDE68A` → `#FDBA74` | Mic button, recording, processing, warnings |

No external assets: all icons are inline SVG (1.8 px stroke, round caps), the waveform/meter bars are generated by a few lines of JS, and both pages are self-contained so they work offline.

How the toggle works in the mockups: each page keeps the dark CSS as its base and holds the light overrides in `<style id="theme-light">`; switching themes flips `document.documentElement.dataset.theme` and sets `theme-light.disabled = true` in dark mode. The early inline script in `<head>` restores the stored choice before first paint, so there is no flash.

---

## 4. Ported to the Python app

Both mockups are now implemented in the real Tk/customtkinter app (`main.py`). How the web-only effects map to native:

| Web mockup | Native implementation |
|---|---|
| `backdrop-filter: blur()` pill | Pill is 384 × 70 logical, DPI-scaled (480 × 88 at 125% scaling), layered `-alpha` translucency plus a rounded window region (`CreateRoundRectRgn`) applied in `show()` once the native window is mapped; the glass gradient/border is a cached PIL image. (Acrylic accent is not used — with layered alpha it adds no blur and draws a stray line along the left edge on Windows 11.) |
| Theme switch (sun/moon, `localStorage zk-theme`) | `PALETTES['light' \| 'dark']` dicts in the toolkit + `ctk.set_appearance_mode()`; persisted as `theme` in `config.json`; toggle in the Settings top bar and the tray menu. Switching rebuilds Settings in place, keeping the active tab, unsaved edits and dirty state |
| Inline SVG icons | Drawn in code with PIL (`_pil_icon`) — no asset files, safe for a one-file PyInstaller build |
| Rounded pill + border glow | Rounded region + cached PIL pill image per state with a 1–2 px accent border; colours come from the active palette |
| 24-bar waveform | 24 canvas lines updated by the existing 60 ms overlay tick; RMS of the recorder's rolling audio buffer (`rec.wave_audio`), smoothed between frames |
| CSS state transitions | `ZeroKeysOverlay.set_status()` swaps cached PIL images/colours; Done/Copied auto-return to Idle after ~1.7 s; No speech / mic error / transcription error after 3–3.8 s |
| Sidebar settings | Fixed 228 px logical sidebar (`CTkFrame`) + `CTkScrollableFrame` content + pinned footer with Cancel / Save changes. Only Transcription and AI Polish scroll at 980 × 700 |
| Toggles / selects / segmented | Canvas `_Toggle` (correct in both themes), `CTkComboBox` wrapped in a bordered frame with a PIL chevron replacing CTk's default arrow, segmented language control built from `CTkButton`s |
| Engine/model cards | Clickable `CTkFrame` cards; selected = accent border + tint + radio mark. Bundled disables Gemma 2 2B and coerces it to Phi-3 Mini; Off or polish-off dims the body and ignores clicks |
| Toast | Borderless topmost `Toplevel` with a rounded window region and a PIL pill, top-centre of the window; auto-hides after ~2.3 s |
| Fonts | Segoe UI / Segoe UI Semibold, Cascadia Code / Consolas for timers and paths |

Decisions on the original open questions:

1. **Theme** — ship both themes, default **light**, toggle in Settings + tray; saved per user.
2. **Pill size** — 384 × 70 logical, scaled with the system DPI.
3. **AI polish default** — stays **OFF** (existing default) so first runs don't trigger surprise model downloads; the full engine/model cards appear as soon as it's enabled.
4. **Hotkey editing** — presets-only select with live keycap preview; a custom hotkey already stored in `config.json` is kept and shown as "Custom".
5. **Copy wording / transient** — Done/Copied return to Idle after ~1.7 s (as in the mockup); warnings/errors stay 3–3.8 s.

Behaviour notes:

- **Save** (button or `Ctrl+S`) writes all fields, applies autostart, calls `reload()` (hotkey, microphone, language, topmost and autostart apply immediately; the speech model applies on next start as the footer says), keeps the window open, flashes "Saved ✓" for 1.5 s and shows the toast. **Cancel / X** discards unsaved edits and hides the window; the theme choice sticks because appearance applies immediately.
- **Hindi warning** is an inline callout in the Transcription tab (no popup). Unknown/unsupported values are normalised on save exactly like the original app.
- **Overlay topmost** is suppressed while Settings is open so the overlay can't cover the footer or toast; it is restored on close according to "Keep overlay on top".
- Everything else — tray, hotkey flow, recording/transcription/polish pipeline, learned words, uninstall, single-instance guard — is unchanged.
