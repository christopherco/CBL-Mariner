NAME=unzip-symlinks
set -euo pipefail
dnf -y install bsdtar bsdunzip python3 >/tmp/dnf.log 2>&1 || { tail -20 /tmp/dnf.log; exit 1; }
rpm -q libarchive bsdtar
W=/var/tmp/$NAME; rm -rf $W; mkdir $W; cd $W
sample() { # decode an uuencoded sample of upstream's test suite
  curl -sfL --retry 5 -o x.uu https://raw.githubusercontent.com/libarchive/libarchive/v3.8.9/$1.uu
  python3 -c 'import sys,binascii
o=open(sys.argv[1],"wb");on=False
for l in open("x.uu","rb"):
  if l.startswith(b"begin "): on=True;continue
  if l.strip()==b"end": break
  if on: o.write(binascii.a2b_uu(l))' "$(basename $1)"; }
sample unzip/test/test_symlink_dotdot.zip; mkdir o
bsdunzip test_symlink_dotdot.zip -d o || echo "exit code $?"
ls -l o; test -f o/safe.txt
# An entry written through the link must not land outside of the target directory
python3 - <<'P'
import zipfile
z=zipfile.ZipFile('evil.zip','w'); i=zipfile.ZipInfo('up'); i.create_system=3; i.external_attr=0o120777<<16
z.writestr(i,'..'); z.writestr('up/escaped.txt','x')
P
mkdir -p in/target; bsdunzip evil.zip -d in/target || echo "exit code $?"; find in -ls
test ! -e in/escaped.txt; test ! -L o/dotdot; test ! -L o/traildot

