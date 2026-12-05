#!/bin/sh
# cssh.sh SESSION [COMMAND...]: run a command on a Colab session over ssh, or open a shell, through
# the Colab CLI's ProxyCommand bridge (`colab ssh --proxy-mode`, CLI 0.7.4+). The session must
# exist (`colab new -s SESSION --gpu T4`). Uses the dedicated key ~/.ssh/colab_ed25519 (made
# 2026-11-04 with no passphrase; the CLI sends its public half to the runtime) unless
# COLAB_SSH_KEY says otherwise. The remote user is root and the shell starts in /root; the
# uploads land in /content. scp and rsync work the same way with -e/-o. Written 2026-11-04.
S=$1; shift
K=${COLAB_SSH_KEY:-$HOME/.ssh/colab_ed25519}
exec ssh -i "$K" -o "ProxyCommand=$HOME/.venv/bin/colab ssh --proxy-mode -s $S -i $K" \
  -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR root@colab "$@"
