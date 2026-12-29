dnf -q install -y bsdunzip bsdtar zip unzip >/dev/null 2>&1; rpm -q bsdunzip; bad=0
d=$(mktemp -d /root/link.XXXX); cd $d; mkdir -p s/lib s/bin; echo tool > s/lib/tool; ln -s ../lib/tool s/bin/tool; (cd s; zip -qry ../a.zip .)
for t in "unzip -q a.zip -d" "bsdtar -xf a.zip -C" "bsdunzip -q a.zip -d"; do
  rm -rf o; mkdir o; $t o; echo "$t: exit $?, bin/tool -> $(readlink o/bin/tool || echo missing)"
  [ "$(cat o/bin/tool 2>/dev/null)" = tool ] || bad=1
done
exit $bad
