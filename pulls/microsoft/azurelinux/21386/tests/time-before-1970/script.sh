set -e
dnf -q install -y bsdtar tar >/dev/null 2>&1; rpm -q libarchive
d=$(mktemp -d /root/time.XXXX); cd $d; mkdir s g; touch -d '1969-12-31 12:00:00.25 UTC' s/old
bsdtar --format pax -cpf a.tar -C s old; grep -a -o ' mtime=.*' a.tar; tar -xpf a.tar -C g
w=$(stat -c %.Y s/old); x=$(stat -c %.Y g/old); echo "original $w, after bsdtar and GNU tar $x"; [ "$w" = "$x" ]
