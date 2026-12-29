NAME=zip-over-4gib
set -euo pipefail
dnf -y install bsdtar unzip python3 >/tmp/dnf.log 2>&1 || { tail -20 /tmp/dnf.log; exit 1; }
rpm -q libarchive bsdtar
W=/var/tmp/$NAME; rm -rf $W; mkdir $W; cd $W
cat > z.py <<'EOP'
import zlib,struct,os
M=1<<20;N=4500
c=zlib.compressobj(9,zlib.DEFLATED,-15);blk=c.compress(bytes(M))+c.flush(zlib.Z_FULL_FLUSH);end=c.flush()
crc=0;z=bytes(M)
for i in range(N): crc=zlib.crc32(z,crc)
size=N*M;cs=len(blk)*N+len(end);ux=struct.pack('<HHII',0x5855,8,0,0)
name=b'big.bin';out=open('mac.zip','wb');cd=b''
def ent(name,data,crc,cs,us):
  global cd
  off=out.tell()
  out.write(struct.pack('<IHHHHHIIIHH',0x04034b50,20,8,8,0,33,0,0,0,len(name),len(ux))+name+ux)
  for d in data: out.write(d)
  out.write(struct.pack('<IIII',0x08074b50,crc,cs&0xffffffff,us&0xffffffff))
  cd+=struct.pack('<IHHHHHHIIIHHHHHII',0x02014b50,0x315,20,8,8,0,33,crc,cs,us&0xffffffff,len(name),len(ux),0,0,0,0o100644<<16,off)+name+ux
ent(name,(blk if i<N else end for i in range(N+1)),crc,cs,size)
s=b'hello after the big one\n';k=zlib.compressobj(9,8,-15);d=k.compress(s)+k.flush();ent(b'small.txt',[d],zlib.crc32(s),len(d),len(s))
o=out.tell();out.write(cd+struct.pack('<IHHHHIIH',0x06054b50,0,0,2,2,len(cd),o,0))
EOP
python3 z.py; ls -l mac.zip   # same fields as Archive Utility and ditto write; size modulo 4 GiB is 423624704
unzip -tq mac.zip
[ "$(bsdtar -xOf mac.zip small.txt)" = "hello after the big one" ]
rc=0; bsdtar -xOf mac.zip big.bin > >(wc -c > n) || rc=$?; sleep 2
echo "bsdtar: exit code $rc, $(cat n) of 4718592000 bytes"; [ $rc = 0 ] && [ "$(cat n)" = 4718592000 ]

