NAME=consumers
set -euo pipefail
dnf -y install bsdtar cmake rpm ostree osinfo-db-tools tar xz python3 'dnf5-command(download)' /usr/bin/rpm2archive >/tmp/dnf.log 2>&1 || { tail -20 /tmp/dnf.log; exit 1; }
rpm -q libarchive bsdtar
W=/var/tmp/$NAME; rm -rf $W; mkdir $W; cd $W
export LC_ALL=C.UTF-8
for p in cmake rpm2archive ostree osinfo-db-import; do ldd $(command -v $p) | grep 'libarchive.so.13' >/dev/null || { echo "$p does not load libarchive"; exit 1; }; done
mkdir src; cp -a /usr/share/licenses src/; ln -s licenses src/link
for f in "czf a.tgz --format=pax" "cJf a.txz --format=gnutar" "cf a.zip --format=zip" "cf a.7z --format=7zip" "cf a.tzst --zstd"; do set -- $f; cmake -E tar $f src; mkdir o; (cd o; cmake -E tar xf ../$2); diff -r --no-dereference src o/src; rm -rf o; echo "cmake $2 ok"; done
dnf -y download bash >/dev/null 2>&1; r=$(ls bash-*.rpm | head -1)
rpm2archive -n $r > r.tar 2>/dev/null || rpm2archive $r; [ -s r.tar ] || gzip -dc $r.tgz > r.tar
tar tf r.tar | sed 's|^\./||;s|^/||;s|/$||' | sort > l1; rpm -qlp $r | sed 's|^/||' | sort > l2; diff l1 l2
mkdir o; tar -C o -xf r.tar ./usr/bin/bash; [ "$(sha256sum < o/usr/bin/bash)" = "$(rpm -qp --qf '[%{FILEDIGESTS} %{FILENAMES}\n]' $r | awk '$2=="/usr/bin/bash"{print $1"  -"}')" ]; rm -rf o; echo "rpm2archive ok"
ostree --repo=repo init --mode=bare-user; tar -C src -cf in.tar .; ostree --repo=repo commit -b t --tree=tar=in.tar >/dev/null; ostree --repo=repo checkout -U t co; diff -r --no-dereference src co
ostree --repo=repo export t > out.tar; mkdir o; tar -C o -xf out.tar; diff -r --no-dereference src o; echo "ostree import and export ok"
mkdir -p db/osinfo-db-20990101/os/example.org; echo 20990101 > db/osinfo-db-20990101/VERSION; echo '<libosinfo/>' > db/osinfo-db-20990101/os/example.org/x.xml
tar -C db -cJf db.tar.xz osinfo-db-20990101; mkdir root; osinfo-db-import --root $PWD/root --dir /db db.tar.xz; diff -r db/osinfo-db-20990101 root/db; echo "osinfo-db-import ok"

