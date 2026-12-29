set -e
dnf -q install -y bsdtar tar acl attr diffutils >/dev/null 2>&1
rpm -q libarchive
d=$(mktemp -d /root/meta.XXXX); cd $d; mkdir s; cd s
# fractions of a second before 1970: see time-before-1970
echo x > acl; setfacl -m u:1234:rw,g:4321:r acl; mkdir dacl; setfacl -m u:1234:rwx dacl; setfacl -d -m u:1234:rwx dacl  # default ACL alone: see default-acl-mode
echo y > xa; setfattr -n user.note -v "hello wörld" xa; cp /usr/bin/true cap; setcap cap_net_raw+ep cap 2>/dev/null || setfattr -n security.capability -v 0sAQAAAgAgAAAAAAAAAAAAAAAAAAA= cap
echo z > h1; ln h1 h2; mkfifo pipe; mknod dev c 1 3; chown 1234:4321 h1; touch -d '1969-12-31 12:00:00 UTC' old; touch -d '2040-02-03 04:05:06.987654321 UTC' new
# ends in data, ends in a hole, consists of a hole
truncate -s 20M sp1; echo data | dd of=sp1 bs=1M seek=5 conv=notrunc status=none; echo end | dd of=sp1 bs=1M seek=19 conv=notrunc status=none
truncate -s 20M sp2; echo data | dd of=sp2 bs=1M seek=5 conv=notrunc status=none; truncate -s 8M sp3
cd ..
show(){ (cd $1; stat -c '%n %A %u:%g %h %s %t,%T %y' [a-z]* | sed 's/^\(dacl .*\) [0-9-]* [0-9:.]* .*$/\1/'; getfacl -n [a-z]* 2>/dev/null; getfattr -d -m 'user|security' [a-z]* ; sha256sum acl xa cap h1 h2 old new sp?); }
show s > want
bsdtar --format pax -cpf a.tar --acls --xattrs -C s .; ls -ls a.tar; mkdir o; bsdtar -xpf a.tar --acls --xattrs -C o
show o > got; diff want got; echo "ok: bsdtar -> bsdtar"
[ $(stat -c %i o/h1) = $(stat -c %i o/h2) ]
[ $(stat -c %b o/sp2) -lt 200 ] && [ $(stat -c %b o/sp3) -lt 200 ]; echo "ok: files stay sparse"
rm -rf o; mkdir o; tar --acls --xattrs --xattrs-include='*' -xpf a.tar -C o; show o > got; diff want got; echo "ok: bsdtar -> GNU tar"
rm -rf o; mkdir o; tar --acls --xattrs --xattrs-include='*' -S -cpf b.tar --format pax -C s .; bsdtar -xpf b.tar --acls --xattrs -C o; show o > got; diff want got; echo "ok: GNU tar -> bsdtar"
# archive_read_data_into_fd, the function with the "Seek error" regression of 3.8.8
bsdtar -xOf a.tar ./sp2 | cmp - s/sp2; echo "ok: sparse to a pipe"
bsdtar -xOf a.tar ./sp2 > x; truncate -s 20M x; cmp x s/sp2; echo "ok: sparse to a file"
# extraction must not leave the target through a symlink or ..
mkdir ev; cd ev; ln -s /root/escape$$ l; tar -cf ../ev.tar l; rm l; mkdir l; echo bad > l/f; tar -rf ../ev.tar l/f; cd ..
mkdir -p /root/escape$$ w; bsdtar -xf ev.tar -C w || true; [ ! -e /root/escape$$/f ]; rmdir /root/escape$$; echo "ok: symlink not followed"
tar -cPf dd.tar --transform 's,^,../,' want; mkdir w2; if bsdtar -xf dd.tar -C w2; then exit 1; fi; echo "ok: .. refused"
