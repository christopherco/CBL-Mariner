set -euo pipefail
dnf -q install -y podman curl >/dev/null 2>&1
# The network configuration of this VM matches all Ethernet devices. Keep it away from those of containers.
printf '[Match]\nKind=veth\n[Link]\nUnmanaged=yes\n' >/etc/systemd/network/10-veth.network
networkctl reload
image=mcr.microsoft.com/azurelinux/base/python:3
podman rm -fa -t 0 >/dev/null 2>&1 || true
podman pull -q "$image"
podman network exists testnet || podman network create testnet >/dev/null
echo "Storage: $(podman info -f '{{.Store.GraphDriverName}}')"
podman run -d --name web --network testnet -p 8080:80 --memory 200m --pids-limit 100 "$image" \
  python3 -c '
import http.server, os
os.makedirs("/w"); os.chdir("/w")
open("big", "wb").write(bytes(range(256)) * 80000)
http.server.test(http.server.SimpleHTTPRequestHandler, port=80)' >/dev/null
for _ in $(seq 60); do curl -sf -m 5 -o /dev/null http://127.0.0.1:8080/ && break; sleep 1; done
want="$(python3 -c 'import hashlib; print(hashlib.sha256(bytes(range(256)) * 80000).hexdigest())')"
got="$(curl -sf http://127.0.0.1:8080/big | sha256sum | cut -d' ' -f1)"
[[ "$got" == "$want" ]]
echo 'Published port: 20 MB arrived intact'
got="$(podman run --rm --network testnet "$image" python3 -c '
import hashlib, urllib.request
print(hashlib.sha256(urllib.request.urlopen("http://web/big").read()).hexdigest())')"
[[ "$got" == "$want" ]]
echo 'Between containers: 20 MB arrived intact'
limits="$(podman exec web cat /sys/fs/cgroup/memory.max /sys/fs/cgroup/pids.max | xargs)"
echo "Limits: $limits"
[[ "$limits" == '209715200 100' ]]
echo '== A container that uses more than its memory is killed'
code=0
podman run --rm --memory 100m --memory-swap 100m "$image" python3 -c 'x = b"a" * 300_000_000' || code=$?
echo "Exit code $code"
[[ $code == 137 ]]
echo '== Changing a file of the image does not change the image'
podman run --rm "$image" sh -c 'echo changed >>/etc/passwd && mv /etc/passwd /etc/moved && tail -n 1 /etc/moved' >out.txt
cat out.txt
[[ "$(cat out.txt)" == changed ]]
podman run --rm "$image" cat /etc/passwd >passwd.txt
grep root passwd.txt
if grep -x changed passwd.txt; then exit 1; fi
podman run --rm "$image" python3 -c 'import urllib.request; print("Internet:", urllib.request.urlopen("https://packages.microsoft.com/").status)'
podman rm -fa -t 0 >/dev/null
podman network rm testnet >/dev/null
