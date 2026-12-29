NAME=encrypted-zip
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
# AES-256 encrypted entries with the newer compression methods; plain text known from upstream's test
bad=0
for c in bzip2 lzma ppmd xz zstd; do f=test_read_format_zip_winzip_aes256_large_$c.zip; sample libarchive/test/$f
  rc=0; mkdir $c; bsdtar --passphrase password -C $c -xf $f || rc=$?
  echo "$c: exit code $rc"; [ $rc = 0 ] || { bad=1; continue; }
  python3 - $c $f <<'P' || bad=1
import sys,os,zipfile
z=zipfile.ZipFile(sys.argv[2])
for i in z.infolist():
    s=os.path.getsize(sys.argv[1]+"/"+i.filename); print(i.filename,s,"expected",i.file_size)
    if s!=i.file_size: sys.exit(1)
P
  ! bsdtar --passphrase wrong -xOf $f >/dev/null 2>&1 || { echo "wrong passphrase accepted"; bad=1; }
done
[ $bad = 0 ] && for c in lzma ppmd xz; do diff -r bzip2 $c || bad=1; done
exit $bad

