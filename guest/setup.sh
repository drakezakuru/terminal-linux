#!/bin/sh
set -eu

state_dir=/var/lib/terminal-linux
marker="$state_dir/provisioned"
[ ! -f "$marker" ] || exit 0

# Cloud-init has already installed the rule and created the agent user.
udevadm control --reload-rules
udevadm trigger --action=add --subsystem-match=virtio-ports --settle

export DEBIAN_FRONTEND=noninteractive
apt-get -o Acquire::Retries=3 -o APT::Update::Error-Mode=any update

install_desktop() (
    # A package maintainer script must not synchronously start LightDM while
    # the boot transaction is waiting for this oneshot. Keep any local policy.
    policy=/usr/sbin/policy-rc.d
    if [ ! -e "$policy" ] && [ ! -L "$policy" ]; then
        # shellcheck disable=SC2016 # $arg belongs to the generated script.
        (set -C; umask 022; printf '%s\n' '#!/bin/sh' \
            'for arg do' \
            '    case "$arg" in lightdm|lightdm.service) exit 101 ;; esac' \
            'done' 'exit 0' > "$policy")
        trap 'rm -f "$policy"' EXIT
        trap 'exit 1' HUP INT TERM
        chmod 0755 "$policy"
    fi
    apt-get -o Acquire::Retries=3 install -y --no-install-recommends \
        dbus-x11 fonts-dejavu-core fonts-dejavu-mono lightdm lightdm-gtk-greeter \
        mousepad python3 python3-xlib x11-xserver-utils xclip xfce4 xfce4-terminal xorg
)
install_desktop

# Pull LightDM into future graphical boots without relying on a packaged
# [Install] alias or on changing the target of the current boot.
systemctl add-wants graphical.target lightdm.service
systemctl set-default graphical.target
systemctl start --no-block lightdm.service

install -d -m 0755 "$state_dir"
touch "$marker"
