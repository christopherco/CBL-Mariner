set -euo pipefail
dnf -q install -y e2fsprogs xfsprogs btrfs-progs fio python3 >/dev/null 2>&1
cat >/tmp/work.py <<'E'
import fcntl, hashlib, json, os, random, struct, sys
top, phase = sys.argv[1:]
random.seed(7)
if phase == 'write':
    sums = {}
    os.makedirs(top + '/d/e')
    for i in range(300):
        path = f'{top}/d/{i}'
        data = bytearray(random.randbytes(random.choice((10, 5000, 70000, 900000))))
        with open(path, 'wb') as f:
            f.write(data); f.flush(); os.fsync(f.fileno())
            if i % 3 == 0:      # Change the middle, and append.
                part = random.randbytes(len(data) // 3)
                f.seek(len(data) // 4); f.write(part)
                data[len(data) // 4:len(data) // 4 + len(part)] = part
                f.seek(0, 2); f.write(b'tail' * 999); data += b'tail' * 999
            if i % 5 == 0:      # Preallocate, and use half of it.
                f.flush()
                os.posix_fallocate(f.fileno(), len(data), 200000)
                f.seek(len(data)); f.write(b'x' * 100000)
                data += b'x' * 100000 + bytes(100000)
            f.flush(); os.fsync(f.fileno())
            if i % 7 == 0:
                new = f'{top}/d/e/{i}'
                os.rename(path, new); os.fsync(f.fileno()); path = new
        if i % 11 == 0:
            os.unlink(path)
        else:
            sums[path] = hashlib.sha256(data).hexdigest()
    fd = os.open(top + '/d', os.O_RDONLY); os.fsync(fd); os.close(fd)
    json.dump(sums, open('/tmp/sums.json', 'w'))
elif phase == 'crash':          # The file system stops at once, without writing its log.
    fd = os.open(top, os.O_RDONLY)
    fcntl.ioctl(fd, 0x8004587d, struct.pack('I', 2))
else:
    sums = json.load(open('/tmp/sums.json'))
    bad = [p for p, s in sums.items() if not os.path.exists(p) or hashlib.sha256(open(p, 'rb').read()).hexdigest() != s]
    print(f'{len(sums)} files checked, {len(bad)} wrong', bad[:5])
    sys.exit(bool(bad))
E
mkdir -p /mnt/fs
for kind in ext4 ext4-fast-commit xfs btrfs; do
  echo "== $kind"
  umount /mnt/fs 2>/dev/null || true
  rm -f /var/fs.img; truncate -s 1500M /var/fs.img
  case $kind in
    ext4) mkfs.ext4 -q /var/fs.img;;
    ext4-fast-commit) mkfs.ext4 -q -O fast_commit /var/fs.img;;
    xfs) mkfs.xfs -q /var/fs.img;;
    btrfs) mkfs.btrfs -q /var/fs.img;;
  esac
  mount -o loop /var/fs.img /mnt/fs
  dev="$(findmnt -no SOURCE /mnt/fs)"
  fio --name=verify --directory=/mnt/fs --size=100M --rw=randrw --bsrange=4k-64k --ioengine=io_uring --iodepth=16 \
    --direct=1 --verify=crc32c --verify_fatal=1 --do_verify=1 --output=/tmp/fio.log || { cat /tmp/fio.log; exit 1; }
  grep -E 'err=' /tmp/fio.log
  rm /mnt/fs/verify*
  python3 /tmp/work.py /mnt/fs write
  if [[ $kind == ext4-fast-commit ]]; then head -n 4 "/proc/fs/ext4/${dev#/dev/}/fc_info"; fi
  if [[ $kind != btrfs ]]; then python3 /tmp/work.py /mnt/fs crash; fi
  umount /mnt/fs
  mount -o loop /var/fs.img /mnt/fs
  dmesg | grep -iE 'recover' | tail -n 1 || true
  python3 /tmp/work.py /mnt/fs check
  [[ $kind != btrfs ]] || btrfs scrub start -B /mnt/fs | grep -i 'error summary'
  umount /mnt/fs
  case $kind in
    ext4*) e2fsck -fn /var/fs.img;;
    xfs) xfs_repair -n /var/fs.img >/dev/null 2>&1;;
    btrfs) btrfs check /var/fs.img 2>&1 | tail -n 3;;
  esac
done
rm /var/fs.img
echo 'All data is intact'
