NAME=relative-symlinks
set -euo pipefail
dnf -y install bsdtar bsdunzip zip unzip >/tmp/dnf.log 2>&1 || { tail -20 /tmp/dnf.log; exit 1; }
rpm -q libarchive bsdunzip
W=/var/tmp/$NAME; rm -rf $W; mkdir $W; cd $W
mkdir -p pkg/lib pkg/bin pkg/include; echo library > pkg/lib/libx.so.1; ln -s libx.so.1 pkg/lib/libx.so
echo tool > pkg/lib/tool; ln -s ../lib/tool pkg/bin/tool; echo header > pkg/x.h; ln -s ../x.h pkg/include/x.h
zip -qry pkg.zip pkg
bad=0
try() { n=$1; shift; mkdir $n; rc=0; (cd $n; "$@") || rc=$?; echo "$n: exit code $rc"; (cd $n; find . -type l -printf '%p -> %l\n' | sort)
  if diff -r --no-dereference pkg $n/pkg; then echo "$n: all links are there and stay inside the directory"; else echo "$n: INCOMPLETE"; bad=1; fi; }
try unzip unzip -qq ../pkg.zip
try bsdtar bsdtar -xf ../pkg.zip
try bsdunzip bsdunzip -q ../pkg.zip
exit $bad

