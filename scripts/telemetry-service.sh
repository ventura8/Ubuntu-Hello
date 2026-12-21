#!/usr/bin/env bash
# Default-on reporting, isolated from authentication. A systemd mask persists
# across upgrades/reinstalls; existing config and disabled services stay so.
set -euo pipefail

uh_telemetry_service() {
	local action="${1:-configure}" root="${UH_HOST_ROOT:-}" data unit config override fresh=0
	# Meson package staging must never configure or start a host service.
	[[ -z "${DESTDIR:-}" && -z "${MESON_INSTALL_DRY_RUN:-}" ]] || return 0
	data="${2:-${root}/usr/share/ubuntu-hello}"
	unit="${root}/usr/lib/systemd/system/ubuntu-hello-telemetry.service"
	override="${root}/etc/systemd/system/ubuntu-hello-telemetry.service"
	config="${root}/etc/ubuntu-hello/telemetry.ini"
	if [[ "$action" == remove ]]; then
		if [[ -z "$root" || "$root" == / ]]; then
			systemctl disable --now ubuntu-hello-telemetry.service 2>/dev/null || true
		fi
		# The administrator's /etc mask remains, including across reinstall.
		if [[ ! -L "$unit" ]]; then rm -f "$unit"; fi
	elif [[ "$action" == configure ]]; then
		mkdir -p "$(dirname "$unit")" "$(dirname "$config")" || return 1
		if [[ ! -e "$config" && ! -L "$config" ]]; then
			install -m 0600 "$data/telemetry.ini.example" "$config" || return 1
		fi
		# Never replace a mask or any administrator-provided symlink.
		[[ ! -L "$unit" ]] || return 0
		[[ -e "$unit" ]] || fresh=1
		install -m 0644 "$data/ubuntu-hello-telemetry.service" "$unit" || return 1
	else
		return 1
	fi
	if [[ -z "$root" || "$root" == / ]]; then
		systemctl daemon-reload 2>/dev/null || true
		if [[ "$action" == configure ]]; then
			groupadd --system --force ubuntu-hello-telemetry || return 1
			if [[ -L "$override" ]]; then
				return 0
			elif [[ "$fresh" == 1 ]]; then
				systemctl enable --now ubuntu-hello-telemetry.service 2>/dev/null || true
			else
				systemctl try-restart ubuntu-hello-telemetry.service 2>/dev/null || true
			fi
		fi
	fi
}

if ! uh_telemetry_service "$@"; then
	echo "WARNING: telemetry setup failed; authentication installation continues." >&2
fi
