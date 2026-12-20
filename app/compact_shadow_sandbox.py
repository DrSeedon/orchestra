"""Private subprocess entry point for the compact shadow's Linux sandbox."""
from __future__ import annotations

import array
import ctypes as C
import errno
import os
from pathlib import Path
import platform
import resource
import signal
import socket
import stat
import struct
import sys

_HOST = "127.0.0.1"
_PORT = 18180
_LIBC = C.CDLL(None, use_errno=True)
_READ = 1 << 2
_READ_TREE = _READ | (1 << 3)
_EXECUTE = _READ | 1
_FS_RIGHTS = (1 << 15) - 1  # Landlock ABI 4, including REFER and TRUNCATE.


def _checked(result):
    if result < 0:
        raise OSError(C.get_errno(), "sandbox syscall failed")
    return result


def _landlock(home, work, binaries):
    if _LIBC.syscall(444, 0, 0, 1) < 4:
        raise RuntimeError("Landlock ABI 4 required")
    # Deny TCP bind, and independently constrain connect to the relay port.
    rules = _checked(_LIBC.syscall(444, struct.pack("=QQ", _FS_RIGHTS, 3), 16, 0))
    try:
        paths = {
            home: _FS_RIGHTS & ~1,
            work: _READ_TREE,
            Path("/dev/null"): _READ | (1 << 1),
            Path("/dev/urandom"): _READ,
            Path("/etc/hosts"): _READ,
            Path("/etc/ld.so.cache"): _READ,
            Path("/sys/devices/system/cpu"): _READ_TREE,
            Path("/usr/lib"): _READ_TREE | 1,
            Path("/usr/lib64"): _READ_TREE | 1,
            Path("/usr/bin/bash"): _EXECUTE,
            Path("/usr/bin/env"): _EXECUTE,
            **{binary: _EXECUTE for binary in binaries},
        }
        for path, rights in paths.items():
            if path.exists():
                fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
                try:
                    _checked(_LIBC.syscall(445, rules, 1, struct.pack("=Qi", rights, fd), 0))
                finally:
                    os.close(fd)
        _checked(_LIBC.syscall(445, rules, 2, struct.pack("=QQ", 2, _PORT), 0))
        _checked(_LIBC.prctl(38, 1, 0, 0, 0))  # PR_SET_NO_NEW_PRIVS
        _checked(_LIBC.syscall(446, rules, 0))
    finally:
        os.close(rules)


class _Arg(C.Structure):
    _fields_ = [("index", C.c_uint), ("op", C.c_int), ("value", C.c_uint64), ("mask_value", C.c_uint64)]


class _Data(C.Structure):
    _fields_ = [("nr", C.c_int), ("arch", C.c_uint32), ("ip", C.c_uint64), ("args", C.c_uint64 * 6)]


class _Request(C.Structure):
    _fields_ = [("id", C.c_uint64), ("tid", C.c_uint32), ("flags", C.c_uint32), ("data", _Data)]


class _Response(C.Structure):
    _fields_ = [("id", C.c_uint64), ("value", C.c_int64), ("error", C.c_int32), ("flags", C.c_uint32)]


class _IOVec(C.Structure):
    _fields_ = [("base", C.c_void_p), ("size", C.c_size_t)]


def _seccomp():
    lib = C.CDLL("libseccomp.so.2")
    if lib.seccomp_api_get() < 5:
        raise RuntimeError("seccomp notification unavailable")
    signatures = {
        "init": ([C.c_uint32], C.c_void_p),
        "release": ([C.c_void_p], None),
        "syscall_resolve_name": ([C.c_char_p], C.c_int),
        "rule_add_array": ([C.c_void_p, C.c_uint32, C.c_int, C.c_uint, C.POINTER(_Arg)], C.c_int),
        "load": ([C.c_void_p], C.c_int),
        "notify_fd": ([C.c_void_p], C.c_int),
        "notify_receive": ([C.c_int, C.POINTER(_Request)], C.c_int),
        "notify_id_valid": ([C.c_int, C.c_uint64], C.c_int),
        "notify_respond": ([C.c_int, C.POINTER(_Response)], C.c_int),
    }
    for name, (args, result) in signatures.items():
        function = getattr(lib, "seccomp_" + name)
        function.argtypes, function.restype = args, result
    return lib


_NETWORK_CALLS = ("bind", "connect", "listen")


def _filter(lib):
    deny = 0x50000 | errno.EPERM
    ctx = lib.seccomp_init(0x7FFF0000)  # Allow by default, with Landlock already in force.
    if not ctx:
        raise RuntimeError("seccomp initialization failed")

    def rule(name, action=deny, arg=None):
        nr = lib.seccomp_syscall_resolve_name(name.encode())
        if nr < 0 or lib.seccomp_rule_add_array(ctx, action, nr, int(arg is not None), arg):
            raise RuntimeError("seccomp rule failed")

    try:
        for name in _NETWORK_CALLS:
            rule(name, 0x7FC00000)  # User notification. The original syscall never executes.
        # IPv6 can serve private runtime loopback; the relay itself is IPv4.
        for family in range(socket.AF_INET6):
            if family != socket.AF_INET:
                rule("socket", arg=_Arg(0, 4, family, 0))
        rule("socket", arg=_Arg(0, 6, socket.AF_INET6, 0))  # SCMP_CMP_GT
        rule("socketpair", arg=_Arg(0, 1, socket.AF_UNIX, 0))
        for kind in range(16):
            if kind != socket.SOCK_STREAM:
                rule("socket", arg=_Arg(1, 7, 0xF, kind))  # SCMP_CMP_MASKED_EQ
                rule("socketpair", arg=_Arg(1, 7, 0xF, kind))
        for protocol in range(1, socket.IPPROTO_TCP):
            rule("socket", arg=_Arg(2, 4, protocol, 0))
        rule("socket", arg=_Arg(2, 6, socket.IPPROTO_TCP, 0))  # SCMP_CMP_GT
        for name in (
            "io_uring_setup", "setsid", "setpgid",
            "ptrace", "process_vm_readv", "process_vm_writev", "pidfd_getfd", "pidfd_send_signal",
            "kill", "tkill", "rt_sigqueueinfo", "unshare", "setns", "open_by_handle_at",
            "shmget", "shmat", "msgget", "msgrcv", "msgsnd", "semget",
            "keyctl", "request_key", "add_key", "bpf", "perf_event_open",
        ):
            rule(name)
        rule("tgkill", arg=_Arg(0, 1, os.getpid(), 0))
        rule("rt_tgsigqueueinfo", arg=_Arg(0, 1, os.getpid(), 0))
        rule("clone3", 0x50000 | errno.ENOSYS)  # Allow libc to use filtered clone instead.
        for flag in (0x80, 0x20000, 0x02000000, 0x04000000, 0x08000000,
                     0x10000000, 0x20000000, 0x40000000):
            rule("clone", arg=_Arg(0, 7, flag, flag))  # Disallow CLONE_NEW*.
        if lib.seccomp_load(ctx):
            raise RuntimeError("seccomp installation failed")
        listener = _checked(lib.seccomp_notify_fd(ctx))
        os.set_inheritable(listener, False)
        return os.dup(listener)
    finally:
        lib.seccomp_release(ctx)


def _address(pid, pointer, size):
    if size not in (16, 28):
        return None
    buf = C.create_string_buffer(size)
    local = _IOVec(C.cast(buf, C.c_void_p), len(buf))
    remote = _IOVec(pointer, len(buf))
    count = _LIBC.process_vm_readv(pid, C.byref(local), 1, C.byref(remote), 1, 0)
    if count != len(buf):
        return None
    family, = struct.unpack_from("=H", buf)
    port, = struct.unpack_from("!H", buf, 2)
    if size == 16 and family == socket.AF_INET and buf.raw[4:8] == socket.inet_aton(_HOST):
        return (_HOST, port)
    if (size == 28 and family == socket.AF_INET6
            and buf.raw[4:] == b"\0" * 19 + b"\1" + b"\0" * 4):
        return ("::1", port, 0, 0)
    return None


def _peer_pid(tid):
    # Only identities supplied by this sandbox's inherited seccomp filter can
    # arrive here, including its language server. Read only their thread group.
    with open(f"/proc/{tid}/status", encoding="ascii") as stream:
        for line in stream:
            if line.startswith("Tgid:"):
                return int(line.split()[1])
    raise OSError(errno.ESRCH, "sandbox peer exited")


def _network_call(lib, listener, request, method, reserved):
    remote_fd, pointer, size = request.data.args[:3]
    if remote_fd > 2**31 - 1 or lib.seccomp_notify_id_valid(listener, request.id):
        return errno.EPERM
    pid = _peer_pid(request.tid)
    pidfd = os.pidfd_open(pid)
    try:
        address = None if method == "listen" else _address(pid, pointer, size)
        if method != "listen" and address is None:
            return errno.EPERM
        fd = _checked(_LIBC.syscall(438, pidfd, C.c_int(remote_fd), 0))
    finally:
        os.close(pidfd)
    if not stat.S_ISSOCK(os.fstat(fd).st_mode):
        os.close(fd)
        return errno.ENOTSOCK
    with socket.socket(fileno=fd) as peer:
        # Never continue the original syscall. The peer cannot change the
        # audited address or target fd after notification to escape the gate.
        if (lib.seccomp_notify_id_valid(listener, request.id) or peer.type != socket.SOCK_STREAM
                or peer.family not in (socket.AF_INET, socket.AF_INET6)):
            return errno.EPERM
        if address is not None and peer.family != (socket.AF_INET if len(address) == 2 else socket.AF_INET6):
            return errno.EPERM
        if method == "bind":
            if address[1] or len(reserved) >= 8:
                return errno.EPERM
            peer.bind(address)
            # Hold the bound socket so another service cannot reuse its port.
            reserved[peer.getsockname()] = peer.dup()
        elif method == "listen":
            held = reserved.get(peer.getsockname())
            if held is None or os.fstat(held.fileno()).st_ino != os.fstat(fd).st_ino:
                return errno.EPERM
            peer.listen(min(pointer, 128))
        else:
            if address != (_HOST, _PORT) and address not in reserved:
                return errno.EPERM
            os.set_blocking(fd, False)
            return peer.connect_ex(address)
    return 0


def _broker(lib, channel, child):
    with channel:
        data, control, flags, _ = channel.recvmsg(1, socket.CMSG_SPACE(array.array("i").itemsize))
    if data != b"S" or flags & socket.MSG_CTRUNC or len(control) != 1:
        raise RuntimeError("sandbox initialization failed")
    level, kind, value = control[0]
    if (level, kind) != (socket.SOL_SOCKET, socket.SCM_RIGHTS):
        raise RuntimeError("sandbox listener missing")
    listener = array.array("i", value)[0]
    pidfd = os.pidfd_open(child)
    try:
        # Probe the exact kernel permission using the child's stdin, offline.
        os.close(_checked(_LIBC.syscall(438, pidfd, 0, 0)))
    finally:
        os.close(pidfd)
    reserved = {}
    calls = {lib.seccomp_syscall_resolve_name(name.encode()): name for name in _NETWORK_CALLS}
    try:
        while True:
            request = _Request()
            status = lib.seccomp_notify_receive(listener, C.byref(request))
            if status in (-errno.EINTR, -errno.ENOENT):
                continue
            if status:
                raise OSError(-status, "sandbox listener failed")
            try:
                error = _network_call(lib, listener, request, calls[request.data.nr], reserved)
            except OSError as exc:
                error = exc.errno or errno.EPERM
            reply = _Response(request.id, 0, -error, 0)
            if lib.seccomp_notify_respond(listener, C.byref(reply)) not in (0, -errno.ENOENT):
                raise RuntimeError("sandbox response failed")
    finally:
        for peer in reserved.values():
            peer.close()
        os.close(listener)


def _parent_death(parent):
    _checked(_LIBC.prctl(1, signal.SIGKILL, 0, 0, 0))  # PR_SET_PDEATHSIG
    if os.getppid() != parent:
        os._exit(1)


def _main(home, work, harness, target, *args):
    if sys.platform != "linux" or platform.machine() not in ("x86_64", "aarch64"):
        raise RuntimeError("unsupported sandbox platform")
    os.umask(0o077)
    os.nice(10)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    _parent_death(int(os.environ.pop("ORCHESTRA_SHADOW_PARENT")))
    home, work, harness, target = map(Path, (home, work, harness, target))
    lib = _seccomp()
    local, remote = socket.socketpair()
    supervisor = os.getpid()
    child = os.fork()
    if child == 0:
        local.close()
        _parent_death(supervisor)
        os.chdir(work)
        _landlock(home, work, (target, harness))
        with remote:
            fd = _filter(lib)
            try:
                remote.sendmsg([b"S"], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [fd]))])
            finally:
                os.close(fd)
        os.execv(target, [str(target), *args])
    remote.close()
    # Only the sandboxed peer may hold the stdio pipes.
    os.close(0)
    os.close(1)

    def child_exit(*_):
        pid, status = os.waitpid(child, os.WNOHANG)
        if pid:
            os._exit(max(1, os.waitstatus_to_exitcode(status)) if status else 0)

    signal.signal(signal.SIGCHLD, child_exit)
    child_exit()
    _broker(lib, local, child)


if __name__ == "__main__":
    try:
        _main(*sys.argv[1:])
    except Exception:
        os._exit(1)
