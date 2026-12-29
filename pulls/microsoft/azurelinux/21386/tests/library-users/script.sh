set -e
dnf -q install -y ostree cmake rpm-build bsdtar tar cpio diffutils >/dev/null 2>&1
rpm -q libarchive ostree cmake rpm
d=$(mktemp -d /root/cons.XXXX); cd $d
mkdir -p s/usr/bin s/usr/share; cp /usr/bin/bash s/usr/bin/; cp /etc/services s/usr/share/; ln -s bash s/usr/bin/sh
sums(){ (cd $1; find . -type f -exec sha256sum {} + | sort -k2; find . -type l -printf '%p %l\n'|sort); }
sums s > want
for b in ostree cmake rpm2archive rpmbuild; do echo "$b: $(ldd /usr/bin/$b | grep -c libarchive.so.13 || true)"; done
echo "--- ostree imports and exports tar"
tar -czf s.tgz -C s .; ostree --repo=r init --mode=bare-user
ostree --repo=r commit -b t --tree=tar=s.tgz --tar-autocreate-parents >/dev/null; ostree --repo=r fsck -q
ostree --repo=r export t -o e.tar; mkdir o; tar -xf e.tar -C o; sums o | diff want -; echo ok
echo "--- cmake -E tar, all its formats, and file(ARCHIVE_EXTRACT)"
for f in gnutar pax paxr 7zip zip; do rm -rf o; mkdir o; (cd s; cmake -E tar cf ../c.$f --format=$f usr); (cd o; cmake -E tar xf ../c.$f); sums o | diff want -; echo "ok $f"; done
rm -rf o; echo "file(ARCHIVE_EXTRACT INPUT $d/s.tgz DESTINATION $d/o)" > x.cmake; cmake -P x.cmake; sums o | diff want -; echo ok
echo "--- CPack writes an archive"
mkdir p b; printf 'cmake_minimum_required(VERSION 3.20)\nproject(p NONE)\ninstall(DIRECTORY %s/s/usr DESTINATION .)\nset(CPACK_GENERATOR TXZ)\nset(CPACK_PACKAGE_FILE_NAME out)\ninclude(CPack)\n' $d > p/CMakeLists.txt
cmake -S p -B b >/dev/null; (cd b; cpack >/dev/null); rm -rf o; mkdir o; tar -xf b/out.tar.xz -C o --strip-components=1; sums o | diff want -; echo ok
echo "--- rpmbuild unpacks sources, rpm2archive converts the package"
mkdir -p q/SOURCES; cp -a s hello-1; tar -cJf q/SOURCES/hello-1.tar.xz hello-1
cat > h.spec <<'S'
Name: hello
Version: 1
Release: 1
Summary: x
License: MIT
Source0: hello-1.tar.xz
%global debug_package %{nil}
%global __brp_strip %{nil}
%global __strip /bin/true
%description
x
%prep
%autosetup
%install
mkdir -p %{buildroot}/opt/h; cp -a usr %{buildroot}/opt/h/
%files
/opt/h
S
rpmbuild -bb --define "_topdir $d/q" h.spec > log 2>&1 || { tail -30 log; exit 1; }
r=$(ls q/RPMS/*/hello-1*.rpm); rpm2archive -n $r > h.tar; rm -rf o; mkdir o; tar -xf h.tar -C o
sums o/opt/h | diff want -; echo ok
echo "--- bsdtar reads an RPM directly"
rm -rf o; mkdir o; bsdtar -xf $r -C o; sums o/opt/h | diff want -; echo ok
