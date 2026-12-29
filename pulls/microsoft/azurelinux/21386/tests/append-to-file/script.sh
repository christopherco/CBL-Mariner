dnf -y install bsdtar bsdcat gzip tar diffutils >/dev/null 2>&1
rpm -q libarchive; W=/var/tmp/append; rm -rf $W; mkdir $W; cd $W
echo one >f1; seq 50000 >f2; tar -czf a.tgz f1 f2; gzip -c f2 >f2.gz
bad=0
check() { if [ $2 = 0 ] && cmp want out; then echo "ok: $1"; else echo "FAILED: $1: exit code $2, $(stat -c %s out) of $(stat -c %s want) bytes"; bad=1; fi; }
(echo header; cat f1 f2) >want
bsdtar -xOf a.tgz f1 f2 >out.new; r=$?; (echo header; cat out.new) >out; check "bsdtar to a new file" $r
echo header >out; bsdtar -xOf a.tgz f1 f2 | cat >>out; check "bsdtar through a pipe" ${PIPESTATUS[0]}
echo header >out; bsdtar -xOf a.tgz f1 f2 >>out; check "bsdtar >> file" $?
(echo header; cat f2) >want
echo header >out; bsdcat f2.gz >>out; check "bsdcat >> file" $?
exit $bad
