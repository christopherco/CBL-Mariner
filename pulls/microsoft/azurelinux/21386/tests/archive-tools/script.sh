set -e
dnf -q install -y bsdtar bsdcpio bsdcat bsdunzip tar cpio zip unzip xz zstd lz4 bzip2 gzip diffutils >/dev/null 2>&1
rpm -q libarchive bsdtar bsdcpio bsdcat bsdunzip
d=$(mktemp -d /root/tools.XXXX); cd $d
mkdir -p src/sub/empty; cp -a /etc/services /usr/bin/bash src/; cp -aL /usr/lib64/libcrypto.so.3 src/sub/big
echo ünïcode > "src/sub/näme with space.txt"; : > src/zero; ln -s ../services src/sub/link; chmod 4750 src/bash
long=src/$(printf 'd%.0s' {1..90})/$(printf 'e%.0s' {1..90}); mkdir -p $long; echo long > $long/$(printf 'f%.0s' {1..120})
export LC_ALL=C.UTF-8
man(){ (cd "$1"; find . -printf '%P %y %m %s %l\n' | grep -v ' d ' | sort; find . -type f -exec sha256sum {} + | sort -k2); }
man src > want
cmpdir(){ man "$1" > got; diff want got; rm -rf "$1"; echo "ok: $2"; }
# bsdtar writes, GNU tar or bsdtar reads
for f in pax gnutar ustar; do
  # ustar cannot store a path component of more than 100 characters: that file must be reported, the rest written (exit code: see ustar-long-name)
  a=a.$f; rc=0; bsdtar --format $f -cf $a -C src . 2>err || rc=$?
  if [ $f = ustar ]; then grep -q 'Pathname too long' err; else [ $rc = 0 ]; fi
  mkdir o; tar -xpf $a -C o
  if [ $f = ustar ]; then cp want want.all; grep -v ffff want.all > want; fi
  cmpdir o "bsdtar $f -> GNU tar"; [ $f != ustar ] || cp want.all want
done
for z in gzip:gzip bzip2:bzip2 xz:xz zstd:zstd lz4:lz4; do
  bsdtar --${z%%:*} -cf a.z -C src .; ${z##*:} -dc < a.z > a.tar
  mkdir o; tar -xpf a.tar -C o; cmpdir o "bsdtar --${z%%:*} -> ${z##*:} + GNU tar"
  tar -cf - -C src . | ${z##*:} -c > b.z; mkdir o; bsdtar -xpf b.z -C o; cmpdir o "GNU tar + ${z##*:} -> bsdtar"
  ${z##*:} -c < src/sub/big > c.z; bsdcat c.z | cmp - src/sub/big; echo "ok: bsdcat ${z##*:}"
done
for f in 7zip iso9660 xar; do bsdtar --format $f -cf a.$f -C src sub/big services; mkdir o; bsdtar -xf a.$f -C o; cmp o/sub/big src/sub/big; cmp o/services src/services; rm -rf o; echo "ok: $f round trip"; done
# ZIP both ways
# the symlink to ../services: see unzip-parent-link
ln -sfn big src/sub/link; man src > want; (cd src; zip -qry ../i.zip .); mkdir o; bsdunzip -q i.zip -d o; chmod 4750 o/bash; cmpdir o "zip -> bsdunzip"
bsdtar --format zip -cf j.zip -C src .; unzip -tq j.zip; mkdir o; unzip -q j.zip -d o; chmod 4750 o/bash; cmpdir o "bsdtar zip -> unzip"
cat i.zip | bsdtar -tf - | sort | head -3
# cpio both ways
(cd src; find . | bsdcpio -o -H newc 2>/dev/null) > k; mkdir o; (cd o; cpio -idm --quiet < ../k); chmod 4750 o/bash; cmpdir o "bsdcpio -> GNU cpio"
(cd src; find . | cpio -o -H newc --quiet) > k; mkdir o; (cd o; bsdcpio -idm --quiet < ../k); chmod 4750 o/bash; cmpdir o "GNU cpio -> bsdcpio"
# a truncated archive must be reported
head -c 100000 b.z > cut.z; mkdir o; if bsdtar -xf cut.z -C o 2>err; then echo "truncation not noticed"; exit 1; fi; echo "ok: truncated archive: $(tail -1 err)"
