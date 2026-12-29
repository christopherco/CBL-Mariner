set -e
dnf -q install -y gcc libarchive-devel pkgconf-pkg-config >/dev/null 2>&1
rpm -q libarchive libarchive-devel
d=$(mktemp -d /root/dev.XXXX); cd $d
cat > t.c <<'C'
#include <archive.h>
#include <archive_entry.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>
#define SZ 0x90000
#define CK(a,x) do{int r_=(x);if(r_!=ARCHIVE_OK){printf("line %d: %d %s\n",__LINE__,r_,archive_error_string(a));exit(1);}}while(0)
static char in[SZ],want[SZ],got[SZ],mem[1<<20];
int main(void){
 struct archive*a;struct archive_entry*e;size_t used=0;
 printf("header %s library %s\n",ARCHIVE_VERSION_ONLY_STRING,archive_version_details());
 if(archive_version_number()!=ARCHIVE_VERSION_NUMBER)return 2;
 memset(in,'a',SZ);memset(want+0x10000,'a',0x1000);memset(want+0x80000,'a',0x1000);
 a=archive_write_new();CK(a,archive_write_set_format_pax(a));CK(a,archive_write_add_filter_zstd(a));
 CK(a,archive_write_open_memory(a,mem,sizeof mem,&used));
 e=archive_entry_new();archive_entry_copy_pathname(e,"file");archive_entry_set_mode(e,S_IFREG|0640);archive_entry_set_size(e,SZ);
 archive_entry_sparse_add_entry(e,0x10000,0x1000);archive_entry_sparse_add_entry(e,0x80000,0x1000);
 archive_entry_xattr_add_entry(e,"user.k","v",1);
 CK(a,archive_write_header(a,e));archive_entry_free(e);
 if(archive_write_data(a,in,SZ)!=SZ)return 3;
 CK(a,archive_write_close(a));CK(a,archive_write_free(a));
 a=archive_read_new();CK(a,archive_read_support_format_all(a));CK(a,archive_read_support_filter_all(a));
 CK(a,archive_read_open_memory(a,mem,used));CK(a,archive_read_next_header(a,&e));
 if(archive_entry_size(e)!=SZ||archive_entry_perm(e)!=0640||archive_entry_xattr_count(e)!=2)return 4; /* stored as SCHILY.xattr and LIBARCHIVE.xattr */
 int fd=open("out",O_RDWR|O_CREAT|O_TRUNC,0600);CK(a,archive_read_data_into_fd(a,fd));
 if(ftruncate(fd,SZ)||pread(fd,got,SZ,0)!=SZ||memcmp(got,want,SZ))return 5;
 if(archive_read_next_header(a,&e)!=ARCHIVE_EOF)return 6;
 CK(a,archive_read_free(a));puts("sparse file with a trailing hole is identical");return 0;}
C
sed 's/ARCHIVE_VERSION_ONLY_STRING/ARCHIVE_VERSION_STRING/' -i t.c
gcc -Wall -o t t.c $(pkg-config --cflags --libs libarchive); ./t
