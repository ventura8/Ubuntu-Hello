# Ubuntu Hello — AI Agent Workspace Guidelines

System-level guidelines, architectural principles, coding standards, and safety rules for AI coding agents working in the **Ubuntu Hello** codebase.

Related docs:

- [docs/INSTRUCTIONS.md](docs/INSTRUCTIONS.md) — setup, build, extend, debug
- [docs/architecture/README.md](docs/architecture/README.md) — component deep dive
- [docs/SECURITY.md](docs/SECURITY.md) — threat model and mitigations
- [`.agents/skills/`](.agents/skills/) — focused runbooks (`SKILL.md` per workflow)

Thin tool adapters (do not duplicate this file): [CLAUDE.md](CLAUDE.md), [GEMINI.md](GEMINI.md), [`.github/copilot-instructions.md`](.github/copilot-instructions.md), [`.cursor/rules/ubuntu-hello-agents.mdc`](.cursor/rules/ubuntu-hello-agents.mdc).

---

## 1. Project DNA & Context

* **What is Ubuntu Hello?**
  Ubuntu Hello is a Windows Hello™-style facial authentication system for Linux. It integrates with PAM (Pluggable Authentication Module) to authorize users for `sudo`, screen unlocks, login managers (e.g., GDM), `su`, and graphical authentication requests (via Polkit).
* **Historical Context**: The project was rebranded from *Howdy*. Ensure all references, variables, packages, and system files use the prefix/name `ubuntu-hello` or `ubuntu_hello`. Do **not** use the old name.
* **Target OS**: Fixed current version is **Ubuntu 26.04 (resolute)**. Compatible with other modern Debian-based and Arch-based Linux distributions, but agents must treat 26.04/resolute as the project baseline (do not mix older codenames such as Plucky into docs or CI). Ubuntu **22.04 (jammy)** is the oldest supported release: the PPA builds it and the `jammy` compat cell tests it (see §4.2).
* **Supported desktops**: GNOME, KDE/Plasma, XFCE, Cinnamon, MATE, Budgie, LXQt. Face auth via `common-auth` is DE-agnostic; login wallet auto-unlock depends on PAM consumers of `PAM_AUTHTOK` (primarily `pam_gnome_keyring` and `pam_kwallet5`).
* **Core Goal**: Secure, reliable, and smooth facial authentication.

---

## 2. High-Level Component Architecture

AI agents must understand the relationships and communication channels between the project's core modules:

```mermaid
sequenceDiagram
    autonumber
    actor User as User
    participant PAM as PAM Service (sudo/gdm)
    participant C++ as pam_ubuntu_hello.so (C++)
    participant Python as compare.py (Python Engine)
    participant GTK as ubuntu-hello-gtk (Overlay UI)
    participant Cam as Video Capture Device

    User->>PAM: Invokes Auth Command (e.g., sudo)
    PAM->>C++: pam_sm_authenticate()
    activate C++
        Note over C++: Check lid state, SSH,<br/>config, and face-skip marker
        C++->>Python: Spawn compare.py in new process group (posix_spawn, minimal env)
        activate Python
        Python->>GTK: Spawn ubuntu-hello-gtk --start-auth-ui
        activate GTK
        GTK->>User: Display "Starting up..." overlay
        Python->>Cam: Open camera (OpenCV / FFmpeg / pyv4l2)
        activate Cam
        Cam-->>Python: Grab video frames
        deactivate Cam
        Note over Python: Face Detection &<br/>ResNet Recognition
        Python->>GTK: Write IPC status via stdin (e.g., "M=Identifying...")
        GTK->>User: Display "Identifying you..."
        
        rect rgb(240, 240, 240)
        Note over Python: If Match Succeeded & Rubberstamps Enabled
        Python->>Python: Run Rubberstamps (e.g., nod liveness check)
        Python->>GTK: Write rubberstamp prompt (e.g., "M=Nod to confirm")
        GTK->>User: Show rubberstamp confirmation request
        end

        Python-->>C++: Exit status (0 = success, other = error)
        Note over Python: cleanup() releases camera<br/>and terminates GTK (also on SIGTERM)
        deactivate Python
        deactivate GTK
        
        alt Match Succeeded (Exit 0)
        C++-->>PAM: Return PAM_SUCCESS (clear face-skip)
        PAM-->>User: Grant authentication
        else Match Failed or Timed Out
        Note over C++: Lock/screensaver: set face-skip marker;<br/>password workaround if enabled
        C++-->>PAM: Return PAM_AUTH_ERR / IGNORE
        PAM-->>User: Fallback to Password Prompt
        else Password wins first (cancel; workaround only)
        C++->>Python: SIGTERM process group (then SIGKILL if needed)
        end
        deactivate C++
```

### Lifecycle notes (agents must preserve)

* **compare.py owns GTK**: The overlay is a child of `compare.py`, not of the PAM module. On cancel, PAM signals the **compare process group** (`kill(-pid, SIGTERM)` → wait → `SIGKILL`) so the overlay is not orphaned.
* **Auth notifications**: `compare.py` creates an `AuthNotifier` (`notify.py`) after reading the config, calls `start()` once the camera is open (async thread, never blocks the scan) and updates the same card on success / timeout (`exit 11`) / too dark (`exit 13`) / SIGTERM (`cancelled`, from `_signal_exit` before `os._exit(12)`). All calls go through `_notify()` which swallows every exception — a notification failure must never change an auth result. Polkit ≥ 126 sandboxing note: the helper drop-in (see `install.sh` / `package-configure.sh` / `install_config.py`) must also allow `char-tpm`, `/dev/tpm0` and `ReadWritePaths=/etc/ubuntu-hello/tpm-keys`, or TPM-sealed keyring unlock fails only under polkit (`DevicePolicy=strict` + `ProtectSystem=strict`) while working at GDM. It must also set **`ProtectHome=tmpfs` + `BindReadOnlyPaths=-/run/user`** — `ProtectHome=yes` hides `/run/user`, i.e. the user's session bus, so no desktop notification can be delivered from a polkit prompt (Settings app, App Center, `pkexec`); `tmpfs` keeps `/home`/`/root` empty inside the unit and only the runtime dir is bound back (never `read-only`/`no`: that exposed every home tree to the root helper — security review) — and `ReadWritePaths=-/run/ubuntu-hello` for the root-only notification-id state; `ubuntu-hello/tmpfiles.d/ubuntu-hello.conf` creates `/run/ubuntu-hello{,/notify}` at boot.
* **SIGTERM cleanup**: `compare.py` registers `SIGTERM`/`SIGINT` handlers that `release()` the camera and terminate/wait GTK, then `os._exit(12)`. Default SIGTERM does **not** run `atexit`. `compare.py` also sets `PR_SET_PDEATHSIG` so orphans die if the PAM worker exits.
* **Skip-after-failure**: On legacy lock PAM services matching `*screensaver*`, a completed non-zero compare exit sets `/run/ubuntu-hello/face-skip/<user>`; the next identify returns `PAM_AUTHINFO_UNAVAIL` (no camera). Cleared on face success and in `pam_sm_setcred`. **GNOME lock uses `gdm-password` (same as login) — skip is not applied there**, so Esc→Enter can retry face. Config: `core.skip_face_after_failure` (default `true`). Does not apply to `sudo`/polkit.
* **Session-idle self-abort (best-effort, does NOT cover GNOME/GDM's Esc)**: `compare.py` runs a daemon thread (`_watch_session_idle`) that polls its own login1 session's `IdleHint` via `busctl` (`Manager.GetSessionByPID` → `Session.IdleHint`) roughly twice a second. `_session_idle_hint()` only accepts exactly `b true`/`b false` from `busctl`; anything else (malformed output, an unexpected D-Bus type) is treated as undetermined, never as `true` — a false positive would abort a legitimate scan. The watcher is **edge-triggered**: it requires an observed `false` reading before treating a later `true` as a cancel signal, because waking a lock screen commonly starts a new auth attempt *while* `IdleHint` is still `true` from before (cleared only on successful unlock) — aborting on that initial reading would reject the normal wake-and-unlock case. On a genuine `false → true` transition it sends the process `SIGTERM` (`os.kill(os.getpid(), SIGTERM)`) rather than calling `cleanup()` directly from this thread — `cleanup()` touches `video_capture`/`gtk_proc`, which the main thread may be using concurrently, so cleanup must run through the existing main-thread `_signal_exit` handler (Python always delivers registered signal handlers on the main thread) instead of racing it. This is `compare.py` deciding to bail out on its own — it does **not** touch PAM-level password watching or `ask_pass`, so it is orthogonal to the hard rule below and does not need `workaround` set. Fails open: `_session_idle_hint()` returning `None` a few times in a row stops the watcher with no effect on the scan. Config: `core.abort_on_session_idle` (default `true`). Tests: `tests/test_compare_cleanup.py`.
  > [!NOTE]
  > **Live-verified limitation (GNOME/GDM, 2026-08-24):** captured the full D-Bus traffic (both system and session buses) across a real Esc-at-lock-screen repro. `logind`'s `IdleHint` never transitioned; neither did `org.freedesktop.portal.Inhibit`'s `screensaver-active`, nor `org.gnome.ScreenSaver.ActiveChanged` (the session stays "active"/locked the whole time — Esc only toggles GNOME Shell's internal password-prompt-vs-clock sub-view, which exposes no external signal found so far). `org.gnome.ScreenSaver.WakeUpScreen` / `Mutter.IdleMonitor` watches *do* fire on Esc, but also on any ordinary interaction (typing, mouse move), so using them risks aborting a legitimate in-progress scan — not used for that reason. Net effect: on GNOME/GDM this watcher is currently a **dormant no-op** for the Esc case specifically; it remains enabled because it is harmless (fails open) and may still help on desktop environments where `IdleHint` genuinely reflects UI state. Do not claim this "fixes" Esc-at-GNOME-lock without new evidence.

> [!CAUTION]
> **HARD RULE — greeter `pam_get_authtok` / `workaround=off` (do not regress)**
>
> Concurrent password watching is **only** allowed when `core.workaround` is `input` or `native`:
>
> ```text
> ask_pass = ask_auth_tok && (workaround != Workaround::Off);
> ```
>
> **Forbidden** (locks users out of GDM):
> - `ask_pass = … || is_greeter_service(…)` when `workaround=off`
> - Installing a custom `PAM_CONV` wrapper on greeters to “defer camera until password prompt”
> - Calling `pam_get_authtok` on `gdm-password` / login greeters solely to detect Esc
>
> **Symptom if violated:** user picks an account on the GDM user-selection screen and is immediately thrown back (login screen never sticks).
>
> Esc→lock-shield camera leftovers are **not** an excuse to break greeter login via the PAM-side mechanisms above. Keep `workaround=off` sequential on greeters; use process-group SIGTERM + `PR_SET_PDEATHSIG`, or `compare.py`'s own session-idle self-abort above, for cleanup — never a PAM-level password-watch widening.

### IPC Protocol (Python Engine to GTK UI)

The python matching engine (`compare.py`) writes commands to the GTK overlay's standard input:

* `M=<text>`: Updates main prompt text (e.g. `M=Identifying...`).
* `S=<text>`: Updates subtext.

### Localization (gettext)

* **Default Automatic**: UI language follows `LANG` / `LANGUAGE` / `LC_*` (via `setlocale` + gettext) unless the user picks an explicit language in Settings.
* **Optional Settings override**: Settings → **Language** tab combo (Automatic always first + English + Whisper codes). Combo labels use **Babel/CLDR** names in the active UI language (`python3-babel`), with each language’s **native name in parentheses** when it differs (e.g. `German (Deutsch)`). Persists to `~/.config/ubuntu-hello/preferences.ini` (`[ui] language=auto|<code>`). Python `i18n` (CLI / GTK / compare) reads this before UI load; **PAM stays on the system/session locale** and does not read the preference file. Language changes apply **instantly** (reinstall gettext + rebuild the Builder UI in-process; no restart). CLI/compare pick up the preference on next process start. No `--lang` and no `config.ini` language key.
* **Settings search**: native `Gtk.SearchEntry` on the **left** of the header bar with **fuzzy** match (`difflib.SequenceMatcher` + casefolded subsequence via `search_fuzzy.py`; no extra deps) over currently displayed (translated) labels; hide non-matches; clear restores all; switches to the best-scoring tab. **About** / **Language** / **Video** are whole-page matches; tab switches reveal the page so Video cannot stay blank after an unrelated search. Rebuild haystacks after language switch.
* **Native multi-DE Settings**: `ubuntu-hello-gtk` is **GTK 4 + GtkBuilder `.ui`** (`main.ui`, `onboarding.ui`; no Glade, no libadwaita) with stock widgets, `gtk4compat.py` for the removed GTK 3 APIs (`Gtk.main`, `Dialog.run`, `get_children`, `connect_signals`) and `theme_detect.py` on **GNOME, KDE/Plasma, XFCE, Cinnamon, MATE, Budgie, LXQt** (Ubuntu 26.04). Runtime dep is `gir1.2-gtk-4.0` / `gtk4` everywhere (deb, RPM, Arch, snap, AppImage/Flatpak host install). Validate edited `.ui` with `gtk4-builder-tool validate`; radio choices are `GtkCheckButton` + `group`. **No GTK 4.10-deprecated widgets** (`tests/test_no_deprecated_gtk.py` fails the build): use `Gtk.DropDown` via `gtk4compat.dropdown()`, `Gtk.ColumnView` via `gtk4compat.ColumnList`, `gtk4compat.alert()` (AlertDialog) / `gtk4compat.PromptWindow` instead of MessageDialog/Dialog, a `Gtk.Revealer` banner instead of InfoBar. **Never destroy and recreate the Settings toplevel** (language switch transplants content into the existing `Gtk.Window`; recreating it crashed mutter 50 and logged the user out) and never `set_visible(True)` on a `Gtk.Popover`/`Gtk.Native` subtree (maps a grabbing popup). Verify Wayland-specific behaviour on a headless compositor: `mutter --headless --wayland --no-x11 --wayland-display=<name> --virtual-monitor 1280x900` then run the E2E with `WAYLAND_DISPLAY=<name> GDK_BACKEND=wayland`. Page idiom for every wizard slide / Settings tab: symbolic glyph → title (`.uh-page-title`, scale 1.4 bold) → dimmed hint (`.uh-page-hint`, ≤60 chars wide) → content, groups in `.uh-card`; no hard-coded fonts or colours in CSS/UI. Do not rewrite as web/Electron and do not reintroduce GTK 3 APIs. CI compat = package/build **and** Settings E2E (`UH_REAL_GTK=1` + xvfb) in every `UH_CI_DE` cell; also smoke-check theme/layout/search/language/polkit on those DEs.
* Domains: `ubuntu-hello` (PAM + core Python), `ubuntu-hello-gtk` (GTK Python + Builder `.ui` + desktop). Catalogs install under `$prefix/share/locale/<lang>/LC_MESSAGES/`.
* Language set: [`po/whisper-languages.txt`](po/whisper-languages.txt) (Whisper codes, omit `en`); keep each `LINGUAS` in sync via [`scripts/i18n-update.sh`](scripts/i18n-update.sh).
* **Always update translations (mandatory)**: whenever you add, change, or remove a **translatable** string (`_()`, `S()`, Glade `translatable="yes"`, desktop `Name`/`Comment`/`Keywords`), you must refresh **both** domains and fill **every** Whisper language in the **same change set**. Do not leave empty `msgstr`, fuzzy leftovers, or English-only gaps. Workflow: `./scripts/i18n-update.sh` → update/fill packs under `scripts/i18n_fill_data/` as needed → `python3 scripts/i18n-fill-translations.py` → confirm no missing translations (see [`.agents/skills/i18n/SKILL.md`](.agents/skills/i18n/SKILL.md)).
* Catalogs ship with filled `msgstr` for all Whisper languages (apply via `scripts/i18n-fill-translations.py` / packs under `scripts/i18n_fill_data/`); empty `msgstr` only as a brief in-progress state while filling in that same change — never commit or ship with missing translations. Polkit XML gettext is a follow-up.
* Best practices: whole sentences; printf `%s`/`%d` for PAM/shared C strings; `set_translation_domain` before Glade load; UTF-8 codeset; do not mark syslog/debug-only strings. See [`.agents/skills/i18n/SKILL.md`](.agents/skills/i18n/SKILL.md).
* Test: Settings Language **or** (with Automatic) `LANG=ro_RO.UTF-8 LANGUAGE=ro ubuntu-hello …` / DE system language — spot-check non-English UI.

---

## 3. Directory Layout Reference

Ensure files are modified or added in their appropriate structural directories:

| Path | Purpose / Description |
|---|---|
| `AGENTS.md` | Agent workspace guidelines (this file). |
| `VERSION` | **Single source of truth** for the project semver (`N.N.N`). Meson, PKGBUILD, i18n, tests, and CLI/GTK fallbacks read this file — do not duplicate the number in those consumers. |
| `.agents/skills/` | Focused skill runbooks (`*/SKILL.md`). |
| `docs/INSTRUCTIONS.md` | Contributor setup, build, extend, debug. |
| `docs/architecture/README.md` | Architecture deep dive. |
| `docs/SECURITY.md` | Security architecture and threat model. |
| `docs/releases/` | Per-version release notes + GitHub descriptions (`vX.Y.Z.md`, `vX.Y.Z_github_description.md`). Authored via `.agents/skills/release`. |
| `ubuntu-hello/src/pam/` | C++ PAM module (`main.cc`, `enter_device.cc`, `face_skip.*`, AES-GCM helpers). Spawns compare in a process group; after face success, sets `PAM_AUTHTOK` for downstream keyring/wallet modules. |
| `ubuntu-hello/src/cli/` | Command line subcommands (`add`, `clear`, `config`, `disable`, `list`, `remove`, `test`, `snapshot`, `keyring`). |
| `ubuntu-hello/src/wallet_backend.py` | Labels session wallet backend (`gnome-keyring`, `kwallet`, or `none`) from desktop env; does not change sealed credential format. |
| `ubuntu-hello/src/keyring_restore.py` | Unseals SUW login passwords and restores the OS wallet master password on uninstall / `ubuntu-hello keyring restore`. |
| `ubuntu-hello/src/notify.py` | Desktop notification per face-auth attempt (`org.freedesktop.Notifications` via absolute `/usr/bin/gdbus`, sent on the **target user's** session bus by dropping root to that uid). One card, **updated in place** (`replaces_id`): "Looking for your face…" → recognized / not recognized / too dark, with certainty-vs-threshold, frames, fps, dark-skipped, elapsed; `[notifications] details = true` appends pid/euid/device/resolution/threshold/timeout/load. Best-effort: no session bus (greeter), missing gdbus, or a gdbus error just disables it for that run. **GNOME Shell 50 rules (read from the shell's own JS, verified live)**: the body is ONE line — the shell does `body.replace(/\n/g, ' ')` and the collapsed banner ellipsizes, so essentials first, diagnostics last; only `<b>/<i>/<u>` render. The in-progress card is `urgency=critical` because the shell never auto-hides (and auto-expands) critical banners — that is what keeps "Looking for your face…" up for the whole scan; the result update lowers urgency to normal/low which re-arms the 4 s auto-hide. `urgency=low` never banners at all. Never send `desktop-entry` (A/B: cards filed under the app never showed) — so per-app `force-expanded` is unavailable. No `transient` (failure cards must stay in the list). The id is persisted per user so consecutive attempts replace the same card — as root in the root-owned `/run/ubuntu-hello/notify/<uid>.id` (0700 dir verified with `lstat`, files opened `O_NOFOLLOW`, never `chown`ed: writing under the user's own `/run/user/<uid>` would let a planted symlink redirect root), for a user's own dry run in `$XDG_RUNTIME_DIR`. Privileges are dropped with `subprocess`'s `user=/group=/extra_groups=[]` (C-level), never `preexec_fn` (compare.py is multi-threaded). A detached `sleep; gdbus CloseNotification` helper (own session, as the user) removes the success card after `[notifications] success_linger` (3 s); the same helper armed by `start()` is a watchdog for a helper SIGKILLed mid-scan and is **killed** when a result card goes out. A `_finalized` flag under the lock stops a late in-progress card from overwriting a result. With rubberstamps enabled the success card is sent only after `rubberstamps.execute()` decided (exit 0), and exit 15 sends the `rejected` (liveness failed) card; the notifier is created before the model file is read so `no_model` (exit 10) is reachable. The PAM module forwards the PAM service as `compare.py` argv[2] (titles `Face recognized · sudo` / `authorization` / `screen unlock`) and the validated `LANG`/`LANGUAGE`/`LC_*` variables; `compare.py` then applies the target user's Settings language preference (`UH_TARGET_USER` → `i18n.reload_from_preferences()`; core `i18n._` resolves through the current catalog). Config `[notifications] enabled/sound/details/success_linger`. Tests: `tests/test_notify.py`. |
| `ubuntu-hello/src/install_config.py` | Meson install script: copy default `config.ini` into `/etc/ubuntu-hello` when missing (source installs). |
| `ubuntu-hello/src/config_ensure.py` | Recreate live `config.ini` from `/usr/share/ubuntu-hello/config.ini` when the file is missing (dpkg will not restore a deleted conffile after `apt remove`). |
| `ubuntu-hello/po/` | Core gettext domain `ubuntu-hello` (PAM `S()` + Python `_()`); `.pot`/`.po` committed, `.mo` built. |
| `ubuntu-hello/src/recorders/` | Camera capturing plugins (wrapper, ffmpeg, pyv4l2, cv2). |
| `ubuntu-hello/src/rubberstamps/` | Post-auth liveness check plugins (nose-tracking nod check). **Failure-mode names are inherited from Howdy and mean the opposite of what they look like**: `failsafe` = the check must pass, a timeout ABORTS authentication (fail closed); `faildeadly` = a timeout lets authentication THROUGH (fail open). Settings writes `failsafe`. The nod is detected from anchored nose displacement on the dominant axis, not a frame-to-frame delta (that was frame-rate dependent, and the detector finds a face in only ~28% of IR frames, so a late nod was missed). The challenge prompt is mirrored to the notification card: PAM's empty environment means the auth overlay can never open a display, so the overlay text alone is invisible. A stamp that raises DENIES under `failsafe`. |
| `ubuntu-hello-gtk/src/` | Administrative settings panel (`window.py`; Models tab reveals `single_model_infobar` while exactly one model is enrolled), setup wizard (`onboarding.py`), and overlay window (`authsticky.py`). Instant language rebuild + fuzzy search; `preferences.py` / `languages.py` / `search_fuzzy.py`. |
| `scripts/uh-apt-deps.sh` | Shared apt build/runtime deps for `install.sh` / `uninstall.sh` (GTK/Babel, multi-DE theme tools, wallet PAM, polkit). Records newly added packages under `/var/lib/ubuntu-hello/apt-packages-added.list` for clean removal (auto transitive deps allowed on uninstall; untracked manual packages refused; auto checks avoid `apt-mark \| grep -q` under pipefail and use `</dev/null` inside `while read` loops). |
| `ubuntu-hello-gtk/src/tab_security.py`, `[video] certainty` + `[video] confirmations` | Match strictness. `certainty` is a distance (lower = stricter); `confirmations` is how many **separate** frames must fall under it before the match is trusted. A scan takes dozens of independent looks, so accepting on the first frame under the bar decides on the minimum of many draws — one outlier frame used to be enough. Levels: Fast 3.5/2, Balanced 3.0/3, Secure 2.6/4 (default). **Do not tighten `certainty` from one measurement**: with a single enrolled model the distance to the same face drifts ~0.4 between lighting conditions, and a value fitted to one session stops recognising that same person in the next (1.8 matched zero frames after a light change; 2.0 failed 44% of simulated logins). Tighten via `confirmations` instead. The same numbers live in `ubuntu-hello-gtk/src/onboarding.py` and, for the install-time migration, `ubuntu-hello/src/install_config.py`. |
| `scripts/vm/`, `tests/vm/` | Booted-OS tier: a clean Ubuntu, Fedora or Arch cloud image under QEMU/KVM with an emulated TPM, scenarios run inside over SSH (`UH_VM=1 pytest tests/vm/`, ~20 min per distro). Covers what containers cannot: PAM as a login path (sudo and the greeter rule via `pam_probe.py`), the polkit helper sandbox and the TPM drop-in, reboot persistence (tmpfiles.d), install/reinstall/upgrade-from-previous-release/remove on a real root. Installs packages built from the tree (`UH_VM_PKG_DIR`) or the PPA's current build; CI runs a per-distro matrix on release branches and on demand. Never involves a real face. See the test-runner skill. |
| `tests/footage/` | Recorded-footage tier: `compare.py`'s real scan loop, the agreeing-frames gate and the nod stamp on frames from the real camera (`UH_REAL_DLIB=1 pytest tests/footage/`). The only automated coverage of the recognition decision; every other suite mocks dlib. Real clips and their extracted signals stay off the repository (a face, then its biometric template); CI runs the committed synthetic set. See the test-runner skill. |
| `ubuntu-hello/src/frame_text.py` | Draws text onto a video frame for the camera test and the snapshot. `cv2.putText` only has OpenCV's Hershey fonts, which are Latin-only strokes, so every translated overlay label rendered as question marks. Pure ASCII still goes through `cv2.putText` (identical pixels, no cost); anything else is drawn with a real font resolved by `fc-match` for that script, through Pillow (**`python3-pil`** is a runtime dep). Missing Pillow or font falls back to Hershey -- a label must never stop the camera test running. |
| `ubuntu-hello/src/enroll_capture.py`, `ubuntu-hello-gtk/src/enroll.py` | Guided multi-sample enrollment: `add` walks six poses (`GUIDE_STEPS`) and stores up to 13 descriptors per model, printing `@guide <pose>` / `@progress n/total`; `enroll.run_add()` streams that on a worker thread into the wizard / Settings prompts (never `subprocess.run` on the main loop) and `notify.EnrollNotifier` mirrors the prompt on a card under the camera. Descriptor index ≠ model index: always map via `enroll_capture.flatten_models()`. |
| `ubuntu-hello-gtk/src/theme_detect.py` (`ThemeWatcher`) | Live theme following when elevated: the desktop's change feed runs as the user (`gsettings monitor` / `xfconf-query -m`, KDE/LXQt `settings.ini` file monitors); `window.setup_theme()` starts one watcher whose callback is `window.apply_user_theme(user)`. Never use `Gio.Settings` for the user's theme as root (it reads root's empty dconf). |
| `ubuntu-hello-gtk/bin/run_after_install.py` | Post-install setup-wizard launcher (installed under `/usr/share/ubuntu-hello-gtk/`). Invoked by `install.sh` / `ubuntu-hello-gtk` dpkg postinst **only when no face models are enrolled** (not by meson). Forwards Wayland/X11 session env; single-flight lock; log/lock under `/run/ubuntu-hello/` (`O_NOFOLLOW`, not `/tmp`). |
| `ubuntu-hello-gtk/src/theme_detect.py` | Multi-DE dark/light theme detection (GNOME/KDE/XFCE/Cinnamon/MATE/Budgie/LXQt); used by `window.py` and `authsticky.py`. |
| `ubuntu-hello-gtk/po/` | GTK gettext domain `ubuntu-hello-gtk` (Python `_()`, Glade, desktop `merge_file`). |
| `po/whisper-languages.txt` | Canonical Whisper language codes (98, omit `en`); both `LINGUAS` files must match. |
| `scripts/i18n-update.sh` | Refresh `.pot`, `msgmerge` `.po`, assert `LINGUAS` ↔ Whisper list. |
| `scripts/i18n-lint.py` | Lint JSON packs + gettext `.po` (UTF-8/JSON, `msgfmt --check`, no empty/fuzzy `msgstr`, placeholder parity, fill-pack ↔ `.pot` / `_keys.json` completeness with no stale keys, ordered `packs/` ↔ keyed JSON, no English left in, no MT sentinels, literal command text / config keys / subcommand and product names kept verbatim). CI lint stage; pytest `test_all_translations_filled`. The literal list is also what `scripts/i18n_fill_data/mt_fill_all.py` protects during machine translation. |
| `scripts/no-suppressions-lint.py` | Fail if production/tests contain `NOLINT`, `# shellcheck disable`, `# noqa`, `# type: ignore`, `@pytest.mark.skip`/`xfail`, etc. CI lint stage; pytest `test_repo_has_no_suppressions`. |
| `scripts/i18n-fill-translations.py` | Apply filled JSON maps under `scripts/i18n_fill_data/` onto committed `.po` files. |
| `scripts/read-version.py` | Print semver from repo-root `VERSION` (used by Meson, PKGBUILD, i18n). |
| `scripts/package-configure.sh` | Shared post-install configure (models, permissions, config restore, PAM, polkit); installs pinned `dlib` via pip when missing on the live host (sets `CMAKE_POLICY_VERSION_MINIMUM=3.5` for modern CMake; marker for prerm). Sourced by deb/rpm/snap/AppImage/Flatpak hooks. |
| `scripts/package-gtk-onboard.sh` | Shared setup-wizard launcher when no face models enrolled. |
| `scripts/package-prerm.sh` | Shared removal steps (PAM, keyring restore, cleanup). |
| `scripts/release-{deb,rpm,arch,portable,common}.sh` | Local/tag-release packaging drivers; output under `artifacts/`. Arch/RPM source tarball packs the **working tree** (excludes build/cache), not `git archive HEAD`, so packaging CI sees bind-mount fixes. |
| `packaging/` | Non-deb release metadata: Arch PKGBUILD, Fedora/openSUSE RPM specs, Snap, AppImage, Flatpak manifests, file lists. |
| `debian/` | Debian packaging control, installation, and post-installation scripts. `ubuntu-hello.postinst` restores `/etc/ubuntu-hello/config.ini` from `/usr/share/ubuntu-hello/config.ini` when the conffile is missing after `apt remove` / reinstall. Build trees (`tmp/`, `.debhelper/`, staged `ubuntu-hello*/`, `*.substvars`) are gitignored. |
| `artifacts/` | Gitignored release build output (`.deb`, `.rpm`, `.pkg.tar.zst`, `.snap`, `.AppImage`, `.flatpak`, `SHA256SUMS`). Local Meson/CI/packaging staging is also gitignored: `build/`, `build-*/` (AppImage, Flatpak, `build-ci-*`, …), `builddir/`, `builddir-*/`. |
| `docker/` | CI, PPA, and release Dockerfiles (`Dockerfile.ci*`, `Dockerfile.ppa`, `Dockerfile.rpm.*`, `Dockerfile.arch`, `Dockerfile.release`, `Dockerfile.snap`, `Dockerfile.e2e.*` — clean images for portable-format E2E). Keep new Docker assets here — not at repo root. |
| `scripts/ppa-docker.sh` | PPA signed-source / binary helper inside `ubuntu-hello-ppa:26.04`. Uses `--sign-backend=gpg` + passphrase `gpg` wrapper (dpkg auto/Sequoia args break classic gpg). |
| `scripts/ci-docker.sh` | Stage runner; `UH_CI_STAGE=lint\|coverage\|compat` (+ `UH_CI_DE` for compat). BuildKit cache via `UH_CI_DOCKER_CACHE`. |
| `scripts/ci-pipeline.sh` | Full local gate: lint → coverage → compat matrix → packaging matrix (fail-fast between stages). |
| `scripts/ci-matrix.sh` | Launches **all** DE **compat** cells in parallel (never sequential). |
| `scripts/ci-packaging-matrix.sh` | Launches **all** packaging format cells in parallel (same `ci-packaging-cell.sh` as GHA). |
| `scripts/snap-store-setup.sh` | Interactive: signs in to the Snap Store, registers the snap name, stores CI credentials (limited to this snap) as GitHub secret `SNAPCRAFT_STORE_CREDENTIALS`. Re-run when they expire (one year). |
| `scripts/ci-packaging-cell.sh` | One format: build + smoke-verify + live E2E (shared by GHA `check.yml` and local pipeline). |
| `.github/workflows/check.yml` | GHA: **4 job definitions → 18 runners** (lint, coverage, 9× `compat` matrix — 8 DEs + Ubuntu 22.04 `jammy`, 7× `packaging` matrix) — no `needs` gates; packaging cells call `ci-packaging-cell.sh`; `concurrency` cancels stale runs on new PR/branch push; OSS up to **20 runners** (`max-parallel: 20` on both matrices). Local `./scripts/ci-pipeline.sh` fail-fast lint → coverage → compat → packaging. |
| `scripts/packaging-e2e-install.sh` | Live install E2E for built artifacts (PAM/`config.ini`; upgrade preserve + remove+reinstall). |
| `.github/workflows/release.yml` | GHA: on `v*` tag — PPA upload + parallel multi-format builds → GitHub Release with authored notes + `SHA256SUMS`. Then `publish-snap-store` uploads the Snap to the stable channel (fails red if the upload or `SNAPCRAFT_STORE_CREDENTIALS` fails). Per-format arch coverage and rationale: [`release-packaging` skill](.agents/skills/release-packaging/SKILL.md). |
| `logs/` | Agent progress + CI logs (`ci-lint.log`, `ci-coverage.log`, `ci-pipeline.log`, `ci-matrix/<de>.log`, `ci-packaging/<format>.log`). |

---

## 4. AI Coding Standards & Rules

### 4.1 C++ Implementation Guidelines

* Use **C++17** features for robust and clean code.
* Ensure all files conform to the project linter settings in `.clang-tidy`.
* Run background processes via safe subprocess spawning APIs (`posix_spawn` with an explicit minimal environment) rather than raw `fork()`/`exec()` or vulnerable `system()` shell-escapes.
* Always clean up file descriptors, allocated resources, and threads (`std::future` or `std::thread`).

### 4.2 Python Implementation Guidelines

* Target **Python 3.10+**, GTK **4.6+**, PyGObject **3.42+**, meson **0.61+** — Ubuntu 22.04 (jammy) is the oldest supported release (PPA + `jammy` compat cell). Newer GTK/PyGObject APIs go through a `gtk4compat` fallback; see [docs/INSTRUCTIONS.md](docs/INSTRUCTIONS.md) *Oldest supported release*.
* Adhere to PEP 8 spacing and structure conventions.
* Implement structured error handling; wrap OS level syscalls, subprocess executions, and file I/O operations in `try-except` blocks.
* Keep imports organized and avoid circular dependencies (e.g., import cli components dynamically in the router `cli.py`).

### 4.3 Security & Integrity Rules

* **Default-on Better Stack telemetry**: `ubuntu-hello/src/telemetry.py` sends only bounded, allowlisted datagrams to a service-owned local socket restricted to root and the `ubuntu-hello-telemetry` group. `telemetry_exporter.py` owns network delivery, with separate Logs and Errors destinations. Never perform network requests, SDK initialization, flushing, or retries in authentication processes. Never collect passwords, face images/descriptors/scores, usernames, argv, exception messages, locals, or arbitrary log text. Setup and verification: `docs/OBSERVABILITY.md`; the exporter service template ships under `/usr/share/ubuntu-hello/` and is enabled at host installation by `scripts/telemetry-service.sh`, which preserves config, disabled units and masks. Public ingestion-only keys ship in the config template; never ship management API tokens.

> [!CAUTION]
> The C++ PAM module and the comparison engine run with superuser (root) privileges. Security is paramount.

* **No Shell Arbitrary Code Execution**: Avoid executing shell strings. Use array/list-based subprocess invocations to prevent shell injection vectors.
* **Privilege Separation**: Keep system passwords, credentials, and facial models read-only and restricted to `root` or owners under `/etc/ubuntu-hello/`.
* **Resource Leak Prevention**: Ensure camera handles (`cv2.VideoCapture`), subprocesses, and shared memory pipes are explicitly closed/terminated in `finally` blocks.

### 4.4 Documentation & Comments

* Maintain documentation integrity. Keep existing comments and docstrings intact unless directly refactoring the referenced logic.
* Document any new class methods, rubberstamp plugins, or configuration options you add.

### 4.5 Lint and Test New or Changed Files (Mandatory)

> [!IMPORTANT]
> New or modified executable code must pass the same quality gates as the rest of the repo before the work is complete.

* **When adding or changing files**, run the applicable linters and tests in the **same change set** — do not defer lint/test fixes to CI or a follow-up.
* **By file type**:
  - **C++** (`*.cc`, `*.h`): meson/ninja build; clang-tidy (lint stage). New PAM/helpers: add or extend meson C++ tests when behavior is testable.
  - **Python** (`*.py`): `python3 -m py_compile` on touched modules; pytest under `tests/` when logic changes or new modules warrant coverage.
  - **Shell** (`scripts/*.sh`, packaging hooks): `shellcheck` where the lint stage applies; `scripts/no-suppressions-lint.py` forbids `# shellcheck disable` and other suppressions.
  - **All production + tests**: no `NOLINT` / `# noqa` / `# type: ignore` / `@pytest.mark.skip`/`xfail` (enforced by `scripts/no-suppressions-lint.py` in the lint stage).
  - **gettext / i18n**: see §4.7.0.
  - **Meson/build files**: confirm `meson setup` + `ninja` still succeed after edits.
* **New test files**: place under `tests/` using existing naming (`test_*.py`); wire C++ tests in meson when adding native tests.
* **Run order**: targeted checks first (e.g. `pytest tests/test_foo.py`, `python3 -m py_compile path/to/module.py`, a single meson test target), then broader gates for shared infrastructure (`UH_CI_STAGE=lint ./scripts/ci-docker.sh`, `UH_CI_STAGE=coverage ./scripts/ci-docker.sh`, or `./scripts/ci-pipeline.sh`). See [`.agents/skills/test-runner/SKILL.md`](.agents/skills/test-runner/SKILL.md) and [`.agents/skills/pipeline-runner/SKILL.md`](.agents/skills/pipeline-runner/SKILL.md).
* **Exceptions**: pure docs, release notes, or agent-only markdown with no executable code — lint/test not required unless translatable strings or i18n catalogs change.

### 4.6 Progress Visibility

* Always show what you are doing: prefer **printing/echoing progress to the terminal**, OR append lines under `logs/` at the repo root (e.g. `logs/aes-keyring-progress.log` or a general `logs/agent-progress.log`).
* Prefer `tee -a` (or equivalent) so the same progress line appears in both the terminal and the log when a feature-specific log is in use.
* Create `logs/` if missing. Do not leave long agent runs silent.
* See [logs/README.md](logs/README.md). Do **not** use other log roots for agent progress.

### 4.7 Always Update Agent Docs

* **Whenever you change any project files** (code, docs, config, tests, packaging, CI), also update the relevant agent guidance in the **same change set** so the next session has accurate context.
* Keep these in sync when behavior, paths, or workflows change:
  - [`AGENTS.md`](AGENTS.md) (this file — canonical)
  - [`.agents/skills/*/SKILL.md`](.agents/skills/)
  - [`docs/INSTRUCTIONS.md`](docs/INSTRUCTIONS.md)
  - [`docs/architecture/README.md`](docs/architecture/README.md)
  - Thin adapters if links/paths change: `CLAUDE.md`, `GEMINI.md`, `.github/copilot-instructions.md`, `.cursor/rules/ubuntu-hello-agents.mdc`
* Prefer one canonical body here; keep adapters short pointers (no divergent rule copies).
* Document new modules, paths, security properties, workflows, and conventions you introduce or change.
* CI/Docker/DE-matrix rules below are mandatory agent constraints; if you change images, scripts, or supported DEs, update **both** `AGENTS.md` and the affected skills (especially `ci-docker-matrix`) in the same change.

### 4.7.0 Always Update Translations (Mandatory)

> [!IMPORTANT]
> Changing a user-visible / gettext-marked string without updating **all** language catalogs is incomplete work.

* If you add, edit, or remove a translatable string in PAM/Python/Glade/desktop sources, **in the same change set**:
  1. Run `./scripts/i18n-update.sh` (refresh `.pot`, `msgmerge` every `.po`, assert `LINGUAS` ↔ Whisper list).
  2. Fill **every** Whisper language for new/changed msgids (`scripts/i18n-fill-translations.py` / `scripts/i18n_fill_data/`).
  3. Run `python3 scripts/i18n-lint.py` and verify **no** empty `msgstr` and **no** unresolved fuzzy entries remain for either domain before finishing.
* Do not ship English-only UI for non-`en` locales after a string change. Details: [`.agents/skills/i18n/SKILL.md`](.agents/skills/i18n/SKILL.md).

### 4.7.1 Keep the Repository Root Clean (Mandatory)

> [!IMPORTANT]
> Do **not** pile new top-level files at the repo root. Prefer existing folders (`docker/`, `scripts/`, `docs/`, `.agents/`, `.github/`, `ubuntu-hello/`, `ubuntu-hello-gtk/`, `debian/`, `tests/`, `logs/`, …).

* **Allowed root exceptions** that are intentionally single-purpose: `VERSION` (project semver SSOT), `meson.build` / `meson.options`, `install.sh` / `uninstall.sh`, `AGENTS.md` / adapter stubs, and similar long-standing entrypoints, plus `sonar-project.properties` (SonarQube Cloud requires it at the scanner base directory).
* **CI / Docker assets** live under **`docker/`** (e.g. `docker/Dockerfile.ci`, `docker/Dockerfile.ci.lint`, `docker/Dockerfile.ppa`) — never add new CI Dockerfiles at the repository root.
* **Scripts** stay under `scripts/`; **workflows** under `.github/workflows/`; **agent runbooks** under `.agents/skills/`.
* When relocating or introducing paths: **update agent MDs first** (this file + affected skills + `docs/INSTRUCTIONS.md` / architecture), **then** move/add files, **then** fix all script/workflow references in the same change set. Do not leave stale root copies.

### 4.7.2 Project Version — Single Source of Truth (Mandatory)

* The **only** shipping semver pin is the repo-root **`VERSION`** file (one `N.N.N` line).
* Read it via **`scripts/read-version.py`** (or by opening `VERSION` directly). Meson, Arch PKGBUILD, i18n tooling, and test mocks must **not** hardcode a duplicate version string.
* Bumping a release = write the new number to `VERSION`, add a `debian/changelog` top entry, and regenerate release docs. Do **not** hunt-and-replace version literals across Meson files.
* **User-facing version** (CLI `paths.version`, Settings / setup wizard via `version_display.py`): always `v` + VERSION. Until that tag exists, Meson may append `-dev` only — **never** embed `git describe` / older tags (e.g. do not show `v1.1.0-dev (v1.0.4-…)`).
* Historical `docs/releases/vX.Y.Z*.md` and older changelog entries may mention prior versions (e.g. `1.0.4`) — that is expected archive content.

### 4.8 CI / Docker / Desktop Matrix (Mandatory)

> [!IMPORTANT]
> Fixed OS version, split stages (lint / coverage / compat), and parallel per-DE compat images are hard rules for agents touching Docker or CI.

* **Base image always fixed**: every CI/PPA Dockerfile must use `FROM ubuntu:26.04` — the one exception is the `jammy` compat cell (`docker/Dockerfile.ci.jammy`, `FROM ubuntu:22.04`), which exists to test the oldest supported release. **Forbidden:** floating series tags, unpinned “current Ubuntu” aliases, or any dependency pin that uses the word `latest`.
* **Dockerfiles under `docker/`** (root stays clean): `docker/Dockerfile.ci.lint`, `docker/Dockerfile.ci.coverage`, `docker/Dockerfile.ci` (baseline compat), `docker/Dockerfile.ci.<de>`, `docker/Dockerfile.ppa`.
* **Three stages** (`UH_CI_STAGE`):
  * `lint` — `docker/Dockerfile.ci.lint` / `ubuntu-hello-ci-lint:26.04` / `build-ci-lint` — meson/ninja + clang-tidy + `py_compile` + `scripts/i18n-lint.py` (JSON + gettext `.po`) + `scripts/no-suppressions-lint.py` + `shellcheck` (packaging scripts)
  * `coverage` — `docker/Dockerfile.ci.coverage` / `ubuntu-hello-ci-coverage:26.04` / `build-ci-coverage` — meson/ninja + pytest coverage floors + meson C++ tests
  * `compat` — per-DE images under `docker/` — meson/ninja + `py_compile` + pytest (**no** cov floors) + meson C++ tests (**no** clang-tidy)
* **One Dockerfile + one image per DE** for compat — do **not** collapse DEs into a single ARG-switched Dockerfile. Prefer duplicated clear Dockerfiles. Do **not** fold lint/coverage back into every DE cell.
* **GHA check.yml parallelism**: **4** top-level jobs expand immediately to **18** runners (lint, coverage, 9× `compat` matrix — 8 DEs + Ubuntu 22.04 `jammy`, 7× `packaging` format matrix) to use OSS **20-runner** concurrency; **triggers**: `push` fires for **`master` only**, `pull_request` for every PR, plus `workflow_dispatch` — a same-repo PR branch is covered by its `pull_request` run, and firing `push` too doubled every run (the two events key the concurrency group differently, so neither cancelled the other); a branch with no PR yet needs `gh workflow run check.yml --ref <branch>`. **`concurrency.cancel-in-progress`** drops stale runs when the same PR or branch is pushed again; the packaging matrix skips **fork** `pull_request` events (`head.repo.full_name == github.repository`) and runs `scripts/ci-packaging-cell.sh` (build + smoke + live E2E); parallel cells share the bind mount — deb uses `override_dh_clean`, Flatpak stages under `UH_ARTIFACTS_DIR/.flatpak-work`. Local `./scripts/ci-pipeline.sh` fail-fast lint → coverage → compat → packaging (same cell script via `ci-packaging-matrix.sh`).
* **Compat matrix runs all DE cells in parallel** (local `scripts/ci-matrix.sh` and GHA `check.yml` `strategy.matrix` with `fail-fast: false`). **Never** serialize DE CI in one job or a sequential loop. Local parallel matrix sets `UH_CI_PARALLEL_BUILD=1`, which uses plain `docker build` (not buildx) so eight concurrent cells do not deadlock the shared buildx builder; lint/coverage still use buildx cache export when run alone.
* **Pinned CI deps** (explicit version tags/numbers only — never commit SHAs, never the `latest` alias):
  * GHA runners: `runs-on: ubuntu-26.04` (not a floating runner alias)
  * GHA actions: explicit tags (e.g. `actions/checkout@v7.0.1`, `docker/setup-buildx-action@v4.4.1`, `softprops/action-gh-release@v3.0.3`)
  * Docker base: `FROM ubuntu:26.04` (`jammy` cell: `ubuntu:22.04`); BuildKit frontend `# syntax=docker/dockerfile:1.28.0`
  * Pip in CI images: exact `==` pins (`pytest==9.2.0`, `pytest-cov==7.1.0`, `coverage==7.17.1`, `keyboard==0.13.5`). The `jammy` cell stays on `coverage==7.16.1`: 7.17 requires Python 3.11 and jammy ships 3.10.
  * Apt: distro-locked by the base image (`ubuntu:26.04`, `ubuntu:22.04` for `jammy`) — no unpinned `curl|bash` installers
* **Image tags** use an explicit version suffix (`ubuntu-hello-ci-lint:26.04`, `ubuntu-hello-ci-<de>:26.04`, `ubuntu-hello-ppa:26.04`) — never rely on Docker’s implicit `:latest` tag.
* **Caching** (speed only; never weakens gates): `DOCKER_BUILDKIT=1`; Dockerfiles use BuildKit apt/pip cache mounts; `scripts/ci-docker.sh` supports `UH_CI_DOCKER_CACHE=local|gha|none`, skips rebuild when the image label matches the Dockerfile digest (`UH_CI_FORCE_BUILD=1` to force). On local `buildx` failure, continue only if the loaded image’s digest label matches the current Dockerfile digest (cache-export flake after `--load`); otherwise retry without cache export — never continue on a stale pre-existing tag. GHA uses `docker/setup-buildx-action@v4.4.1` + `UH_CI_DOCKER_CACHE=gha` (`type=gha` scopes per stage/DE). Local cache dir: `.cache/docker-ci/` (gitignored via `.cache`).
* **Lint / coverage images**:

| `UH_CI_STAGE` | Dockerfile | Image tag | Build dir |
|---|---|---|---|
| `lint` | `docker/Dockerfile.ci.lint` | `ubuntu-hello-ci-lint:26.04` | `build-ci-lint` |
| `coverage` | `docker/Dockerfile.ci.coverage` | `ubuntu-hello-ci-coverage:26.04` | `build-ci-coverage` |

* **Compat DE cells** (Dockerfile → default image tag → build dir):

| `UH_CI_DE` | Dockerfile | Image tag | Build dir |
|---|---|---|---|
| `baseline` | `docker/Dockerfile.ci` | `ubuntu-hello-ci-baseline:26.04` | `build-ci-baseline` |
| `gnome` | `docker/Dockerfile.ci.gnome` | `ubuntu-hello-ci-gnome:26.04` | `build-ci-gnome` |
| `kde` | `docker/Dockerfile.ci.kde` | `ubuntu-hello-ci-kde:26.04` | `build-ci-kde` |
| `xfce` | `docker/Dockerfile.ci.xfce` | `ubuntu-hello-ci-xfce:26.04` | `build-ci-xfce` |
| `cinnamon` | `docker/Dockerfile.ci.cinnamon` | `ubuntu-hello-ci-cinnamon:26.04` | `build-ci-cinnamon` |
| `mate` | `docker/Dockerfile.ci.mate` | `ubuntu-hello-ci-mate:26.04` | `build-ci-mate` |
| `budgie` | `docker/Dockerfile.ci.budgie` | `ubuntu-hello-ci-budgie:26.04` | `build-ci-budgie` |
| `lxqt` | `docker/Dockerfile.ci.lxqt` | `ubuntu-hello-ci-lxqt:26.04` | `build-ci-lxqt` |
| `jammy` | `docker/Dockerfile.ci.jammy` (`FROM ubuntu:22.04`) | `ubuntu-hello-ci-jammy:22.04` | `build-ci-jammy` |

* **Scripts**: `UH_CI_STAGE=lint|coverage ./scripts/ci-docker.sh` for quality stages; `UH_CI_STAGE=compat UH_CI_DE=<de> ./scripts/ci-docker.sh` for one compat cell; `./scripts/ci-pipeline.sh` for the full fail-fast gate (lint → coverage → compat → packaging); `./scripts/ci-matrix.sh` for parallel compat only; `./scripts/ci-packaging-matrix.sh` for parallel packaging only; `./scripts/ci-packaging-cell.sh <format>` for one packaging format. `docker/Dockerfile.ppa` stays `ubuntu:26.04` only (no DE packaging matrix).
* **Pipeline fix-until-green** (see `.agents/skills/pipeline-runner/SKILL.md`): when running the CI gate, **fix all failures and re-run until every stage and DE cell is green**. Do **not** ignore warnings, add NOLINT suppressions, add `# shellcheck disable=…` (or `shellcheck -e`), add `# noqa` / `# type: ignore` / similar Python suppressions, disable checks, raise clang-tidy thresholds, lower coverage floors, or skip steps to paper over red CI. Fix the code so linters pass cleanly. Each stage/cell must keep fail-fast quality steps (`set -e`, clang-tidy `WarningsAsErrors`).
* **Packaging log scan (mandatory with pipeline-runner)**: after the packaging matrix (or any packaging cell), **read** `logs/ci-packaging/<format>.log` for **every** format — do not stop at `packaging cell OK` / exit 0. Hunt and **fix** meaningful `ERROR` / `WARNING` / `!!!` / `error:` lines that indicate broken product behavior (examples: missing `dlib`, failed model downloads, `ubuntu-hello … unrecognized arguments`, PAM module / configure failures). Benign noise (optional-deps advisories, expected “already exists, skipping”) can stay; anything that means face auth, uninstall/keyring restore, or install configure is wrong must be fixed and the affected cell(s) re-run before declaring the pipeline done.
* **SonarQube Cloud (mandatory for Python changes)**: static analysis runs locally via `./scripts/ci-sonar.sh`, and in CI as a **step inside the `coverage` job** of `check.yml` for pushes and same-repository pull requests (fork PRs are skipped — no secret). There is no separate `sonar` job. Both read the same `sonar-project.properties` (repo root — the scanner's mandated base dir).
  * **Local**: `SONAR_TOKEN=… ./scripts/ci-sonar.sh` (Docker `sonarsource/sonar-scanner-cli:12.3.1.4302_8.3.1`, version-pinned, never `:latest`). The token may instead live in `.sonar-token` at the repo root (**gitignored — never commit it**). `UH_SONAR_COVERAGE=1` refreshes coverage first. `./scripts/ci-sonar.sh --check-token` only validates the token; CI runs it just before the scan so an **expired or revoked token fails with a message naming the problem** rather than a generic scanner error.
  * **CI**: a step **inside the `coverage` job**, not a job of its own — `check.yml` allows no job dependency gates (all 18 runners start at once), and the Cobertura XML the scan uploads is written by the step just above it. That job's checkout therefore uses `fetch-depth: 0` (new-code attribution), and a `sudo chown` step between the Docker stage and the scan reclaims the workspace — the root-run Docker stage leaves root-owned `__pycache__/` and `build-ci-*/` dirs that the runner-user scan action cannot read (`AccessDeniedException`). Do not remove that step. Uses `SonarSource/sonarqube-scan-action@v8.4.1` — the action rather than `ci-sonar.sh` **only** because it derives PR-decoration parameters from the Actions context. Fork PRs are skipped (no `SONAR_TOKEN` secret).
  * **Coverage** reaches Sonar as `artifacts/coverage/coverage.xml`, written by `run_pytest_coverage` in `scripts/ci-docker.sh`. If you move that path, update `sonar-project.properties` and the CI artifact steps in the same change set.
  * **Fixing Sonar issues** follows §4.8 fix-until-green: fix the code. Do **not** add `# noqa`, `NOSONAR`, in-code suppressions, or SonarQube "won't fix"/"false positive" resolutions to clear a finding — `scripts/no-suppressions-lint.py` rejects the in-code forms outright.
* **Keyring / wallet**: face auth sets `PAM_AUTHTOK` for consumers such as `pam_gnome_keyring` and `pam_kwallet5`. UX/docs should mention login keyring **or** KWallet; use `wallet_backend.py` for backend labels and `theme_detect.py` for multi-DE theme probes. Do not invent a second sealed-blob format for KWallet. Uninstall / apt `prerm` runs `timeout 120 ubuntu-hello keyring restore --all` before deleting `/etc/ubuntu-hello` (re-assert sealed login password as wallet password when possible; never abort removal on restore failure). Bare `keyring restore` restores only the CLI-selected user (`-U`). `keyring repair` (CLI + Settings **Repair Keyring**, shown only when `login_keyring_locked()` is true) seals first, then renames `login.keyring` aside — never deletes it.

---

## 5. Standard Exit Code Mapping

When modifying the verification loop or PAM helper logic, match these standardized exit codes:

| Code | Value | Description |
|---|---|---|
| `0` | `EXIT_SUCCESS` | Authentication succeeded, face verified. |
| `10` | `NO_FACE_MODEL` | Facial models missing or empty. |
| `11` | `TIMEOUT_REACHED` | Recognition loop timed out without a match (clock starts after the first usable frame; see `video.acquisition_timeout`). |
| `12` | `INVALID_ARGUMENTS` / `ABORT` | Invalid CLI args, or compare aborted via SIGTERM/SIGINT after cleanup. |
| `13` | `TOO_DARK` | Camera frames stayed dark/black through the acquisition window. |
| `14` | `INVALID_DEVICE` | Could not capture frames from target webcam. |
| `15` | `RUBBERSTAMP_FAIL` | Face verified but liveness/rubberstamp check failed. |

Related PAM returns (not compare exit codes): `PAM_AUTHINFO_UNAVAIL` when face is skipped (disabled, SSH, lid closed, or greeter skip-after-failure marker).
