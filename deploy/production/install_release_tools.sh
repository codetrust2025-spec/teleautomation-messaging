#!/usr/bin/env bash
# Install this checkout's release tools on the production host, then check that
# everything an unattended release depends on is in place. Run as root, once
# for each change to these scripts (they are root-owned, so nothing the deploy
# key can do updates them):
#
#   cd /opt/teleautomation/marketing && git fetch origin main && git checkout --detach origin/main
#   bash deploy/production/install_release_tools.sh
#
# What it does, and nothing more:
#   - installs teleautomation-deploy and teleautomation-compose from this
#     checkout to /usr/local/sbin, owned by root and not writable by `deploy`;
#   - checks the backup service an unattended release runs before every deploy
#     (deploy/ops in the Operations repository) is installed and has a status;
#   - runs the first automated backup through the installed tool, exactly as
#     the deploy workflow will before every release (dump, copy, restore test),
#     and shows what a release would face now: the record, what is serving and
#     that backup.
#
# The deploy user, its forced-command key and its single sudo rule are left
# exactly as provision_deploy_user.sh set them. No container is restarted and
# no secret is read.
set -euo pipefail

die() { printf 'FAILED: %s\n' "$*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "run as root"

HERE="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="${TA_INSTALL_SCRIPT:-/usr/local/sbin/teleautomation-deploy}"
WRAPPER="${TA_INSTALL_WRAPPER:-/usr/local/sbin/teleautomation-compose}"
BACKUP_UNIT="${TA_BACKUP_UNIT:-teleautomation-backup.service}"
BACKUP_STATUS="${TA_BACKUP_STATUS:-/var/lib/teleautomation-monitor/backup-status.json}"

bash -n "$HERE/teleautomation-deploy" || die "teleautomation-deploy in this checkout does not parse"
install -o root -g root -m 0755 "$HERE/teleautomation-deploy" "$SCRIPT"
install -o root -g root -m 0755 "$HERE/teleautomation-compose" "$WRAPPER"
echo "  installed $SCRIPT and $WRAPPER from $(git -C "$HERE" rev-parse --short HEAD 2>/dev/null || echo 'this checkout')"

problems=0
if systemctl cat "$BACKUP_UNIT" >/dev/null 2>&1; then
  echo "  backup service $BACKUP_UNIT is installed"
else
  echo "  MISSING: $BACKUP_UNIT -- install it with deploy/ops/install.sh from the Operations repository; every deploy is refused until a backup verifies" >&2
  problems=1
fi
if [ -f "$BACKUP_STATUS" ]; then
  echo "  backup status found at $BACKUP_STATUS"
else
  echo "  no backup has recorded a status yet; the pipeline's first backup step will create one" >&2
fi

[ "$problems" = 0 ] || die "installed, but an unattended release is not possible yet (see above)"

echo
echo "  first automated backup, as the pipeline runs it before every release:"
"$SCRIPT" backup || die "installed, but the backup did not verify; every release is refused until one does"
echo
"$SCRIPT" status || die "installed and backed up, but the release record does not name what is serving"
echo
echo "Ready: the deploy workflow can now back up, verify, release and roll back without anyone on this host."
