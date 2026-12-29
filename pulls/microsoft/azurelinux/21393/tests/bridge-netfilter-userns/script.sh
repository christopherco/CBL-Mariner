set -euo pipefail
dnf -q install -y iptables-nft iproute iputils >/dev/null 2>&1
modprobe br_netfilter
cat >/tmp/userns.sh <<'E'
set -euo pipefail
mount -t tmpfs tmpfs /run
mkdir /run/netns
for ns in na nc; do ip netns add $ns; done
ip link add br0 type bridge
ip link set br0 up
for i in a c; do
  ip link add v$i type veth peer name eth0 netns n$i
  ip link set v$i master br0 up
  ip -n n$i link set eth0 up
done
ip -n na addr add 10.9.0.1/24 dev eth0
ip -n nc addr add 10.9.0.2/24 dev eth0
sleep 2
ip netns exec na ping -c 2 -W 2 10.9.0.2 >/dev/null
echo 'Without a rule the packets pass'
iptables -P FORWARD DROP
ls /proc/sys/net/bridge 2>&1 || true
sysctl -w net.bridge.bridge-nf-call-iptables=1 || true
if ip netns exec na ping -c 2 -W 2 10.9.0.2 >/dev/null; then
  echo 'iptables did not drop the bridged packets'; exit 1
fi
echo 'iptables drops the bridged packets'
E
result=0
unshare --user --map-root-user --net --mount bash /tmp/userns.sh || result=1
dmesg | grep br_netfilter || true
exit $result
