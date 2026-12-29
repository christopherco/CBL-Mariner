# Archives from the upstream test suite of 3.8.9. Each check names the correct behaviour.
dnf -q install -y bsdtar bsdunzip xz >/dev/null 2>&1 || exit 1
rpm -q libarchive bsdtar bsdunzip
d=$(mktemp -d /root/repro.XXXX); cd $d; bad=0
ok(){ echo "ok:   $*"; }; no(){ echo "FAIL: $*"; bad=1; }
un(){ base64 -d | xz -dc > "$1"; }
echo '/Td6WFoAAATm1rRGAgAhARwAAAAQz1jM4L//ASddAABv/f//o7f/Rz5IFXI5YVG4kijmo4YH+e7kHoLTL8U6PAFLsX7JiopNL6MN2X+m44wjEVPgWRjFdYrid/dE790OjkefKvT4aQU/w/F6WW2mI68bS1c6E9F/onDUj77B3aMYsJBpBt2iPn6upTslYoQoNlRll/Wf9ebITIZvl9sE8zPuZdQR76AcPSfHwMCU+gdODno6riIOc8MgGRn00NHBf/2fIqpy+rJQ1HleH1hEaroP74w3Ud/uXqQPX0bJLH6hLxl2uc3IpxhUC67DyWmZSnTtSkDWaQKbxn26JBKrhXP95t3NG4nNjuM8SRLPs5yhwsYLXlGwNElL3XLMnVvHSMBlUmyG/0yxxTd71ZZz1vwTtWrW6CTWR+KFQ4i0iSlFP4LtN64AACiB4OnybvaHAAHDAoCAAwDfFagJscRn+wIAAAAABFla' | un zisofs.iso
echo '/Td6WFoAAATm1rRGAgAhARwAAAAQz1jM4AoOCfJdAA+oE3AAECDbqBaQRdx+yHkhG6gPq8KUIdu4zgS6M2XW2NwqRVti/jDLJBLsuMfcMOk5kgpc3UBcNlJHc/uiORzRcmsXsRPIcvh2/AIzkV84zqtwUkydzY+yyV+TsBdINPZxj7APJqXTqi3j12nqnWRVb+tweS5RZXklKxa8QThbKG13PFJPu0QC0u9di7xEPodujROSZsp4S04fGehd7p7EQp20dt7MDlmL0QGbeUrfvA84DxRNBZnPRJwjC5tkzaqPt5otvrbcJHH/T1mH+4gmFBz18/jj/nPstdz8L/tw1Gn1jiwDvFT5rWuRNKXPAphAvl0M4PqvVoEtXgkFjD7r38E+3wpTqKdEkHQHXzmCguao0VMPSLuOom6IehNWVhHkzNUD3C9VGCS43yxKQIh2p9rJdmR57hSPx/B+T9h4emJxu9ny1UAuUV8+0dPeLwXNWaH7rLyzaO+6RDG0yBavy/tfVrM8ZdlI0rQQGWH1DguazgEe/uUf5R/hUudTcY9+slinqvcSDI6ZnC81/3AqoI5Obef8a+y3K/6pP793UWJ9Ct5A7cdqjSQF1kgrzwVd1zmxpK+vwUcAQ9RbP1v8j+y6bCFJ1/GbMUa4jdT+s67eaaevd5N2iGsvvzuW6AKUiWbRQwHw7MwHy9b4vjpQpktHCy/nJcqj2seCYpSA/zUiVeK7e0M5lExevvMW2Yca1O6a8ocfAcmfBTv2M6ww5l3p4yhed9QTrDRKXFYxcNzig0nYbphghcFHjvxE0DMXuGcFb5rRQ2gaWRPuNKEoCvtTXcETEy4Bqw0Qs4HYePMp3dMtp6wJ8lqI3KFhfr7iWlzq4b2TT2L7uc1qcr2Cl23tj3rrU4oplV73N/GrBiMx744SKCJB87Oxi6A1yKr8ZoAFuAnTstj92n8zaOJ6tkIy/tCmKLvQEBf7U01AH346kMJjprl/A7p4u/V0bK0dnEMmnGVi0RNDnq0WzpshaPgIoptJLhXKvKDGIzQaqzWOA4hCvKXlZwGv/DlYkjtbfiRdoWA2UEPuZnxE41OOPaT278F1x4h1/Mp0klbpBcd5ODSxxj/fm4i5vwFyZjlNq+f2YRBBWxjnFAe6pz+NMDnSFqm0l83YQ3pFgTgjg5e5xQNmNfMV7KAkUTFLOuD9noKhQNAkBsTOwSRiJEPJxvtV3UMvb75Op1S8s8/uot4jJs2eJvAVotTOXSZRxF/PO2ubjGr0cCQXrb8fFIinAp9FhIMWX56jxEicgNh2CpXlT1n69R/CEycTWj1w7vhzTuHi6nBlmYKdbtAE600e6OzckpEF0pgdNasJvzql8DZL4h3ZzyndPqV8YLsqzYFZC9sUdZpvMaidqHaZ6uDnbVYxOtNsUrhyI1gTukaouVf3ETFnBEv2lH4b1R31uBZA9Wygac3SRdN7tBuHAdgQVmnqO+4k9z7bbcY3+sFAHYlgcLRcj+hGEeGWEnyF0dU9fvf7zGyPT3rL6z1EKz5SILmGzTz6J2eS/nDbXuG5KdEHbNmE44ac6S+vEkdb37rWFFeuX3F9DmHW5lt1hFkuh/Du3rudPLnUu+7SVnM5PE51Vic8oPpj8UHbpBw5rnffdLIgaUdePgtpUek56AK078gZvZs/Oi1IUUw1B3tQ7VRmNTZEkWgIjNpKKDfRNhckGuZV3ROZa6fg1GXCRs6MKyNROS94yRBaiCj9AM7oZ+O1cHb4XFYiHAT9uAO6pxUzK+7/jUe1jl56Cv2h+CPbkxpoXuQ2ATE/WWekNmC68y74b6Kq721Q/OP6DQ24OvFYOzyHuXMePC5awMM+Do7kL3Q5oj2lNXbm53Jj2LPbEznAUNOKqqVgHkf+jXEdv4Q+456luAUXeoLNCnjy9YG+VcSZFpJ9WEvW9uxsuhMxPJP7hdAQsaSeae8lUpA2/ZWoD+WmneQ98+wgwM2H2uwVdmiSacFbifA+3r+SBiZTcrm/QjeOufcvnx8gSQM1uEr+nGeYkpiRIHOAhpkeJTYM0zjPUw16xIq612BLLYp/pivdj//DBR/nZsm5Ir7zbXhHEXDCNjsjJD5pQ9/z2Rb2R+dxQOCrO6qMWGgbftdU6lnZSvx7FH0P3XVzvCLZ+xcrlgnnlGy2XhujU8wqP/GfhaHTl0W2L6a/g9Rd9hZZnRlLKplp8/hEs8A1FWnNIaUjHs/jt6Z0ppho9MwTg5OxVny19Zhs+NsF6JIcyHMK/vjq/GNp7cITE0PFKzIzaWv50q9br35zNqmkIM6O0evMfexPSMI3yrtbmkNTfNnNEI9yqFxfJNha1PMOwGrSa2T+W/QnAWRfMzOAJy68olr1Bv6NAvhusaREmoJ8GuHM+E3phfoWObyxGBnhl5DHof1nupwGwQXS66Q9NIulZyc+n8Fhtd/JN7f8yhVD26RxO2Ejse5tsI2OGQ8oq1nPRh74d9BcMvPPuQeNQzhHpsd4liGdb9ZRlSVDP8Xteb74G8tqcEJiyuotRWpRl9ATqqgyLVt5rpBFgwrtIxs6pKJZ4FKsB9t1Z+qI5QJ3nZzZEQcN2u3Wn3d0xeS9LAL/eWRq6TOEkmCPQClxrjCFKF0TSE3QnhKjIJj5Q2ly2KETm3jl+jDKWD8KKETAWztOdHlvhx7Ku/QJaOijQraol/MDsByL9g53HS2PooQbsCxfXAVHbJCZXZuc9tdakOK/54EeP+9SJS4PvS0K3lLopACXyF/7mXUbM8p99OzuyGT89i/3MOl+fMCNZQu2lXZqdlY1VeLW+5OTH6nTaVJ9ZSE3XXmmu4GNvEKxm9fgx0aseu8benw0OcBMhwbrXeUGkudcsivgOT/y/YMZMoHJZq7lk33tGLByrtje1U/BXKaq7LH8DcIdbXVfOOJwYL9sxxrVyIRRyX3/aaFQEOtJHeBPjA6pl3ECoErLUlzUgSBwB1j9f7MYmXsdehQvJ8ISiFri9PbjwB5VQtXmYLc95+E49nptHGK0rASInsgEyO+Gc0DUWE8wDfGpEXn6sCOMq03IGDonmHpM3yW9RD8uAgF94AqlCnlk9pJ6eEsdHo35L7Y0TNcflols2D4Ud9SjQiJSE/6xA/A6cMIEkHRqzJO/kX0seqRWcD0pQUer9hj7myRo5qQEzwpy7kGqdrNVBtxtzYS6l+Z3O/+7jI5s4M6QJ3jfOzG8//bsiC9+SsYNqLJ7OqkJb6st0mfJ/XC9MXHI908XyANSB8DVCHiYTfEvI58owRFSOx1FyerUT0jCAIFsToi8oSr8wRJfdTSbgK9jsEF4n0jB/zlq0mqQbL/grYmHrgp3BFY6hZUrtTXm8UNLLK9dgg/RKxJt2dYzaEi51pRTaNy2ICIVF1VMlGhovqfQh3A9usRXNY2dsRa/tcn9M6CRf4dBDD4suR8BsJfwAAAANZVVWtrLDrkAAY4UjxQAAPY9mtyxxGf7AgAAAAAEWVo=' | un celoop.iso.Z
echo '/Td6WFoAAATm1rRGAgAhARwAAAAQz1jM4CCZAGZdACkYSkIQUmW6mVmxRwiDF00kGzQeN2kFoLnWqG3ZtoTFmmYvyhIjNluZdLq5nlfDtau+2VPUOG7dwrbcvdGD/MMVk6UBHOFILIqUoeEAD2btN5/mIpKk5Rn1dErlCJumBii9feIAAAAAAK2iI0VEBUQ9AAGCAZpBAACJrugOscRn+wIAAAAABFla' | un rar5loop.rar
echo '/Td6WFoAAATm1rRGAgAhARwAAAAQz1jM4ADiAF1dACgSvGAol9V+csxDw29cFkJZP2ufymvcNeJ8yu9OggNpwBe2vtdGjUu98JcRHJ8ZU8egujQsMAyWd9yH3jHNOUp21IhGgFUeVGpwac2fjVLAazzTgKD+p4rzTy8WIAAAAAAdjI4Uz33LpAABeeMBAAAAvlKwOLHEZ/sCAAAAAARZWg==' | un exceed_stored.zip
echo '/Td6WFoAAATm1rRGAgAhARwAAAAQz1jM4ANeAIhdACgSvGAol9VdOlEdOF8E8yXimSAMR6AwSMasx6QezHIZ94DAo//9wOHLgKYoVlLVXRAQ2QTpjPkzi5BsYo5+GyL6qI4ZpF8Jz8lunZAZhQiCd0/spxl3qxAM/samXhCr21msn6JJLlskT7r2gIujzGPdhfprPnsvYL6QG/pEcvOMZl4vahceIAAAYwsDL5QtyNkAAaQB3wYAAOh7AgaxxGf7AgAAAAAEWVo=' | un exceed_deflate.zip
echo '/Td6WFoAAATm1rRGAgAhARwAAAAQz1jM4AEwAHtdACgSvGAol9VyStgH2bGHvZrgIl6Oae7eHZEL/zU7Gw2KcYiNliAiYia5ywlksSFmGWl5rNIftIwWDdNUSbU1N8/MlUZOZOjqpGV9TsuCiG++7H6FwwEYTl42WCJFAZ91I0YpCOj2GY+U/94omWV0XIEoeX5L/AU5tXN5AAAAGDWUL4G6QugAAZcBsQIAAAcmHFixxGf7AgAAAAAEWVo=' | un dotdot.zip

echo "--- ISO whose zisofs header claims a block size of 4 bytes (heap overflow on 32 bit)"
timeout 20 bsdtar -tvf zisofs.iso; rc=$?
max=$(timeout 20 bsdtar -tvf zisofs.iso | awk '/^-/{if($5>m)m=$5}END{printf "%d", m}')
[ $rc = 0 ] && [ "$max" -lt 1048576 ] && ok "bogus size ignored ($max)" || no "exit $rc, size $max accepted"

echo "--- ISO with a Rock Ridge CE entry that points to itself"
timeout 20 bsdtar -tf celoop.iso.Z >out 2>err; rc=$?; tail -2 err
[ $rc = 1 ] && [ -s err ] && ok "rejected with an error" || no "exit $rc instead of an error"

echo "--- RAR5 that made the reader loop forever"
timeout 20 bsdtar -xOf rar5loop.rar >out 2>err; rc=$?; tail -2 err
[ $rc -lt 124 ] && ok "terminates, exit $rc" || no "exit $rc (124 is the time limit)"

for k in stored deflate; do
  echo "--- ZIP entry ($k) with more data than it declares"
  timeout 20 bsdtar -xOf exceed_$k.zip >out 2>err; rc=$?; cat err
  [ $rc != 0 ] && [ $rc -lt 124 ] && [ "$(cat out)" = "hello world" ] && ok "reported, declared part intact" || no "exit $rc, output $(wc -c <out) bytes"
done

echo "--- ZIP with symlinks to .. for bsdunzip"
mkdir u; (cd u; timeout 20 bsdunzip ../dotdot.zip; echo "exit $?"; ls -la)
[ ! -L u/dotdot ] && [ ! -L u/traildot ] && [ -f u/safe.txt ] && ok "insecure symlinks skipped" || no "insecure symlink created or safe.txt missing"
exit $bad
