dnf -y install bsdtar >/dev/null 2>&1
rpm -q libarchive; export TZ=UTC; W=/var/tmp/old7z; rm -rf $W; mkdir -p $W/s; cd $W
touch -d '1965-03-04 05:06:07' s/y1965; touch -d '1969-12-31 23:59:58' s/y1969; touch -d '1970-01-01 00:00:01' s/y1970; touch -d '2024-02-29 12:34:56' s/y2024
bad=0; ls_t() { (cd $1; stat -c '%n %y' y*); }
ls_t s >want; cat want
for f in pax xar 7zip; do
  mkdir o.$f; bsdtar -c --format=$f -f a.$f -C s y1965 y1969 y1970 y2024 && bsdtar -xf a.$f -C o.$f || bad=1
  ls_t o.$f >got; if diff want got; then echo "ok: $f"; else echo "FAILED: $f"; bad=1; fi
done
exit $bad
