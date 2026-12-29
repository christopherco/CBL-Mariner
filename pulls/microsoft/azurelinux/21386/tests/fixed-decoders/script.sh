dnf -y install bsdtar diffutils python3 >/dev/null 2>&1
rpm -q libarchive; W=/var/tmp/decoders; rm -rf $W; mkdir -p $W; cd $W; bad=0
# libarchive/test/test_read_format_rar3_lowdist_reset.rar (compressed) and test_read_format_cab_lzx_16bit.cab
python3 - <<'E' || { echo "the samples are damaged"; exit 1; }
import base64,zlib,hashlib
r=zlib.decompress(base64.b64decode('eNoLSixSlGJnOD+hmIGBlwECsgJLGBoMGV4xMjA4ALnMdyx+5IPEZU0FGRSAdE5+eUpmcYluUWpxaoleUmaeIBiIhoaGJinRDaQRDVJDQ2fiAYJQ5weCfQADDgwODQcZHRsPMTk1HWZ2bj7C4tJylNW19RibW9txdvf2ExweHSc5PTv/tOtPeP81YTgGQU07o6NnYGRiZmFlY+fEmQtXbg85YlvN4MDOAAA+AJxE'))
assert hashlib.sha256(r).hexdigest()=='45ca17d52b91a6f24c48fe5d79b04cb26052f7e1d732d8bf8e459c433540f916'
c=base64.b64decode('TVNDRgAAAACCAAAAAAAAACwAAAAAAAAAAwEBAAEAAAAAAAAARgAAAAEAAw8QAAAAAAAAAAAAIQAAACAAbHp4MTYuYmluAAAAAAA0ABAAABADAWdFq4nvzQLwCyIF7ff7AOgAAAAAAAAAAH+I//8A4AAAAAAAAAIA/yH//6rKAKgAAA==')
assert len(c)==130
open('a.rar','wb').write(r); open('a.cab','wb').write(c)
b=list(range(0x28))+[2,3,4,5,6,7,0xd,0xe,0xf]+list(range(0x28,0x37))
open('want.rar','wb').write(bytes(b)); open('want.cab','w').write('AB'*8)
E
for f in rar cab; do bsdtar -xOf a.$f >out; r=$?; if [ $r = 0 ] && cmp want.$f out; then echo "ok: $f"; else echo "FAILED: $f, exit code $r"; bad=1; fi; done
exit $bad
