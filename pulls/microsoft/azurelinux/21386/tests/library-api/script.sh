NAME=library-api
set -euo pipefail
dnf -y install bsdtar libarchive-devel gcc pkgconf-pkg-config >/tmp/dnf.log 2>&1 || { tail -20 /tmp/dnf.log; exit 1; }
rpm -q libarchive bsdtar
W=/var/tmp/$NAME; rm -rf $W; mkdir $W; cd $W
cat > t.c <<'C'
#include <archive.h>
#include <archive_entry.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#define OK(x) do{int r_=(x);if(r_!=ARCHIVE_OK){printf("line %d: %d %s\n",__LINE__,r_,archive_error_string(a));exit(1);}}while(0)
int main(int c,char**v){ size_t cap=40<<20,used=0,L=3000000; char*buf=malloc(cap),*d=malloc(L),*o=malloc(L); unsigned s=1;
 for(size_t i=0;i<L;i++){s=s*1103515245+12345;d[i]="abcdefgh"[(s>>16)&7];}
 int f=atoi(v[1]); struct archive*a=archive_write_new(); struct archive_entry*e;
 OK(archive_write_set_format(a,f)); if(v[2][0]!='-')OK(archive_write_add_filter_by_name(a,v[2]));
 if(c>3){OK(archive_write_set_options(a,v[3]));OK(archive_write_set_passphrase(a,"secret"));}
 OK(archive_write_open_memory(a,buf,cap,&used));
 for(int i=0;i<20;i++){char n[32];sprintf(n,"dir/file%02d",i);e=archive_entry_new();archive_entry_set_pathname(e,n);archive_entry_set_filetype(e,AE_IFREG);archive_entry_set_perm(e,0640);archive_entry_set_size(e,L/20*(i+1));archive_entry_set_mtime(e,1700000000+i*2,0);
  OK(archive_write_header(a,e)); if(archive_write_data(a,d,L/20*(i+1))!=(la_ssize_t)(L/20*(i+1))){printf("write %s\n",archive_error_string(a));return 1;} archive_entry_free(e);}
 OK(archive_write_close(a));OK(archive_write_free(a));
 a=archive_read_new();archive_read_support_filter_all(a);archive_read_support_format_all(a);if(c>3)OK(archive_read_add_passphrase(a,"secret"));
 OK(archive_read_open_memory(a,buf,used)); int n=0,r;
 while((r=archive_read_next_header(a,&e))==ARCHIVE_OK){if(archive_entry_filetype(e)!=AE_IFREG)continue;int i=atoi(strstr(archive_entry_pathname(e),"file")+4);
  la_ssize_t z=archive_read_data(a,o,L);if(z!=(la_ssize_t)(L/20*(i+1))||memcmp(o,d,z)||archive_entry_mtime(e)!=1700000000+i*2){printf("%s differs (%zd): %s\n",archive_entry_pathname(e),z,archive_error_string(a));return 1;}n++;}
 if(r!=ARCHIVE_EOF||n!=20){printf("read %d entries, %d %s\n",n,r,archive_error_string(a));return 1;}
 printf("%s, %s: 20 files, %zu bytes ok\n",archive_format_name(a),v[2],used);OK(archive_read_free(a));return 0;}
C
gcc -Wall -O2 t.c -o t $(pkg-config --cflags --libs libarchive); ldd t | grep libarchive
for f in gzip bzip2 xz zstd lz4 lzma; do ./t 196608 $f; done
for f in 65540 327680 917504 655360 262144; do ./t $f -; done   # cpio newc, zip, 7zip, xar, ISO 9660
./t 327680 - zip:encryption=aes256

