# Ubuntu Hello — Developer Instructions

Contributor and agent guide for building, extending, debugging, and running local CI for **Ubuntu Hello**.

Canonical agent rules: [AGENTS.md](../AGENTS.md). Architecture: [architecture/README.md](architecture/README.md). Skills: [`.agents/skills/`](../.agents/skills/). Thin tool adapters: [CLAUDE.md](../CLAUDE.md), [GEMINI.md](../GEMINI.md), [`.github/copilot-instructions.md`](../.github/copilot-instructions.md).

---

## 1. Directory Structure

```
├── AGENTS.md                  # Agent workspace guidelines
├── VERSION                    # Project semver (single source of truth)
├── .agents/skills/            # Focused skill runbooks (*/SKILL.md)
├── .clang-tidy                # C++ linter settings
├── meson.build                # Root build system (version from VERSION)
├── meson.options              # Build options (paths, dependencies)
├── install.sh / uninstall.sh  # Host install / uninstall scripts
├── scripts/
│   ├── ci-docker.sh           # Stage runner (UH_CI_STAGE=lint|coverage|compat)
│   ├── ci-pipeline.sh         # Full gate: lint → coverage → compat → packaging
│   ├── ci-matrix.sh           # Parallel DE compat cells
│   ├── ci-packaging-matrix.sh # Parallel packaging format cells (same as GHA)
│   ├── ci-packaging-cell.sh   # One packaging format: build + smoke + E2E
│   ├── read-version.py        # Print semver from VERSION
│   ├── i18n-update.sh         # Refresh gettext pots/po; assert LINGUAS
│   ├── i18n-lint.py           # Lint JSON packs + gettext .po catalogs
│   ├── i18n-fill-translations.py  # Apply JSON fill maps onto .po files
│   └── ppa-docker.sh          # PPA packaging Docker helper
├── po/
│   └── whisper-languages.txt  # Canonical Whisper codes for LINGUAS (omit en)
├── docker/                    # CI/PPA Dockerfiles (keep root clean)
│   ├── Dockerfile.ci.lint
│   ├── Dockerfile.ci.coverage
│   ├── Dockerfile.ci          # Baseline compat (FROM ubuntu:26.04)
│   ├── Dockerfile.ci.<de>     # Per-DE compat images
│   ├── Dockerfile.ci.jammy    # Ubuntu 22.04 compat cell (oldest supported release)
│   └── Dockerfile.ppa
├── logs/                      # Agent progress + CI stage/matrix logs
├── tests/                     # pytest + PAM C++ unit tests
├── docs/
│   ├── INSTRUCTIONS.md        # This file
│   ├── architecture/README.md
│   └── SECURITY.md
├── ubuntu-hello/              # Core backend module
│   ├── src/
│   │   ├── bin/               # /usr/bin/ubuntu-hello wrapper template
│   │   ├── cli/               # Subcommands (add, test, config, keyring, …)
│   │   ├── pam/               # C++ PAM module (main.cc, face_skip, AES-GCM)
│   │   ├── recorders/         # Camera plugins (ffmpeg, pyv4l2, cv2)
│   │   ├── rubberstamps/      # Post-auth hooks (nod, hotkey)
│   │   ├── cli.py             # CLI router
│   │   ├── compare.py         # Face verification engine
│   │   ├── config.ini         # Default configuration template (also installed to $datadir)
│   │   ├── config_ensure.py   # Restore live config.ini if the dpkg conffile is missing
│   │   ├── keyring_crypto.py  # UH1 AES-GCM helpers
│   │   ├── keyring_restore.py # Unseal + restore login wallet password
│   │   ├── notify.py          # Desktop notification per auth attempt (updated in place)
│   │   ├── wallet_backend.py  # gnome-keyring / kwallet / none labels
│   │   └── paths_factory.py
│   ├── po/                    # gettext domain ubuntu-hello
│   └── meson.build
└── ubuntu-hello-gtk/          # Graphical UI
    ├── src/
    │   ├── authsticky.py      # Floating auth overlay
    │   ├── window.py          # Admin / control panel
    │   ├── onboarding.py      # Setup wizard
    │   ├── theme_detect.py    # Multi-DE dark/light detection
    │   ├── tab_*.py           # Settings tabs
    │   └── polkit/            # Polkit rules
    ├── po/                    # gettext domain ubuntu-hello-gtk
    └── meson.build
```

---

## 2. Dev Environment and Build Lifecycle

### 2.1 Dependencies

On Debian/Ubuntu (development baseline **26.04 / resolute**; oldest supported release **22.04 / jammy**, see *Oldest supported release* below):

```bash
sudo apt-get update && sudo apt-get install -y \
  python3 python3-pip python3-dev python3-setuptools python3-wheel \
  python3-numpy python3-opencv python3-cryptography python3-babel \
  python3-gi python3-gi-cairo gir1.2-gtk-4.0 \
  cmake make build-essential g++ gettext \
  libpam0g-dev libinih-dev libevdev-dev libopencv-dev libssl-dev \
  libboost-all-dev pkg-config \
  meson ninja-build git curl wget bzip2 \
  v4l-utils libopenblas-dev liblapack-dev tpm2-tools \
  dconf-cli libglib2.0-bin xfconf libkf6config-bin \
  libpam-gnome-keyring libpam-kwallet5 \
  pkexec polkitd
```

On **22.04** replace `libkf6config-bin` with `libkf5config-bin` (22.04 has no KF6), or let `install.sh` pick it: `scripts/uh-apt-deps.sh` resolves it from apt's candidates.

`install.sh` installs this full set via [`scripts/uh-apt-deps.sh`](../scripts/uh-apt-deps.sh) (build + runtime for every supported DE). Packages that were **not** already present are recorded under `/var/lib/ubuntu-hello/apt-packages-added.list` and removed again by `uninstall.sh` (base packages such as `python3` are never removed). Uninstall also allows apt to drop **auto-installed** transitive deps of those tracked packages (e.g. `libxfconf-0-3` with `xfconf`); it still refuses to remove untracked **manual** packages. The auto check uses `grep … < <(apt-mark showauto </dev/null)` so it stays correct under `set -o pipefail` and inside `while read` plan validation.
dlib (often via pip):

```bash
pip3 install dlib --break-system-packages
```

### 2.2 Compilation and Installation (Meson)

```bash
rm -rf builddir/

meson setup builddir -Dprefix=/usr -Dsysconfdir=/etc -Dlibdir=lib \
  -Dinstall_pam_config=true -Dwith_polkit=true -Dfetch_dlib_data=true \
  -Dinih:with_INIReader=true

meson compile -C builddir
sudo meson install -C builddir
```

Shorter local configure (defaults from `meson.options`):

```bash
meson setup build
meson compile -C build
sudo meson install -C build
```

#### Notable build options

* `python_path` — Absolute path to Python binary (Meson-detected by default).
* `config_dir` — Config path (default `/etc/ubuntu-hello`).
* `user_models_dir` — Face models (default `/etc/ubuntu-hello/models`).

### 2.3 Localization (gettext)

**Default** is Automatic (system `LANG` / `LANGUAGE` / `LC_*`). Settings may override language for Python UI processes.

| Domain | Tree | Sources |
|---|---|---|
| `ubuntu-hello` | `ubuntu-hello/po/` | PAM `S()`, core Python `_()` |
| `ubuntu-hello-gtk` | `ubuntu-hello-gtk/po/` | GTK `_()`, Glade, desktop |

- Catalogs install to `$prefix/share/locale/<lang>/LC_MESSAGES/<domain>.mo`.
- Language list: `po/whisper-languages.txt` (98 Whisper codes, omit `en`); both `LINGUAS` must match.
- **Settings → Language**: Automatic (default), English, or another locale; writes `~/.config/ubuntu-hello/preferences.ini` (`[ui] language=…`). Combo labels use Babel/CLDR (`python3-babel`) in the active UI language, with each language’s native name in parentheses when it differs (e.g. `German (Deutsch)`). Applies **instantly** in the open Settings window (gettext reload + Builder UI rebuild; no restart). Automatic always remains in the list. PAM ignores this file; CLI/compare pick it up on next start.
- **Settings search**: header-bar `Gtk.SearchEntry` on the **left** (`pack_type=start`) with **fuzzy** match (stdlib `difflib` + subsequence) over currently displayed (translated) labels; rebuilds after language switch.
- **Native multi-DE**: Settings is GTK 4 + GtkBuilder `.ui` on GNOME/KDE/XFCE/Cinnamon/MATE/Budgie/LXQt; use `theme_detect`; do not introduce web UI.
- Refresh: `./scripts/i18n-update.sh` (asserts LINGUAS, refreshes `.pot`, `msgmerge`s `.po` without wiping msgstr).
- Lint catalogs: `python3 scripts/i18n-lint.py` (CI lint stage; JSON UTF-8/parse, `msgfmt --check`, no empty/fuzzy `msgstr`, placeholder parity, fill-pack ↔ `.pot` completeness without stale keys, ordered `packs/` ↔ keyed JSON, no English left in, literal command text kept verbatim). Pytest: `tests/test_i18n_lint.py::test_all_translations_filled`. A literal the lint reports as translated away is restored by hand in the keyed JSON and its ordered pack.
- **Mandatory**: after any translatable string add/change/remove, refresh catalogs and fill **all** Whisper languages in the same change (`i18n-fill-translations.py`); do not leave empty `msgstr` or fuzzy gaps. See AGENTS.md §4.7.0 and the i18n skill.
- Verify: Settings Language (instant) **or** `LANG=ro_RO.UTF-8 LANGUAGE=ro ubuntu-hello list` — spot-check non-English strings.
- Skill: [`.agents/skills/i18n/SKILL.md`](../.agents/skills/i18n/SKILL.md).

#### Native Settings UX checklist (manual)

**Oldest supported release — Ubuntu 22.04 (jammy):** meson 0.61, GTK 4.6, PyGObject 3.42, Python 3.10. The PPA builds jammy, and the `jammy` compat cell (`docker/Dockerfile.ci.jammy`) runs the build, unit tests and Settings E2E there. Keep new code within those versions or behind a `gtk4compat` fallback:

* meson: no feature newer than 0.61 (`install_data(preserve_path:)` is 0.64 — `ubuntu-hello/src/meson.build` loops with `fs.parent()` instead). `meson_options.txt` stays a symlink to `meson.options`: 0.61 reads only the former.
* `.ui` files: no property newer than GTK 4.6. `GtkPicture:content-fit` (4.8) is stripped at load time by `gtk4compat.adapt_ui_xml()` (every loader, tests included, goes through it); `GtkCenterBox` children use `<child type="start|center|end">`, not the 4.10 `*-widget` properties.
* Python: `Gtk.AlertDialog` (4.10) → `gtk4compat.alert()` falls back to a `PromptWindow`; `Gtk.Expression` needs PyGObject ≥ 3.44 → `gtk4compat.gtk_expressions_supported()` gates the dropdown search; GTK 4.10+ accessors (`get_placeholder_text()`, …) → read the property (`props.placeholder_text`).
* Tests: on Python 3.10, `patch("a.b.c")` resolves by attribute from `sys.modules["a"]`, and imports through `builtins.__import__` — keep mock trees linked (`tests/conftest.py`) and patch `sys.*` before patching `__import__`.

Settings stays **native GTK 4 + GtkBuilder `.ui`** (stock `HeaderBar` / `Notebook` / `SearchEntry`, `Gtk.DropDown` via `gtk4compat.dropdown()`, `Gtk.AlertDialog` via `gtk4compat.alert()` and small modal `gtk4compat.PromptWindow`s — no GTK 4.10-deprecated widgets; `gtk4compat.py` wraps the removed GTK 3 calls). Do **not** introduce web/Electron/custom chrome. Automated smoke: Settings E2E under xvfb in every `UH_CI_DE` compat cell. On each supported DE (Ubuntu **26.04**), also verify subjectively:

| Check | GNOME | KDE/Plasma | XFCE | Cinnamon | MATE | Budgie | LXQt |
|---|---|---|---|---|---|---|---|
| Window opens; system light/dark via `theme_detect` | ☐ | ☐ | ☐ | ☐ | ☐ | ☐ | ☐ |
| Layout readable (no clipped HeaderBar / notebook) | ☐ | ☐ | ☐ | ☐ | ☐ | ☐ | ☐ |
| Fuzzy HeaderBar search filters tabs; clear restores | ☐ | ☐ | ☐ | ☐ | ☐ | ☐ | ☐ |
| Language tab applies **instantly** (Automatic stays listed; no restart) | ☐ | ☐ | ☐ | ☐ | ☐ | ☐ | ☐ |
| Polkit elevation keeps display + locale + DE env | ☐ | ☐ | ☐ | ☐ | ☐ | ☐ | ☐ |
| Keyboard focus order usable on stock widgets | ☐ | ☐ | ☐ | ☐ | ☐ | ☐ | ☐ |

### 2.4 Uninstall

```bash
sudo bash uninstall.sh
```

Before deleting `/etc/ubuntu-hello`, uninstall (and `apt remove` via `debian/ubuntu-hello.prerm`) runs `ubuntu-hello keyring restore --all`. That decrypts each sealed setup-wizard login password and re-asserts it as the GNOME Keyring / KWallet master password when the user’s session bus is reachable. Bare `ubuntu-hello keyring restore` (no flags) restores only the CLI-selected user (`-U`). Restore cannot discover a wallet password that no longer matches the sealed login password; uninstall still continues, and you can set the login keyring or KWallet password in Seahorse / System Settings. `ubuntu-hello keyring disable` remains delete-only (no restore).

### 2.5 Quick install (from GitHub)

```bash
curl -fsSL https://raw.githubusercontent.com/ventura8/ubuntu-hello/master/install.sh | sudo bash
```

After a successful install the **setup wizard** opens automatically **only when no face models are enrolled yet**. `install.sh` / `ubuntu-hello-gtk` dpkg postinst call `run_after_install.py` once in that case (meson does not launch the GUI). Reinstalls/upgrades with existing models skip the wizard. The launcher forwards the real user’s Wayland/X11 session (`XDG_RUNTIME_DIR`, `WAYLAND_DISPLAY`, session bus) — not just `DISPLAY`. If the window does not appear when you still need enrollment, check `/run/ubuntu-hello/postinstall.log` and run:

```bash
ubuntu-hello-gtk --force-onboarding
```

### 2.6 PPA (Ubuntu / Linux Mint)

```bash
sudo add-apt-repository ppa:ventura8/ubuntu-hello
sudo apt update
sudo apt install ubuntu-hello
```

PPA packaging Docker helper: `scripts/ppa-docker.sh` / `docker/Dockerfile.ppa` (`FROM ubuntu:26.04` only). Signed source builds force `--sign-backend=gpg` with a passphrase wrapper — required on dpkg 1.23+ so auto/Sequoia arg style is not passed to classic `gpg`.

`apt remove` (and `debian/ubuntu-hello.prerm`) deletes `/etc/ubuntu-hello`, including the `config.ini` conffile. dpkg will **not** unpack that deleted conffile on the next `apt install`. `ubuntu-hello.postinst` copies `/usr/share/ubuntu-hello/config.ini` back to `/etc/ubuntu-hello/config.ini` when it is missing; the CLI (`config_ensure.py`) does the same before `add` / `set`. Without that restore, the setup wizard fails with `configparser.NoSectionError: No section: 'video'`.

### 2.7 GitHub Release artifacts (multi-format)

Tag push `vX.Y.Z` triggers [`.github/workflows/release.yml`](../.github/workflows/release.yml): PPA upload plus parallel builds attached to the GitHub Release (with `SHA256SUMS` and `docs/releases/vX.Y.Z_github_description.md` as the release body when present).

Verify downloaded assets before installing:

```bash
sha256sum -c SHA256SUMS
```

`.deb`, Fedora RPM, openSUSE RPM, and AppImage Release assets ship for both **amd64** and
**arm64** (built via QEMU cross-build in `release.yml`). Arch, Snap, and Flatpak stay
**amd64-only**: the upstream `archlinux` base image has no arm64 manifest (Arch), Snap's
build needs a privileged systemd+snapd container which is unreliable under QEMU emulation
(deferred, not attempted), and `flatpak-builder` always sandboxes builds with `bwrap`,
which requires Linux user namespaces — broken under QEMU user-mode emulation (confirmed:
`unshare --user` fails there). Match the asset to your machine's architecture.

| Format | Install (from Release assets) |
|--------|-------------------------------|
| **Debian `.deb`** | `sudo apt install ./ubuntu-hello_*_$(dpkg --print-architecture).deb ./ubuntu-hello-gtk_*_$(dpkg --print-architecture).deb` |
| **Fedora RPM** | `sudo dnf install ./ubuntu-hello-[0-9]*fc45*.$(uname -m).rpm ./ubuntu-hello-gtk-*fc45*.$(uname -m).rpm` |
| **openSUSE RPM** | `sudo zypper install ./ubuntu-hello-[0-9]*lp160*.$(uname -m).rpm ./ubuntu-hello-gtk-*lp160*.$(uname -m).rpm` |
| **AppImage** | `chmod +x Ubuntu-Hello-*-$(uname -m).AppImage && ./Ubuntu-Hello-*-$(uname -m).AppImage --install` |
| **Arch** (amd64 only) | `sudo pacman -U ./ubuntu-hello-[0-9]*.pkg.tar.zst ./ubuntu-hello-gtk-*.pkg.tar.zst` |
| **Snap** (amd64 only; store name `linux-ubuntu-hello`) | `sudo snap install --dangerous --classic linux-ubuntu-hello_*_amd64.snap && sudo snap run linux-ubuntu-hello.host-install` (remove with `sudo snap remove linux-ubuntu-hello`, which also cleans the host) |
| **Flatpak** (amd64 only) | `flatpak install --user ./com.github.ventura8.UbuntuHello-*.flatpak && flatpak run --command=ubuntu-hello-host-install com.github.ventura8.UbuntuHello && flatpak run com.github.ventura8.UbuntuHello` |

Local rebuild: [`.agents/skills/release-packaging/SKILL.md`](../.agents/skills/release-packaging/SKILL.md) and `scripts/release-*.sh` with Docker images under `docker/Dockerfile.{ppa,rpm.fedora,rpm.opensuse,arch,release}`.

Shared post-install helpers live in `scripts/package-configure.sh`, `package-gtk-onboard.sh`, and `package-prerm.sh` (installed to `/usr/share/ubuntu-hello/`).

Keep the **repo root clean**: put new CI/Docker assets under `docker/` (see [AGENTS.md](../AGENTS.md) §4.7.1).

**Lint and test** new or changed code in the same change set (see [AGENTS.md](../AGENTS.md) §4.5).

---

## 3. Extending the Codebase

### 3.1 Adding a New CLI Command

CLI subcommands live in `ubuntu-hello/src/cli/`.

1. Create `ubuntu-hello/src/cli/example.py`.
2. Use args via `builtins.ubuntu_hello_args`.
3. Register in `ubuntu-hello/src/cli.py`:

```python
parser.add_argument(
    "command",
    choices=["add", "clear", "config", "disable", "list", "remove", "set",
             "snapshot", "test", "version", "keyring", "example"]
)
# ...
elif args.command == "example":
    import cli.example
```

### 3.2 Adding a New Rubberstamp

1. Create `ubuntu-hello/src/rubberstamps/yourstamp.py`.
2. Inherit from `RubberStamp`; implement `declare_config` and `run`.
3. Enable in `/etc/ubuntu-hello/config.ini`:

```ini
[rubberstamps]
enabled = true
stamp_rules =
    yourstamp  5s  failsafe  custom_parameter=12.0
```

See skill [rubberstamp](../.agents/skills/rubberstamp/SKILL.md).

---

## 4. Debugging & Troubleshooting

### 4.1 Bypassing PAM

```bash
sudo python3 /lib/security/ubuntu-hello/compare.py <target_username>
```

Use `/usr/lib/security/ubuntu-hello/compare.py` if that is the installed path. Visual diagnostics: `sudo ubuntu-hello test`.

### 4.2 Logging

```bash
tail -f /var/log/auth.log | grep pam_ubuntu_hello
# or
journalctl -f | grep pam_ubuntu_hello
```

Debug knobs in `/etc/ubuntu-hello/config.ini`:

```ini
[debug]
end_report = true
verbose_stamps = true
gtk_stdout = true

[notifications]
enabled = true         # one desktop card per attempt, updated in place with the result
details = true         # add model, certainty/threshold, frames, camera, pid, timeout, load
success_linger = 3     # seconds the "Face recognized" card stays before it is removed
```

The notification card is the quickest way to see *why* an attempt failed without touching logs. Release text is one short line (`✓ Full Name · 1.3 s`, `✗ No match in 8 s · 💡 add a model in this light`, titled with the requester: `· sudo`, `· authorization`, `· screen unlock`); `details = true` adds model, `certainty/threshold`, frames, dark frames, camera, pid, timeout and load. "Looking for your face…" stays on screen for the whole scan; the success card disappears after `success_linger` seconds, failure cards stay in the notification list. A near-miss (`X` just above `Y`) is almost always lighting — enroll a second model in that light (`sudo ubuntu-hello add`, or the setup wizard's second pass). Nothing is shown at the login greeter (no user session bus yet); on a headless host or without `gdbus` (`libglib2.0-bin`) the feature silently disables itself for that run.

### 4.3 PAM Lockout Recovery

If a broken PAM module locks out graphical login / `sudo`:

1. Switch to a virtual console (`Ctrl`+`Alt`+`F3`).
2. Log in with password.
3. Comment out the `pam_ubuntu_hello.so` line in `/etc/pam.d/common-auth`.

### 4.4 Exit codes

| Exit | Constant | Meaning |
|---|---|---|
| `0` | `EXIT_SUCCESS` | Face verified |
| `10` | `NO_FACE_MODEL` | Missing/empty models |
| `11` | `TIMEOUT_REACHED` | Recognition timeout (after first usable frame) |
| `12` | `INVALID_ARGUMENTS` / `ABORT` | Bad args or SIGTERM/SIGINT after cleanup |
| `13` | `TOO_DARK` | Frames too dark / no usable frame before acquisition timeout |
| `14` | `INVALID_DEVICE` | Camera open/read failed |
| `15` | `RUBBERSTAMP_FAIL` | Liveness check failed |

PAM may return `PAM_AUTHINFO_UNAVAIL` without running compare (disabled/SSH/lid closed, or legacy `*screensaver*` skip-after-failure under `/run/ubuntu-hello/face-skip/`). GNOME lock uses `gdm-password` and does **not** skip after failure (Esc→Enter retries face). See `core.skip_face_after_failure` in `config.ini`.

`compare.py` also self-aborts a running scan if its login1 session's `IdleHint` transitions from `false` to `true` mid-scan — an already-idle session at the *start* of a scan does not trigger this, so a normal wake-and-unlock is unaffected. This polls `busctl` on its own daemon thread and sends the process `SIGTERM` on that transition; it does not touch PAM-level password watching. Fails open if `busctl`/logind are unavailable. Config: `core.abort_on_session_idle` (default `true`). **Note**: live D-Bus testing on GNOME/GDM found `IdleHint` does not actually change when Esc falls back to the idle/clock view at a lock screen, so this does not reliably help with that specific case there — see `AGENTS.md` lifecycle notes.

> [!CAUTION]
> **Greeter login hard rule:** with `core.workaround=off`, do **not** force concurrent `pam_get_authtok` (or greeter `PAM_CONV` wrappers) on `gdm-password` / login. That aborts GDM user-selection → login (user is thrown straight back to the account list). `ask_pass` must stay `ask_auth_tok && workaround != Off`. Details: [AGENTS.md](../AGENTS.md), [`.agents/skills/pam-verifier/SKILL.md`](../.agents/skills/pam-verifier/SKILL.md).

---

## 5. Local CI Quality Bar

CI is split into fail-fast stages on Ubuntu **26.04** (see [AGENTS.md](../AGENTS.md) §4.8):

| Stage | Image / driver | Checks |
|---|---|---|
| `lint` | `ubuntu-hello-ci-lint:26.04` | meson/ninja, clang-tidy (PAM C++), `py_compile`, `scripts/i18n-lint.py`, `scripts/no-suppressions-lint.py` |
| `coverage` | `ubuntu-hello-ci-coverage:26.04` | meson/ninja, pytest ≥ 90%, keyring coverage 100%, `meson test pam-aes-gcm-uh1` |
| `compat` | `ubuntu-hello-ci-<de>:26.04` | meson/ninja, `py_compile`, pytest (no cov floors), `meson test pam-aes-gcm-uh1` |
| `packaging` | `ci-packaging-cell.sh` (same as GHA) | build + smoke-verify + live E2E install/upgrade/remove/reinstall |
| `sonar` | `sonar-scanner-cli:12.3.1.4302_8.3.1` (local) / scan action (CI step in `coverage`) | SonarQube Cloud static analysis + Python coverage upload |

Commands:

```bash
# Full gate (preferred): lint → coverage → parallel compat → parallel packaging
./scripts/ci-pipeline.sh

# Individual stages
UH_CI_STAGE=lint ./scripts/ci-docker.sh
UH_CI_STAGE=coverage ./scripts/ci-docker.sh
UH_CI_STAGE=compat UH_CI_DE=kde ./scripts/ci-docker.sh

# Compat-only parallel matrix (all DEs)
./scripts/ci-matrix.sh

# Packaging-only parallel matrix (all formats; same cells as GHA)
./scripts/ci-packaging-matrix.sh
./scripts/ci-packaging-cell.sh deb

# SonarQube Cloud (needs a token; see below)
SONAR_TOKEN=... ./scripts/ci-sonar.sh
UH_SONAR_COVERAGE=1 ./scripts/ci-sonar.sh   # refresh coverage.xml first
```

### 5.1 SonarQube Cloud

Analysis settings live in `sonar-project.properties` at the repo root (the scanner
requires that location). The same file drives the local run and CI.

**Locally** — `scripts/ci-sonar.sh` runs the pinned `sonarsource/sonar-scanner-cli`
image, so nothing is installed on the host. It needs a token:

1. Create one at <https://sonarcloud.io/account/security> (type: *User Token*).
2. Either `export SONAR_TOKEN=...` or write it to `.sonar-token` at the repo root
   — that path is gitignored. **Never commit a token.**
3. Run `./scripts/ci-sonar.sh`. Coverage is read from
   `artifacts/coverage/coverage.xml`, which `UH_CI_STAGE=coverage` writes; pass
   `UH_SONAR_COVERAGE=1` to regenerate it as part of the same run.

**In CI** — the scan is a step at the end of the **`coverage` job** in
`.github/workflows/check.yml`, not a separate job: `check.yml` permits no job
dependency gates (see AGENTS.md §4.8), and `coverage.xml` is already on disk there.
It scans with `SonarSource/sonarqube-scan-action@v8.4.1` (the action, not
`ci-sonar.sh`, because it derives pull-request decoration parameters from the
Actions context). It needs a `SONAR_TOKEN` repository secret; fork PRs are skipped
because they cannot read it.

The C++ PAM sources are linted by clang-tidy in the `lint` stage and are not sent to
Sonar. To add them, point `sonar.cfamily.compile-commands` at the
`compile_commands.json` that meson writes into the build dir.

`sonar.cfamily.reportingCppStandardOverride=c++17` matches `meson.build`; without
it the C++ analyser suggests C++20/23 constructs (`std::format`, `using enum`,
`std::string_view::contains`) that cannot compile here.

Sonar findings are fixed in code — no `NOSONAR`, no `# noqa`, no "won't fix"
resolutions to clear a gate (AGENTS.md §4.8; `scripts/no-suppressions-lint.py`
rejects the in-code forms). Where a rule genuinely misreads a project idiom, it is
scoped per rule *and* per path in `sonar.issue.ignore.multicriteria`, with the
reason written next to it — never repo-wide, and never in the source. The current
entries cover GTK CSS selectors, GTK callback signatures and return contracts,
gettext `N_`/duplicate msgids, the kernel-mirroring `v4l2.py` names, kwallet-pam's
fixed PBKDF2 parameters, the PAM module's mandatory C-ABI casts, and one
clang-tidy conflict (`modernize-use-trailing-return-type` vs `cpp:S3574`).

Caching: BuildKit is on by default for image builds; set `UH_CI_DOCKER_CACHE=local` (default), `gha` (GitHub Actions), or `none`. Unchanged Dockerfiles reuse the tagged image (digest label); `UH_CI_FORCE_BUILD=1` forces a rebuild.

Pins: GHA `runs-on: ubuntu-26.04`; actions use explicit version tags (e.g. `@v7.0.1`, `docker/setup-buildx-action@v4.4.1`); CI pip packages are exact (`pytest==9.2.0`, `pytest-cov==7.1.0`, `coverage==7.17.1`, `keyboard==0.13.5`); Docker `ubuntu:26.04` (the `jammy` compat cell alone uses `ubuntu:22.04`) + `# syntax=docker/dockerfile:1.28.0`. Never pin by commit SHA; never use a `latest` alias.

Logs: `logs/ci-lint.log`, `logs/ci-coverage.log`, `logs/ci-pipeline.log`, `logs/ci-matrix/<de>.log`, `logs/ci-packaging/<format>.log` (see [logs/README.md](../logs/README.md)).

Coverage/lint SVG badges (host): `python3 generate_badges.py`.

Do not invent extra lint/coverage gates that this repository does not enforce.

---

## 6. Face Profile CLI Cheatsheet

```bash
sudo ubuntu-hello add        # guided: look straight, slightly left/right, chin up/down (~1 min, up to 13 samples)
sudo ubuntu-hello list
sudo ubuntu-hello remove <model_id>
sudo ubuntu-hello clear
sudo ubuntu-hello keyring enable   # login keyring / KWallet via PAM_AUTHTOK
sudo ubuntu-hello keyring restore --all  # every sealed user (uninstall uses this)
sudo ubuntu-hello -U alice keyring restore  # one selected user
sudo ubuntu-hello keyring repair   # reseal + set a broken login keyring aside
sudo ubuntu-hello test
```

More detail: [`.agents/skills/face-cli/SKILL.md`](../.agents/skills/face-cli/SKILL.md).

## Observability and opt-out

Better Stack telemetry uses nonblocking local datagrams and an isolated, default-on
exporter with persistent administrator opt-out. Authentication never performs
network delivery. See [setup, privacy and verification](OBSERVABILITY.md).
