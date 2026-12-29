set -e
dnf -q install -y bsdtar tar acl >/dev/null 2>&1
rpm -q libarchive
d=$(mktemp -d /root/acl.XXXX); cd $d; mkdir -p s/d g b; chmod 755 s/d; setfacl -d -m u:1234:rwx s/d
bsdtar -cpf a.tar --acls -C s .
tar --acls -xpf a.tar -C g; bsdtar -xpf a.tar --acls -C b
echo "original $(stat -c %a s/d), GNU tar $(stat -c %a g/d), bsdtar $(stat -c %a b/d)"
[ $(stat -c %a g/d) = 755 ]; [ $(stat -c %a b/d) = 755 ]
