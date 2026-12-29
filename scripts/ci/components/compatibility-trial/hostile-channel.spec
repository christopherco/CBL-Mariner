Name:           hostile-channel
Version:        1
Release:        %autorelease
Summary:        Goes to a channel whose name is a command for GitHub's runner
License:        MIT
BuildArch:      noarch

%description
Goes to a channel whose name is a command for GitHub's runner. The action that uploads packages
prints such a name if two files differ only in case.

%package -n hostile-channel-Foo
Summary:        One of the two

%description -n hostile-channel-Foo
One of the two.

%package -n hostile-channel-foo
Summary:        One of the two

%description -n hostile-channel-foo
One of the two.

%files -n hostile-channel-Foo

%files -n hostile-channel-foo

%changelog
%autochangelog
