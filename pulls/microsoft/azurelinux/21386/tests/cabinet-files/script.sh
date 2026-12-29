NAME=cabinet-files
set -euo pipefail
dnf -y install bsdtar >/tmp/dnf.log 2>&1 || { tail -20 /tmp/dnf.log; exit 1; }
rpm -q libarchive bsdtar
W=/var/tmp/$NAME; rm -rf $W; mkdir $W; cd $W
F=https://download.microsoft.com/download/8/4/A/84A35BF1-DAFE-4AE8-82AF-AD2AE20B6B14/directx_Jun2010_redist.exe
curl -sfL --retry 5 -o dx.exe $F; echo "053f76dcbb28802e23341b6a787e3b0791c0fa5c8d4d011b1044172dbf89c73b  dx.exe" | sha256sum -c
tail -c +155545 dx.exe > in.cab   # the cabinet without the Windows program in front of it
mkdir o; bsdtar -C o -xf in.cab; [ $(ls o | wc -l) = 157 ]; cd o; n=0
for c in *.cab; do bsdtar -xOf $c | sha256sum >> ../sums; bsdtar -tvf $c | awk '{s+=$5}END{print s}' >> ../want; bsdtar -xOf $c | wc -c >> ../got; n=$((n+1)); done
diff ../want ../got; echo "$n cabinets read"
[ "$(sha256sum * | sha256sum)" = "7ae6ef926bec2ed1b96b2eb1b5651ac1fc64002c1f8c7c98dee0306d3921409f  -" ]
sha256sum ../sums

