set -e
[[ $(gawk 'BEGIN { a[2]; a[1]; PROCINFO["sorted_in"] = "@ind_num_asc"; for (i in a) printf i }') == 12 ]]
