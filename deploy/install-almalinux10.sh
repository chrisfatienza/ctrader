#!/usr/bin/env bash
set -euo pipefail
umask 022

if [[ "$EUID" -ne 0 ]]; then
    echo "Run this installer as root on the intended AlmaLinux 10 host." >&2
    exit 1
fi
source /etc/os-release
if [[ "${ID:-}" != "almalinux" || "${VERSION_ID:-}" != 10* ]]; then
    echo "This installer targets AlmaLinux 10. Review the manual deployment guide for other systems." >&2
    exit 1
fi

ctrader_app_dir=/opt/nexsights/ctrader
ctrader_env_file=/etc/nexsights-ctrader.env
if [[ -e "$ctrader_app_dir" || -e "$ctrader_env_file" ]]; then
    echo "An installation or configuration already exists; refusing to overwrite it. Follow the update guide." >&2
    exit 1
fi

dnf install -y python3 python3-pip git
python3 -c 'import sys; assert sys.version_info >= (3, 12), "Python 3.12 or newer required"'
if ! id nexctrader >/dev/null 2>&1; then
    useradd --system --user-group --home-dir /var/lib/nexsights-ctrader --shell /sbin/nologin nexctrader
fi
install -d -o root -g root -m 0755 /opt/nexsights
git clone https://github.com/chrisfatienza/ctrader.git "$ctrader_app_dir"
python3 -m venv "$ctrader_app_dir/.venv"
"$ctrader_app_dir/.venv/bin/python" -m pip install -r "$ctrader_app_dir/requirements.txt"
"$ctrader_app_dir/.venv/bin/python" "$ctrader_app_dir/scripts/init_env.py" --output "$ctrader_env_file"
sed -i 's|^DATA_DIR=.*|DATA_DIR=/var/lib/nexsights-ctrader|' "$ctrader_env_file"
chmod 0600 "$ctrader_env_file"
install -d -o nexctrader -g nexctrader -m 0700 /var/lib/nexsights-ctrader
install -o root -g root -m 0644 "$ctrader_app_dir/deploy/nexsights-ctrader.service" /etc/systemd/system/nexsights-ctrader.service
systemctl daemon-reload

echo "Service files prepared. Set cTrader credentials in /etc/nexsights-ctrader.env locally."
echo "Configure this site's Apache /oauth/ proxy and TLS using deploy/README.md."
echo "After configuration: systemctl enable --now nexsights-ctrader"
