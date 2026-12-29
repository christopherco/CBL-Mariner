NAME=round-trip
set -euo pipefail
dnf -y install bsdtar bsdcpio bsdcat bsdunzip tar cpio zip unzip zstd lz4 attr acl diffutils >/tmp/dnf.log 2>&1 || { tail -20 /tmp/dnf.log; exit 1; }
rpm -q libarchive bsdtar
W=/var/tmp/$NAME; rm -rf $W; mkdir $W; cd $W
# Real data plus hard links, symlinks, a sparse file, xattr, ACL, capability and odd names
mkdir src; cp -a /usr/share/licenses src/lic; cp -a /usr/lib/systemd src/systemd
ln src/lic/$(ls src/lic | head -1)/$(ls src/lic/$(ls src/lic | head -1) | head -1) src/hard; ln -s hard src/soft
truncate -s 50M src/sparse; echo end >> src/sparse; echo u > "src/grüße 日本.txt"; : > src/empty
setfattr -n user.note -v hello src/empty; setfacl -m u:1234:rw src/empty; cp /usr/bin/true src/cap; setcap cap_net_raw+ep src/cap
n=$(printf 'd%.0s' {1..90}); mkdir -p src/$n/$n; echo long > src/$n/$n/$n
export LC_ALL=C.UTF-8
same() { diff -r --no-dereference src $1/src; [ "$(cd src; find . -printf '%p %y %m %U %G %l\n' | sort | sha256sum)" = "$(cd $1/src; find . -printf '%p %y %m %U %G %l\n' | sort | sha256sum)" ]; }
for c in gzip bzip2 xz zstd lz4; do
  bsdtar --$c -cf a.tar.$c src; mkdir o; bsdtar -C o -xpf a.tar.$c; same o
  [ "$(stat -c %i o/src/hard)" = "$(stat -c %i o/src/soft -L)" ]; rm -rf o; echo "bsdtar $c ok"; done
bsdtar --xattrs --acls -cpf p.tar src; mkdir o; bsdtar --xattrs --acls -C o -xpf p.tar
getfattr -n user.note --only-values o/src/empty | grep -qx hello; getfacl -c o/src/empty | grep user:1234:rw; getcap o/src/cap | grep net_raw
[ $(stat -c %b o/src/sparse) -lt 1000 ]; rm -rf o; echo "metadata ok"
setfacl -b src/empty; bsdtar -cpf p.tar src   # cpio and zip cannot store an ACL
mkdir o; tar --acls -C o -xpf p.tar; same o; rm -rf o; echo "GNU tar reads bsdtar ok"
for f in gnu pax ustar; do [ $f = ustar ] && ex="--exclude=dddd*" || ex=; S=-S; [ $f = ustar ] && S=; tar $ex --format=$f $S -cf g.tar src; mkdir o; bsdtar -C o -xpf g.tar; [ $f = ustar ] || same o; cmp src/sparse o/src/sparse; rm -rf o; echo "bsdtar reads GNU tar $f ok"; done
find src -depth | bsdcpio -o -H newc > a.cpio 2>/dev/null; mkdir o; (cd o; cpio -idmu --quiet < ../a.cpio); same o; rm -rf o; echo "GNU cpio reads bsdcpio ok"
find src -depth | cpio -o -H newc --quiet > g.cpio; mkdir o; (cd o; bsdcpio -idmu --quiet < ../g.cpio); same o; rm -rf o; echo "bsdcpio reads GNU cpio ok"
bsdtar --format=zip -cf a.zip src; unzip -tqq a.zip; mkdir o; unzip -qq a.zip -d o; diff -r --no-dereference src o/src; rm -rf o; echo "unzip reads bsdtar ok"
# Links with .. in their target have a test of their own, relative-symlinks
find src -type l -lname '*..*' > dotdot; wc -l < dotdot; zip -qry g.zip src -x@dotdot; mkdir o e; bsdunzip -q g.zip -d o
tar -X dotdot -cf - src | tar -C e -xf -; diff -r --no-dereference e/src o/src; rm -rf o e; echo "bsdunzip reads zip ok"
bsdtar --format=7zip -cf a.7z src; mkdir o; bsdtar -C o -xf a.7z; diff -r --no-dereference src o/src; rm -rf o; echo "7z ok"
bsdtar --format=iso9660 -cf a.iso src/lic; mkdir o m; bsdtar -C o -xf a.iso; diff -r --no-dereference src/lic o/src/lic
if mount -o loop,ro a.iso m; then diff -r --no-dereference src/lic m/src/lic; umount m; echo "kernel reads the ISO ok"; fi
zstd -qc src/hard | bsdcat | cmp - src/hard; echo "bsdcat ok"
rm -rf o; mkdir o; bsdtar -C o -s '/^src/new/' -xf p.tar; diff -r --no-dereference src o/new; echo "-s ok"

