set -euo pipefail
dnf -y install samba samba-client tar diffutils >/dev/null 2>&1
rpm -q libarchive samba-client; ldd /usr/bin/smbclient | grep libarchive
W=/srv/smbtar; pkill -F $W.pid 2>/dev/null || true; rm -rf $W; mkdir -p $W/share/docs/sub $W/share/back; cd $W
seq 100000 >share/docs/a.txt; cp /usr/bin/bash share/docs/sub/bin; : >share/docs/empty; echo x >"share/docs/sub/with space"
cat >smb.conf <<E
[global]
 workgroup = TEST
 map to guest = Bad User
 pid directory = $W
 lock directory = $W
 state directory = $W
 cache directory = $W
 private dir = $W
 log file = $W/log
 load printers = no
 disable spoolss = yes
[share]
 path = $W/share
 guest ok = yes
 read only = no
 force user = root
E
smbd -D -s $W/smb.conf; trap 'kill $(cat $W/smbd.pid)' EXIT
for i in $(seq 60); do smbclient -s smb.conf -N //127.0.0.1/share -c ls >/dev/null 2>&1 && break; sleep 2; done
smbclient -s smb.conf -N //127.0.0.1/share -Tc b.tar docs
mkdir o; tar -xf b.tar -C o; diff -r share/docs o/docs; echo "ok: backup, read by GNU tar"
cp -a share/docs keep; rm -r share/docs
smbclient -s smb.conf -N //127.0.0.1/share -Tx b.tar; diff -r keep share/docs; echo "ok: restore"
