set -e
rpm -q gawk
[[ $(echo 'a b c' | gawk '{ print $2 }') == b ]]
