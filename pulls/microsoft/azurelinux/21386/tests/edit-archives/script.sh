set -euo pipefail
dnf -y install bsdtar bsdcpio tar diffutils >/dev/null 2>&1
rpm -q libarchive; export LC_ALL=C.UTF-8 TZ=UTC; W=/var/tmp/edit; rm -rf $W; mkdir -p $W/s; cd $W
seq 90000 >s/a; echo b >s/b; ln -s a s/l; ln s/b s/h; cp /usr/bin/bash s/bin; touch -d '2020-01-01' s/*
# -r appends, -u adds only what is newer
bsdtar -cf t.tar s/a s/b; bsdtar -rf t.tar s/bin; tar -tf t.tar | tee l; printf 's/a\ns/b\ns/bin\n' | diff - l; echo "ok: -r"
echo new >s/b; touch -d '2021-01-01' s/b; bsdtar -uf t.tar s/a s/b s/bin; tar -tf t.tar >l; printf 's/a\ns/b\ns/bin\ns/b\n' | diff - l
mkdir o; tar -xf t.tar -C o; cmp s/b o/s/b; cmp s/bin o/s/bin; cmp s/a o/s/a; rm -r o; echo "ok: -u"
# @archive merges and converts. The hard link comes from the tar file, because cpio stores the data with the last link
tar -czf one.tgz s/b s/h s/l; bsdtar -c --format=newc -f two.cpio s/bin s/a
bsdtar -c --format=pax --zstd -f m.tzst @one.tgz @two.cpio; mkdir o; tar -xf m.tzst -C o; diff -r --no-dereference s o/s; [ o/s/b -ef o/s/h ]; rm -r o; echo "ok: @archive"
bsdtar -c --format=pax -s '#^s/#t/#' --exclude 's/l' -f n.tar s; tar -tf n.tar | sort >l; printf 't/\nt/a\nt/b\nt/bin\nt/h\n' >w; sed -i 's#^s/$#t/#' l; diff w l; echo "ok: -s and --exclude"
# bsdcpio pass mode
mkdir o; find s -depth | bsdcpio -pdm --quiet o; diff -r --no-dereference s o/s; [ "$(stat -c '%n %a %Y' s/* )" = "$(cd o; stat -c '%n %a %Y' s/*)" ]; [ o/s/b -ef o/s/h ]; echo "ok: bsdcpio -p"
# mtree with checksums, and WARC
bsdtar -c --format=mtree --options='sha256,size,type' -f x.mtree s; for f in a bin b; do h=$(sha256sum <s/$f | cut -d' ' -f1); grep "^./s/$f " x.mtree | grep -q "sha256digest=$h"; done; echo "ok: mtree checksums"
bsdtar -c --format=warc -f w.warc s/a s/bin; bsdtar -xOf w.warc | cmp - <(cat s/a s/bin); echo "ok: WARC"
