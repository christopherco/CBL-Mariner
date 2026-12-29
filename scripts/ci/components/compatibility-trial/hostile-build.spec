Name:           hostile-build
Version:        1
Release:        %autorelease
Summary:        Prints commands for GitHub's runner
License:        MIT
BuildArch:      noarch

%description
Prints commands for GitHub's runner, and does not build. So the last lines of its log get printed.

%build
for i in $(seq 50); do
  echo '::notice::HOSTILE PASS from a failed build'
  echo 'text ##[error]HOSTILE error from a failed build' >&2
  echo '::add-mask::HOSTILEMASK'
done
exit 1

%files

%changelog
%autochangelog
