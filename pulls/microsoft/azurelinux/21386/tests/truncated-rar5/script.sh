NAME=truncated-rar5
set -euo pipefail
dnf -y install bsdtar python3 >/tmp/dnf.log 2>&1 || { tail -20 /tmp/dnf.log; exit 1; }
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
sample libarchive/test/test_read_format_rar5_multiple_files_solid.rar
bsdtar -xf test_read_format_rar5_multiple_files_solid.rar; ls -l test*.bin
[ "$(bsdtar -tf test_read_format_rar5_multiple_files_solid.rar | wc -l)" = 4 ]
head -c 108 test_read_format_rar5_multiple_files_solid.rar > truncated.rar
rc=0; timeout 60 bsdtar -tf truncated.rar >out 2>&1 || rc=$?
echo "truncated archive: exit code $rc after $(wc -l <out) lines of output, first:"; head -2 out; rm out
[ $rc = 1 ]

