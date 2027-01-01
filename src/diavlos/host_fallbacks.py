# SPDX-License-Identifier: Apache-2.0
"""Commands for a session host without what Linux has: `/proc`, `timeout`, `findmnt`, `pgrep -s`.

This module only renders text, so it can be imported on every system. The caller can be another
machine than the session host, so Python can't tell which commands the host needs. The shell tests
on the host for what a command needs, such as `/proc` or `findmnt`, and runs the replacement only
without it. The functions render that test too, so that no caller can leave it out. The exception
is `proc_now_command`, for text that already runs only on a host with `/proc`. Use `IS_MACOS`
only where the replacement itself works on no other system.

`ps` on macOS doesn't report the session of a process, and reports its start only by a clock that
can be changed. The programs here therefore ask the kernel, through the Perl that macOS includes.
They fail if the kernel doesn't answer, so that a process is never taken for another one or for
one that has ended. The table of mounts is read in the same way, because the text that `mount`
prints is ambiguous.
"""

import shlex

PERL = "/usr/bin/perl"
"""The Perl of macOS. Another one on `PATH` could lack a module or the `syscall` function."""

HAS_PROC = "[ -r /proc/self/stat ]"
"""Shell test for a host whose processes are read from `/proc`."""

IS_MACOS = '[ "$(uname -s)" = Darwin ]'
"""Shell test for a host that runs macOS."""

_PERL_VARIABLES = ("PERL5LIB", "PERL5OPT", "PERL_UNICODE")

# 310 is getsid. 336 is proc_info, where call 9 is proc_pid_rusage: its version 0 result holds the
# start of the process at byte 80, in units of a clock that starts at boot and is never set. Only
# root can read it for a process of another user. 202 is sysctl, and 1, 14, 1 is
# kern.proc.pid, which every user can read. Its result starts with the start of the process by the
# clock of the day, in seconds and microseconds. That clock can be set, so `born` tells whether two
# looks saw the same process, but not which of two processes is older. The signals that the process
# catches are at byte 236, where bit 1 is SIGINT.
_PROCESSES = r"""
use strict; use warnings;
$^O eq "darwin" or die "diavlos: this host has no readable /proc and is not macOS\n";
sub sid { return syscall(310, $_[0] + 0) }
sub start {
  my $usage = "\0" x 256;
  return syscall(336, 9, $_[0] + 0, 0, 0, $usage, 0) == 0 ? unpack("x80 Q", $usage) : undef;
}
sub info {
  my ($mib, $info, $size) = (pack("i4", 1, 14, 1, $_[0]), "\0" x 648, pack("Q", 648));
  return syscall(202, $mib, 4, $info, $size, 0, 0) != 0 || !unpack("Q", $size) ? undef : $info;
}
sub born {
  my $info = info($_[0]); return undef if !defined $info;
  my ($seconds, $micros) = unpack("q l", $info); return $seconds * 1000000 + $micros;
}
sub boot {
  my $boot = qx(/usr/sbin/sysctl -n kern.bootsessionuuid);
  $boot =~ /^(\S+)$/ or die "diavlos: macOS did not report its boot\n";
  return $1;
}
sub processes {
  open(my $ps, "-|", "/bin/ps", @_, "-o", "pid=,ppid=,pgid=,stat=") or die "diavlos: ps: $!\n";
  my @found = map { [split] } <$ps>;
  close($ps) or $! == 0 or die "diavlos: ps: $!\n";
  # A list of all processes has this one, so an empty list is a failure.
  @found || $_[0] eq "-p" or die "diavlos: ps listed no process\n";
  return @found;
}
sub stat_line {
  my ($pid, $found) = @_; my ($born, $sid) = (born($pid), sid($pid));
  return undef if !$found || !defined $born || $sid <= 0;
  return "$pid (job) S $found->[1] $found->[2] $sid " . "0 " x 15 . "$born\n";
}
"""
"""Perl functions that read the processes of the host. `processes` returns their ID, parent, group,
and state. `stat_line` renders one as `/proc/<pid>/stat` does, if it can be identified."""

# The signals stay blocked except while the program waits in `sigsuspend`. One that arrives earlier,
# even before its handler is set, is then kept until the wait, and still ends the command.
_TIMEOUT = r"""
use POSIX (); use Time::HiRes;
$ENV{$1} = $2, shift while $ARGV[0] =~ /^(PERL\w+)=(.*)/s;  # for the command only
my $signal = "TERM"; $signal = $1, shift if $ARGV[0] =~ /^-s(\w+)$/;
my ($seconds, $old, $expired) = (shift, POSIX::SigSet->new);
my @blocked = (POSIX::SIGHUP, POSIX::SIGINT, POSIX::SIGTERM, POSIX::SIGALRM, POSIX::SIGCHLD);
POSIX::sigprocmask(POSIX::SIG_BLOCK, POSIX::SigSet->new(@blocked), $old) or exit 125;
setpgrp; my $pid = fork; defined $pid or exit 125;
if (!$pid) { POSIX::sigprocmask(POSIX::SIG_SETMASK, $old); exec { $ARGV[0] } @ARGV; exit 127 }
for my $name (qw(HUP INT TERM)) { $SIG{$name} = sub { $SIG{$name} = "IGNORE"; kill $name, -$$ } }
$SIG{ALRM} = sub { $expired = 1; $SIG{$signal} = "IGNORE"; kill $signal, -$$ };
$SIG{CHLD} = sub { };  # a signal without a handler does not end the wait
$old->delset($_) for POSIX::SIGALRM, POSIX::SIGCHLD;
Time::HiRes::alarm($seconds);
POSIX::sigsuspend($old) until waitpid($pid, POSIX::WNOHANG);
exit($expired ? 124 : $? & 127 ? 128 + ($? & 127) : $? >> 8);
"""

_RECORD = r"""
my $pid = shift; my $line = stat_line($pid, processes("-p", $pid)) or exit 1;
print $line, boot(), "\n";
close(STDOUT) or exit 1;  # as on a full disk
"""

_MATCH = r"""
my $pid = shift; print boot(), " ";
for (1 .. 5) {  # again if the process ends between two looks
  my ($found) = processes("-p", $pid);
  exit 0 if $found ? $found->[3] =~ /^Z/ : !kill(0, $pid) && $!{ESRCH};
  if (my $line = stat_line($pid, $found)) { print $line; exit 0 }
  select(undef, undef, undef, 0.05);
}
exit 1;
"""

_CATCHES_INTERRUPT = r"""
my $info = info(shift); exit(defined $info && unpack("x236 L", $info) & 2 ? 0 : 1);
"""

_TABLE = r"""
my ($group, $session) = @ARGV;
for (processes("-ax")) {
  my ($pid, $parent, $pgid, $state) = @$_;
  next if $state =~ /^Z/ || ($pgid == $group && sid($pid) != $session);
  print " $pid:$parent:$pgid";
}
"""

_NOW = r"""
use Time::HiRes; print int(100 * Time::HiRes::clock_gettime(Time::HiRes::CLOCK_MONOTONIC()));
"""

_SEEN_NOW = r"""
my $start = start($$); defined $start or die "diavlos: macOS did not report a process start\n";
print boot(), " $start\n";
"""

# 1, 49 is kern.procargs2. Its result has the program, the arguments, and the environment, each
# ending with a zero byte. macOS leaves out the environment of the programs that it includes.
_STILL_RUNNING = r"""
sub marked {
  my ($pid, $mark) = @_; return 0 if $mark eq "";
  my ($mib, $text, $size) = (pack("i3", 1, 49, $pid), "\0" x 1048576, pack("Q", 1048576));
  return 0 if syscall(202, $mib, 3, $text, $size, 0, 0) != 0;
  return scalar grep { /$mark/ } split(/\0/, substr($text, 0, unpack("Q", $size)));
}
my ($boot, $seen, $mark, @ids) = @ARGV; exit 0 if boot() ne $boot;
my @found = processes("-ax");
for my $id (@ids) {
  my @members = grep { $_->[3] !~ /^Z/ && sid($_->[0]) == $id } @found or next;
  my %starts = map { $_->[0] => start($_->[0]) } @members;
  my $same = grep { defined && $_ <= $seen } values %starts;
  for (keys %starts) { last if $same; $same = marked($_, $mark) && sid($_) == $id; }
  # The kernel tells the start of another user's process only to root. With a mark, a release has
  # no proof yet that a process is left, so such a one must not make it fail.
  !$same && $mark eq "" && grep { !defined $starts{$_} && sid($_) == $id } keys %starts
    and die "diavlos: can't tell whether session $id is the recorded one\n";
  print $same ? "same" : "other", " $id\n";
}
"""

_KILL_SESSIONS = r"""
use Time::HiRes;
my ($stop, $kill, @ids) = @ARGV; my %ids = map { $_ => 1 } @ids;
sub now { return Time::HiRes::clock_gettime(Time::HiRes::CLOCK_MONOTONIC()) }
sub members {
  return grep { $_ != $$ && $ids{sid($_)} } map { $_->[3] =~ /^Z/ ? () : $_->[0] } processes("-ax");
}
for (["TERM", $stop], ["KILL", $kill]) {
  my ($signal, $seconds) = @$_; my $end = now() + $seconds;
  kill $signal, members();
  while (1) {
    exit 0 if !members();
    last if now() >= $end;
    Time::HiRes::sleep(0.1);
  }
}
print STDERR "diavlos: child processes in sessions @ids survived SIGKILL\n"; exit 1;
"""

# 347 is getfsstat64, where flag 2 means that no file system is asked, so one that hangs can't block
# it. A record has 2168 bytes, with the mount point at byte 88 and the source at byte 1112. The
# table has the name that the volume gives the mount point, which can differ from the given one in
# case and in Unicode form. 11 is _PC_CASE_SENSITIVE.
#
# Only a look at the directory of a mount point tells whether two paths are the same, and that
# directory can be on another mount that hangs. The alarm then ends the program.
_MOUNT_SOURCES = r"""
use strict; use warnings; use File::Basename; use POSIX (); use Unicode::Normalize;
$SIG{ALRM} = "DEFAULT"; alarm 10;
sub fail { print STDERR "diavlos: @_\n"; exit 2 }  # 1 is for a path without a mount
$^O eq "darwin" or fail("this host has no findmnt and is not macOS");
my $size = 2168; my $path = shift;
# The mount point itself isn't looked at, because its file system can hang.
my @parent = stat(dirname($path));
exit 1 if !@parent && ($!{ENOENT} || $!{ENOTDIR});
@parent or fail("can't inspect the parent of $path: $!");
my $exact = (POSIX::pathconf(dirname($path), 11) // 0) == 1;  # Perl returns 0 as "0 but true"
sub name {
  my $name = basename($_[0]); utf8::decode($name);
  return NFD($exact ? $name : CORE::fc(NFD($name)));
}
my $count = syscall(347, 0, 0, 2); $count > 0 or fail("macOS did not list its mounts");
my $table = "\0" x ($size * ($count + 16));
$count = syscall(347, $table, length($table), 2);
$count > 0 or fail("macOS did not list its mounts");
my @sources;
for my $index (0 .. $count - 1) {
  my ($point, $source) = unpack("x88 Z1024 Z1024", substr($table, $index * $size, $size));
  next if name($point) ne name($path);
  my @other = stat(dirname($point)) or next;
  next if "@other[0, 1]" ne "@parent[0, 1]";
  $source =~ s{^fuse-t:/}{}; push @sources, $source;
}
print "$_\n" for @sources; exit(@sources ? 0 : 1);
"""


def has_program(executable: str) -> str:
    """Render a shell test for a program.

    Args:
        executable: The name or path of the program.
    """
    return f"command -v {shlex.quote(executable)} >/dev/null 2>&1"


def has_timeout(executable: str) -> str:
    """Render a shell test for a program that limits time, or its replacement.

    Args:
        executable: The configured program, as for `timeout_fallback`.
    """
    program = has_program(executable)
    return f"{{ {program} || [ -x {PERL} ]; }}" if timeout_fallback(executable) else program


def has_mount_sources(findmnt: str) -> str:
    """Render a shell test for a host on which `mount_sources_command` works.

    Args:
        findmnt: The configured `findmnt` program.
    """
    return f"{{ {has_program(findmnt)} || {IS_MACOS}; }}"


def _perl(program: str, *arguments: str) -> str:
    """Render running a Perl program.

    The Perl settings of the user are left out, because they can load modules for another Perl.

    Args:
        program: The text of the program.
        arguments: The arguments, as shell text that is already quoted.

    Returns:
        The shell command.
    """
    unset = [word for name in _PERL_VARIABLES for word in ("-u", name)]
    return " ".join(
        ["/usr/bin/env", *unset, PERL, "-e", shlex.quote(program.strip()), "--", *arguments]
    )


def timeout_fallback(executable: str) -> str:
    """Render shell that defines `timeout` on a host without it, as macOS is.

    Put it before the first use in the same shell. As GNU `timeout` does, the function runs the
    command in a process group of its own and ends that group if the time runs out. It then exits
    with 124, and otherwise as the command. The signal is `TERM`, or the one of a first argument
    such as `-sKILL`. With `KILL`, it ends itself too, which a shell reports as 137.

    Args:
        executable: The configured program. A path of the user's own gets no replacement.

    Returns:
        The shell text, which ends with a separator, or an empty string.
    """
    if executable != "timeout":
        return ""
    settings = (f'${{{name}+"{name}=${name}"}}' for name in _PERL_VARIABLES)
    function = _perl(_TIMEOUT, *settings, '"$@"')
    return f"{has_program(executable)} || timeout() {{ {function}; }}; "


def proc_or(with_proc: str, without: str) -> str:
    """Render running one shell text on a host with `/proc`, and another one on a host without it.

    Args:
        with_proc: The shell text for a host with `/proc`, without a separator at its end.
        without: The shell text for another host, in the same form.
    """
    return f"if {HAS_PROC}; then {with_proc}; else {without}; fi"


def record_process_command(pid: str, *, with_proc: str) -> str:
    """Render printing a process and the boot of the host, in the format of Linux.

    The first line has the fields of `/proc/<pid>/stat` that `job_files` reads, with zeros for the
    others. The second line is the ID of the boot.

    Args:
        pid: The shell text for the process ID.
        with_proc: The shell text that does the same on a host with `/proc`.

    Returns:
        The shell command, which fails if the process can't be identified.
    """
    return proc_or(with_proc, _perl(_PROCESSES + _RECORD, pid))


def match_process_command(pid: str, boot: str, stat: str, *, with_proc: str) -> str:
    """Render setting variables to the boot of the host and to a process.

    The process has the format of `record_process_command`, and is empty if it has ended.

    Args:
        pid: The shell text for the process ID.
        boot: The name of the shell variable for the boot.
        stat: The name of the shell variable for the process.
        with_proc: The shell text that does the same on a host with `/proc`.

    Returns:
        The shell command, which exits the shell if a process that still runs can't be identified.
    """
    program = _perl(_PROCESSES + _MATCH, pid)
    return _proc_or_set(stat, program, with_proc, f"; {boot}=${{{stat}%% *}} {stat}=${{{stat}#* }}")


def catches_interrupt_command(pid: str, *, with_proc: str) -> str:
    """Render a shell test for a process that catches `SIGINT`.

    Args:
        pid: The shell text for the process ID.
        with_proc: The shell text that does the same on a host with `/proc`.

    Returns:
        The shell command, which also fails if the process can't be inspected.
    """
    return proc_or(with_proc, _perl(_PROCESSES + _CATCHES_INTERRUPT, pid))


def process_table_command(group: str, session: str, table: str, *, with_proc: str) -> str:
    """Render setting a variable to ` <process>:<parent>:<group>` for each process that runs.

    Args:
        group: The shell text for a process group. Its members in another session are left out.
        session: The shell text for the session of that group.
        table: The name of the shell variable.
        with_proc: The shell text that does the same on a host with `/proc`.

    Returns:
        The shell command, which exits the shell if the processes can't be listed.
    """
    return _proc_or_set(table, _perl(_PROCESSES + _TABLE, group, session), with_proc)


def proc_now_command(now: str) -> str:
    """Render `now_command` for shell text that runs only on a host with `/proc`.

    The time is the start of a program that starts now. `/proc/uptime` would tell it too, but
    Android doesn't let apps read that.

    Args:
        now: The name of the shell variable. The names that it starts are used too.

    Returns:
        The shell command, which exits the shell if the clock can't be read.
    """
    # The program is `cat`, whose name holds no space, so the start is the 22nd word. zsh splits
    # the output of a command, but not a variable. The subshell keeps the arguments of the caller.
    # A host that tells no start reports 0, and a wait by such a clock would never end.
    # The ticks are divided first, because some shells count in 32 bits.
    rate = f"{now}_rate"
    return (
        f'[ -n "${{{rate}-}}" ] || {{ {_tick_rate_command(rate)}; }}; '
        f'{now}=$(set -- $(\\cat /proc/self/stat); echo "${{22:-0}}"); '
        f'[ "${now}" -gt 0 ] || exit 1; '
        f"{now}=$(({now} / {rate} * 100 + {now} % {rate} * 100 / {rate}))"
    )


def _tick_rate_command(rate: str) -> str:
    """Render setting a variable to the clock ticks in a second, on a host with `/proc`.

    Args:
        rate: The name of the shell variable. It is 100, as on nearly every host, if the host can't
            tell: a small image can lack `getconf`.
    """
    return (
        f"{rate}=$(getconf CLK_TCK 2>/dev/null); case ${rate} in ''|0*|*[!0-9]*) {rate}=100 ;; esac"
    )


def now_command(now: str) -> str:
    """Render setting a variable to the time in hundredths of a second, by a clock never set.

    Args:
        now: The name of the shell variable.

    Returns:
        The shell command, which exits the shell if the clock can't be read.
    """
    return _proc_or_set(now, _perl(_NOW), proc_now_command(now))


def _proc_or_set(variable: str, program: str, with_proc: str, then: str = "") -> str:
    """Render `proc_or`, where a Perl program sets a variable or exits the shell."""
    return proc_or(with_proc, f"{variable}=$({program}) || exit 1{then}")


def seen_now_command(*, with_proc: str) -> str:
    """Render printing the boot of the host and the start of a process that starts now.

    Args:
        with_proc: The shell text that does the same on a host with `/proc`.
    """
    return proc_or(with_proc, _perl(_PROCESSES + _SEEN_NOW))


def still_running_command(
    boot_id: str, seen_at: int, session_ids: str, *, mark: str = "", with_proc: str
) -> str:
    """Render printing `same` or `other`, and the ID, for each session that has a process.

    Args:
        boot_id: The boot during which the sessions were seen.
        seen_at: The start from `seen_now_command` at which they were seen. A session is the same
            one if a process in it started no later.
        session_ids: The session IDs, separated by spaces.
        mark: An extended regular expression. A session is the same one, too, if it matches a
            variable in the environment of a process in it. Empty for none.
        with_proc: The shell text that does the same on a host with `/proc`.

    Returns:
        The shell command, which prints nothing after another boot. Without a mark, it fails if only
        processes of other users could tell whether a session is the same one.
    """
    seen = (shlex.quote(boot_id), str(seen_at), shlex.quote(mark))
    program = _perl(_PROCESSES + _STILL_RUNNING, *seen, session_ids)
    return proc_or(with_proc, program)


def kill_sessions_command(
    session_ids: str, stop_seconds: int, kill_seconds: int, *, with_proc: str
) -> str:
    """Render sending `SIGTERM`, then `SIGKILL`, to every process in some sessions.

    Args:
        session_ids: The session IDs, separated by spaces.
        stop_seconds: The number of seconds the processes have to exit on `SIGTERM`.
        kill_seconds: The number of seconds they have to exit on `SIGKILL`.
        with_proc: The shell text that does the same on a host with `/proc`.

    Returns:
        The shell command, which fails if a process survives.
    """
    program = _perl(_PROCESSES + _KILL_SESSIONS, str(stop_seconds), str(kill_seconds), session_ids)
    return proc_or(with_proc, program)


def mount_sources_command(path: str, *, findmnt: str) -> str:
    """Render printing the source name of each mount at a path, without a FUSE-T prefix.

    Args:
        path: The path.
        findmnt: The configured `findmnt` program. Without it, the kernel of macOS is asked.

    Returns:
        The shell command, which exits with 1 if nothing is mounted at the path, and with a higher
        status if that can't be told, or not within 10 seconds on macOS.
    """
    query = shlex.join([findmnt, "-rn", "-o", "SOURCE", "--mountpoint", path])
    program = _perl(_MOUNT_SOURCES, shlex.quote(path))
    return f"if {has_program(findmnt)}; then {query}; else {program}; fi"
