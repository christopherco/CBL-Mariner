set -euo pipefail
dnf -q install -y samba cifs-utils >/dev/null 2>&1
id smbtest &>/dev/null || useradd -m smbtest
umount /mnt/smb 2>/dev/null || true
rm -rf /srv/share; mkdir -p /srv/share /mnt/smb; chown smbtest /srv/share
cat >/etc/samba/smb.conf <<'E'
[global]
  workgroup = TEST
  security = user
  map to guest = never
  load printers = no
[share]
  path = /srv/share
  read only = no
E
printf 'secret\nsecret\n' | smbpasswd -s -a smbtest >/dev/null
systemctl restart smb
sleep 3
options="username=smbtest,password=secret,uid=$(id -u smbtest),gid=$(id -g smbtest),vers=3.1.1"
head -c 60000000 /dev/urandom >/home/smbtest/data; chmod 644 /home/smbtest/data
sum="$(sha256sum </home/smbtest/data)"
for extra in "" ,seal; do
  echo "== Options: vers=3.1.1$extra"
  mount -t cifs //127.0.0.1/share /mnt/smb -o "$options$extra"
  runuser -u smbtest -- cp /home/smbtest/data /mnt/smb/data
  umount /mnt/smb
  [[ "$(sha256sum </srv/share/data)" == "$sum" ]]
  mount -t cifs //127.0.0.1/share /mnt/smb -o "$options$extra"
  [[ "$(sha256sum </mnt/smb/data)" == "$sum" ]]
  runuser -u smbtest -- bash -c 'cd /mnt/smb && mkdir d && mv data d/renamed && ls d && rm -r d'
  umount /mnt/smb
  echo '60 MB written and read back without a difference'
done
echo '== A normal user creates a read-only file'
mount -t cifs //127.0.0.1/share /mnt/smb -o "$options"
result=0
runuser -u smbtest -- bash -c 'umask 0222; echo test >/mnt/smb/read-only.txt' || result=1
ls -l /mnt/smb /srv/share
umount /mnt/smb
[[ "$(cat /srv/share/read-only.txt)" == test ]] || result=1
systemctl stop smb
exit $result
