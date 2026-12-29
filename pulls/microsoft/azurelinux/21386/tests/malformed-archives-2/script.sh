NAME=malformed-archives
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
# Each damaged archive must be refused with an error within 60 seconds
bad=0
for f in rar5_loop_bug.rar iso_rockridge_ce_loop.iso.Z tar_acl_oob_read.tar cab_lzx_oob.cab 7zip_sfx_elf64trunc.elf 7zip_malformed_numfiles_oom.7z rar5_bad_tables.rar; do
  sample libarchive/test/test_read_format_$f; rc=0
  timeout 60 bsdtar -xOf test_read_format_$f >/dev/null 2>err || rc=$?
  echo "$f: exit code $rc, $(head -1 err)"; [ $rc = 1 ] || bad=1
done
exit $bad

