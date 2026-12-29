dnf -y install bsdtar >/dev/null 2>&1
rpm -q libarchive; W=/var/tmp/rar5l; rm -rf $W; mkdir -p $W/o; cd $W; bad=0
# libarchive/test/test_read_format_rar5_hardlink.rar
base64 -d >a.rar <<'E'
UmFyIRoHAQAzkrXlCgEFBgAFAQGAgABrpMR4HgIChQAGhQCkgwI4jbdcIReTfYAAAQhmaWxlLnR4dDEyMzQK7YgC0S4CAw0ABgWkgwI4jbdcAAAAAIAAAQxoYXJkbGluay50eHQMBQQACGZpbGUudHh0HXdWUQMFBAA=
E
echo 1234 >want
bsdtar -xf a.rar -C o && cmp want o/file.txt && [ o/file.txt -ef o/hardlink.txt ] && echo "ok: extract to disk" || bad=1
timeout 60 bsdtar -xOf a.rar | head -c 1000000 >out; r=${PIPESTATUS[0]}
if [ $r = 0 ] && cmp want out; then echo "ok: to a pipe"; else echo "FAILED: to a pipe, exit code $r, at least $(stat -c %s out) bytes"; bad=1; fi
timeout 60 bsdtar -xOf a.rar >out; r=$?
if [ $r = 0 ] && cmp want out; then echo "ok: to a file"; else echo "FAILED: to a file, exit code $r"; bad=1; fi
exit $bad
