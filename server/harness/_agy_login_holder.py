"""Run-scoped holder for the sealed login descriptor in the ACP PID namespace."""

import fcntl
import os
import socket
import struct
import subprocess
import sys
from contextlib import closing

LOGIN_FD = 100
LOGIN_SEALS = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL


def connect(address: str) -> socket.socket:
    channel = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    try:
        channel.connect("\0" + address)
        return channel
    except BaseException:
        channel.close()
        raise


def hold(address: str, command: list[str]) -> int:
    if os.getpid() != 1:
        return 1
    with closing(connect(address)) as channel:
        message, data, flags, _ = channel.recvmsg(1, socket.CMSG_SPACE(struct.calcsize("i")), socket.MSG_CMSG_CLOEXEC)
    fds = [fd for level, kind, payload in data if (level, kind) == (socket.SOL_SOCKET, socket.SCM_RIGHTS)
           for (fd,) in struct.iter_unpack("i", payload)]
    try:
        if message != b"L" or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC) or len(fds) != 1:
            return 1
        if fcntl.fcntl(fds[0], fcntl.F_GET_SEALS) & LOGIN_SEALS != LOGIN_SEALS:
            return 1
        os.dup2(fds[0], LOGIN_FD, inheritable=False)
        with subprocess.Popen([sys.executable, "-I", __file__, "exec", address, *command]) as child:
            return child.wait()
    finally:
        for fd in set(fds + [LOGIN_FD]):
            try:
                os.close(fd)
            except OSError:
                pass


def main() -> int:
    mode, address, *command = sys.argv[1:]
    if mode == "hold":
        return hold(address, command)
    if mode != "exec":
        return 1
    with closing(connect(address)):
        # Keep the socket open until exec. Its peer credentials identify the
        # actual ACP process, and EOF means the host can verify its executable.
        os.execv(command[0], command)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError):
        raise SystemExit(1) from None
