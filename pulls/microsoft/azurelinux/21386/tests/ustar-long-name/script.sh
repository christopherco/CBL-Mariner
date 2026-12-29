dnf -q install -y bsdtar tar >/dev/null 2>&1; rpm -q bsdtar
d=$(mktemp -d /root/ustar.XXXX); cd $d; f=$(printf 'f%.0s' {1..120}); echo x > $f; echo y > short
bsdtar --format ustar -cf a.tar short $f; rc=$?; echo "bsdtar exit $rc"; tar -tf a.tar
tar --format ustar -cf b.tar short $f; echo "GNU tar exit $?"
tar -tf a.tar | grep -q fff || [ $rc != 0 ]
