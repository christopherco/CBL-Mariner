set -euo pipefail
dnf -q install -y iptables-nft iproute iputils >/dev/null 2>&1
modprobe br_netfilter
for ns in nb na nc; do ip netns del $ns 2>/dev/null || true; ip netns add $ns; done
ip -n nb link add br0 type bridge
ip -n nb link set br0 up
for i in a c; do
  ip -n nb link add v$i type veth peer name eth0 netns n$i
  ip -n nb link set v$i master br0 up
  ip -n n$i link set eth0 up
done
ip -n na addr add 10.9.0.1/24 dev eth0
ip -n nc addr add 10.9.0.2/24 dev eth0
nb() { ip netns exec nb "$@"; }
ping_works() { ip netns exec na ping -c 2 -W 2 10.9.0.2 >/dev/null; }
sleep 2
nb iptables -P FORWARD DROP
nb sysctl -w net.bridge.bridge-nf-call-iptables=0
ping_works && echo 'Setting off: the packets pass'
nb sysctl -w net.bridge.bridge-nf-call-iptables=1
if ping_works; then echo 'Setting on: iptables did not drop the packets'; exit 1; fi
echo 'Setting on: iptables drops the packets'
nb iptables -A FORWARD -s 10.9.0.0/24 -p icmp -j ACCEPT
ping_works && echo 'Setting on: a rule lets them pass'
nb iptables -nvL FORWARD
[[ "$(nb iptables -nvxL FORWARD | awk '/ACCEPT.*icmp/ || /ACCEPT +1 / {print $1}')" -ge 4 ]]
for ns in nb na nc; do ip netns del $ns; done
