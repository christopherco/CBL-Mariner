NAME=self-extracting-cabinet
set -euo pipefail
dnf -y install bsdtar >/tmp/dnf.log 2>&1 || { tail -20 /tmp/dnf.log; exit 1; }
rpm -q libarchive bsdtar
W=/var/tmp/$NAME; rm -rf $W; mkdir $W; cd $W
F=https://download.microsoft.com/download/8/4/A/84A35BF1-DAFE-4AE8-82AF-AD2AE20B6B14/directx_Jun2010_redist.exe
curl -sfL --retry 5 -o dx.exe $F; echo "053f76dcbb28802e23341b6a787e3b0791c0fa5c8d4d011b1044172dbf89c73b  dx.exe" | sha256sum -c
rc=0; n=$(bsdtar -tf dx.exe | wc -l) || rc=$?; echo "bsdtar -tf: exit code $rc, $n files"; [ $rc = 0 ] && [ "$n" = 157 ]

