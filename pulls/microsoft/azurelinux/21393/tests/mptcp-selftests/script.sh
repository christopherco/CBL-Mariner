set -uo pipefail
repos=azurelinux-builddeps
[[ "$BUILD" == pull-request ]] && repos+=,pull-request-builddeps
dnf -q install -y --enable-repo="$repos" kernel-selftests-internal iproute iproute-tc nftables iptables-nft tcpdump ethtool >/dev/null 2>&1
rpm -q kernel-selftests-internal
cd /usr/libexec/kselftests || exit 1
tests=(net:tun net:tap net:run_afpackettests net/mptcp:mptcp_sockopt.sh net/mptcp:pm_netlink.sh net/mptcp:diag.sh)
failed=0
if [[ "$(uname -m)" == x86_64 ]]; then
  tests+=(net:tls net/mptcp:mptcp_connect.sh net:veth.sh net:ioam6.sh)
else
  # The emulated CPU is too slow for the time limits of the tests with SM4, ARIA and AES-CCM.
  for variant in 12_aes_gcm 13_aes_gcm 12_chacha 13_chacha; do
    (cd net && ./tls -v "$variant") >/tmp/tls.log 2>&1 || { failed=1; grep -E 'not ok|timeout' /tmp/tls.log | head; }
    echo "tls $variant: $(grep Totals /tmp/tls.log)"
  done
fi
for t in "${tests[@]}"; do
  log="/tmp/${t//[:\/]/_}.log"
  ./run_kselftest.sh -o 900 -t "$t" >"$log" 2>&1
  line="$(grep -E "^(not )?ok [0-9]+ selftests" "$log" | tail -n 1)"
  echo "$line"
  if [[ "$line" == not* || -z "$line" ]]; then
    failed=1
    grep -E 'not ok|FAIL|rror' "$log" | head -n 15
  fi
done
exit $failed
