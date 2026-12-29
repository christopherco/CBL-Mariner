dnf -y install bsdtar python3 diffutils >/dev/null 2>&1
rpm -q libarchive; W=/var/tmp/links; rm -rf $W; mkdir -p $W/s; cd $W
echo first >s/a; ln -s a s/b; echo last >s/z; cat s/a s/z >want; bad=0
for f in pax newc zip 7zip; do bsdtar -c --format=$f -f a.$f -C s a b z; done
# A ZIP file whose symbolic link is compressed, as 7-Zip writes them
python3 - <<'E'
import zipfile as z
with z.ZipFile('a.zip-deflated-link','w',z.ZIP_DEFLATED) as f:
  f.write('s/a','a')
  i=z.ZipInfo('b'); i.create_system=3; i.external_attr=0o120777<<16; i.compress_type=z.ZIP_DEFLATED; f.writestr(i,'a')
  f.write('s/z','z')
E
check() { if [ $2 = 0 ] && cmp want out; then echo "ok: $1"; else echo "FAILED: $1, exit code $2, output:"; od -An -c out; bad=1; fi; }
for f in pax newc zip 7zip zip-deflated-link; do
  bsdtar -xOf a.$f | cat >out; check "$f to a pipe" ${PIPESTATUS[0]}
  bsdtar -xOf a.$f >out; check "$f to a file" $?
done
exit $bad
