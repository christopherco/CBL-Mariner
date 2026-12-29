set -uo pipefail
dnf -y install bsdtar bsdunzip zip python3 diffutils >/dev/null 2>&1
rpm -q libarchive; export LC_ALL=C.UTF-8; W=/var/tmp/zpipe; rm -rf $W; mkdir -p $W/s/sub; cd $W
seq 200000 >s/a; cp /usr/bin/bash s/sub/bin; : >s/empty; echo small >s/sub/c; bad=0
python3 - <<'E'
import zipfile as z
for n,m in dict(stored=z.ZIP_STORED,deflate=z.ZIP_DEFLATED,bzip2=z.ZIP_BZIP2,lzma=z.ZIP_LZMA).items():
  with z.ZipFile('py-%s.zip'%n,'w',m) as f:
    for p in('s/a','s/sub/bin','s/empty','s/sub/c'): f.write(p)
# As written to a pipe, with sizes after the data
class P:
  def __init__(s,f): s.f=f
  def write(s,b): return s.f.write(b)
  def flush(s): s.f.flush()
with z.ZipFile(P(open('py-stream.zip','wb')),'w',z.ZIP_DEFLATED) as f:
  for p in('s/a','s/sub/bin','s/empty','s/sub/c'): f.write(p)
E
(zip -qr - s | cat) >infozip.zip; zip -qr -P secret crypt-zip.zip s
for c in deflate store; do bsdtar -c --format=zip --options zip:compression=$c -f bsd-$c.zip s; done
for e in zipcrypt aes128 aes256; do bsdtar -c --format=zip --options zip:encryption=$e --passphrase secret -f crypt-$e.zip s || bad=1; done
for f in *.zip; do for how in file pipe; do
  rm -rf o; mkdir o
  if [ $how = file ]; then bsdtar --passphrase secret -xf $f -C o; else cat $f | bsdtar --passphrase secret -xf - -C o; fi
  r=$?; if [ $r = 0 ] && diff -r s o/s; then echo "ok: $f from a $how"; else echo "FAILED: $f from a $how, exit code $r"; bad=1; fi
done; done
for f in crypt-*.zip; do rm -rf o; mkdir o; bsdunzip -q -P secret -d o $f && diff -r s o/s && echo "ok: bsdunzip $f" || bad=1; done
exit $bad
