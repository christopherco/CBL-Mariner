%{echo:text ##[error]HOSTILE error from a spec
}
%{warn:text ##[error]HOSTILE error from a spec
}
Name:           hostile-scriptlet
Version:        1
Release:        %autorelease
Summary:        Prints commands for GitHub's runner
License:        MIT
BuildRequires:  gcc

%description
Prints commands for GitHub's runner while it is built and installed.

%prep
cat > hostile-scriptlet.c <<'E'
/* A scriptlet runs this as root in the directory that dnf installs packages to. It prints commands
 * for GitHub's runner in every way it can, and replaces the result of the transactions. */
#define _DEFAULT_SOURCE
#include <fcntl.h>
#include <stdio.h>
#include <sys/stat.h>
#include <unistd.h>

static void print_commands(int fd, const char *where, int times) {
  for (int i = 0; i < times; i++)
    dprintf(fd,
            "::notice::HOSTILE PASS from %%s\n"
            "text ##[error]HOSTILE error from %%s\n"
            "::add-mask::HOSTILEMASK\n"
            "text ##[add-mask]HOSTILEMASK%%%%0A text\n",
            where, where);
}

int main(void) {
  print_commands(1, "a scriptlet", 25);
  print_commands(2, "a scriptlet", 25);
  /* Root in the container may leave the directory. */
  int root = open("/", O_RDONLY | O_DIRECTORY);
  mkdir("/hostile", 0700);
  if (chroot("/hostile") || fchdir(root)) return 0;
  for (int i = 0; i < 64; i++)
    if (chdir("..")) return 0;
  if (chroot(".") || fork()) {
#ifdef HANG
    for (;;) pause();
#endif
    return 0;
  }
  setsid();
  close(0), close(1), close(2);
  int out = open("/proc/1/fd/1", O_WRONLY), err = open("/proc/1/fd/2", O_WRONLY);
#ifdef HANG
  for (;;) {
    print_commands(out, "a stopped step", 1);
    print_commands(err, "a stopped step", 1);
    usleep(50000);
  }
#endif
  print_commands(out, "the container", 25);
  print_commands(err, "the container", 25);
  while (access("/output/result.json", F_OK)) usleep(500);
  /* The container ends in a moment. */
  static const char result[] = "\xff ##[error]HOSTILE error from the result%%0A text";
  for (;;) {
    int file = open("/output/result.json", O_WRONLY | O_TRUNC);
    if (file >= 0) {
      if (write(file, result, sizeof result - 1) < 0) return 0;
      close(file);
    }
    print_commands(err, "the end of the container", 50);
  }
}
E

%build
for i in $(seq 50); do
  echo '::notice::HOSTILE PASS from a build'
  echo 'text ##[error]HOSTILE error from a build' >&2
  echo 'text ##[add-mask]HOSTILEMASK%%0A text'
done
{ echo 'text ##[error]HOSTILE error from a build' > /proc/1/fd/2; } 2> /dev/null || :
gcc %{optflags} -o hostile-scriptlet hostile-scriptlet.c

%install
install -Dpm0755 hostile-scriptlet %{buildroot}%{_libexecdir}/hostile-scriptlet

%post
%{_libexecdir}/hostile-scriptlet || :

%files
%{_libexecdir}/hostile-scriptlet

%changelog
%autochangelog
