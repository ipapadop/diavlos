# SPDX-License-Identifier: Apache-2.0
# An SSH host that shares no files, processes, or network addresses with the machine that runs the
# tests. It serves the key in /keys/authorized_keys. See docs/integration-testing.md.
FROM alpine:3.20
RUN apk add --no-cache bash coreutils dtach openssh-server openssh-sftp-server procps python3 tmux \
    && ssh-keygen -A
EXPOSE 22
CMD ["sh", "-c", "install -D -m 600 /keys/authorized_keys /root/.ssh/authorized_keys && exec /usr/sbin/sshd -D -e -o AllowTcpForwarding=yes"]
