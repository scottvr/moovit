# Running compute on Google Colab from a Claude Code session

A quickstart for driving Google Colab from the terminal with Google's Colab CLI, written for a
Claude Code instance (or a person) that needs a GPU or a big CPU for a job and has none locally.
It is self-contained: copy this file and `colab/remote/cssh.sh` into another repository and
everything else is written fresh for that job. moovit uses Colab only for model training (ROADMAP
M5); its own end-to-end driver will live in `colab/remote/` when that work starts.

Prices observed, in Colab compute units per hour: CPU 0.08, T4 1.07, G4 about 8.9 (L4, A100 and
H100 are also offered; prices not measured). The two
expensive mistakes made here were both idle time: a session left running, and a driver that waited
for a log line that never came. Everything below is arranged so a session cannot outlive its job.

## 0. Preconditions on this machine

- The CLI is `~/.venv/bin/colab` (PyPI package `google-colab-cli`; 0.7.5 installed, 0.8.0
  available; `colab update --install` upgrades in place). Elsewhere: `pip install
  google-colab-cli`. **Never install the PyPI package `colab-cli`**: an unrelated 2020 project
  that cannot run code remotely and downgrades `click`.
- Login is a one-time browser flow only the account owner can do: `~/.venv/bin/colab sessions` in
  a real terminal. The token is cached in `~/.config/colab-cli/token.json`; while that file is
  missing every command fails. A Claude Code session cannot do the login; ask.
- The ssh key `~/.ssh/colab_ed25519` exists, has no passphrase, and is used only for Colab. The
  CLI sends its public half to the runtime when it creates the bridge. (The CLI looks only for
  `~/.ssh/id_ed25519` and `id_ecdsa` by default, so the key is always passed explicitly.)
- The account allows **two concurrent sessions**. Run `colab sessions` before `colab new`.
- `colab skill` prints Google's own usage guide for agents; `colab readme` the package README.

## 1. The ssh bridge is the way in

`colab ssh --proxy-mode -s NAME` is an OpenSSH ProxyCommand. Wrapped in `cssh.sh` it gives a
2.6 s round trip from this laptop, and `scp` and `rsync` work with the same options, with no file
size cap (the CLI's own `colab upload` goes through the Jupyter contents API and fails with a bare
`400 Bad Request` above about 100 MB). Remote user is `root`; the shell starts in `/root`;
uploads belong in `/content`.

```sh
#!/bin/sh
# cssh.sh SESSION [COMMAND...]: a command on a Colab session over ssh, or a shell.
S=$1; shift
K=${COLAB_SSH_KEY:-$HOME/.ssh/colab_ed25519}
exec ssh -i "$K" -o "ProxyCommand=$HOME/.venv/bin/colab ssh --proxy-mode -s $S -i $K" \
  -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR root@colab "$@"
```

```sh
C=~/.venv/bin/colab
$C sessions                                 # none running? (two allowed)
$C usage | grep balance                     # write this number down
$C new -s job1 --gpu T4                     # or no --gpu for a CPU runtime; L4 G4 A100 H100
sh cssh.sh job1 'nvidia-smi -L; python -V; nproc; free -g | head -2; df -h /content | tail -1'
scp -i ~/.ssh/colab_ed25519 -o "ProxyCommand=$C ssh --proxy-mode -s job1 -i ~/.ssh/colab_ed25519" \
    -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR \
    code.zip data.zip root@colab:/content/
sh cssh.sh job1 'cd /content && unzip -qo code.zip -d work && cd work && pip install -q -r requirements.txt'
```

Repeating the scp options is tedious; put them in a shell function once.

## 2. Run the job detached, log to a file, poll the file

Never run the long thing in the foreground of an ssh or `colab exec` call. Connections drop, and a
dropped `colab exec` neither runs nor cancels anything remotely. Start the job with `nohup` or
`setsid` so it survives, log to a file, make it print a marker when it is done, and read the file
with short calls.

```sh
sh cssh.sh job1 'cd /content/work && : > run.log && nohup sh -c "
  python train.py --out results 2>&1; echo EXIT=\$?
" >> run.log 2>&1 &'
```

Details that each cost a session's worth of idle time when they were missing:

- **Start a fresh log on every launch** (`: > run.log`). A stale `EXIT=0` from an earlier attempt
  makes a poller stop the session mid-run.
- **Poll the file the job actually writes.** A driver here once polled `run_fp.log` while the job
  wrote `run_t4.log`, printed nothing for 90 minutes, and billed the whole wait. Tail the newest
  log by glob (`ls -t run_*.log | head -1`) rather than a guessed name.
- **Print progress.** A job that is silent until it finishes is indistinguishable from a hung one.
  One line per item or epoch.
- **Give each step a cap and a stall timer** on the VM side, so a hang costs minutes: a wrapper
  that kills a step whose log has not grown for 900 s or that passes its cap, then records the
  exit code and duration.
- **Make the launch idempotent** (`--resume` flags, a `/content/job.started` marker) so a
  relaunch after a dropped connection continues instead of restarting.
- Keep model and pip caches on the VM (`/root/.cache`); they vanish with the session, so pin
  package versions and record `pip freeze` into the results for reproducibility.

Polling from here, every two minutes, with a hard cap:

```sh
t0=$(date +%s)
while :; do
  sleep 120
  tail=$(sh cssh.sh job1 'tail -4 /content/work/run.log' 2>&1); echo "$tail"
  echo "$tail" | grep -q 'EXIT=' && break
  [ $(( $(date +%s) - t0 )) -gt 7200 ] && { echo "cap reached"; break; }
done
```

## 3. Collect, then stop. Stop on every exit path.

```sh
scp -r <same options> root@colab:/content/work/results/. ./results/colab-job1/
$C stop -s job1
$C sessions           # must show none, or only the other job
$C usage | grep balance
```

In a driver script, put the stop in a `trap finish EXIT` so a failed copy, a Ctrl-C or a bug still
stops the session. Colab prunes idle sessions eventually; do not rely on it. Write the units spent
(balance before minus after) into the result set's notes.

A driver that does sections 1 to 3 (create, scp, launch, poll, copy back with paths kept, stop in
a trap) follows this shape; its launchers are Python files that `subprocess.Popen` a bash script with
`start_new_session=True`, which is the detached start in Python form.

## 4. `colab run` for one-shot scripts

`colab run [--gpu T4] script.py args...` rents a fresh VM, runs the script in its kernel with the
arguments forwarded as `sys.argv[1:]`, streams the output, and tears the VM down by itself.
Measured 2026-11-04 on a CPU runtime: 6 s end to end. It has no file transfer of its own and its
`--timeout` defaults to 30 s, so it suits a self-contained script that fetches what it needs (pip,
`gdown`, a public URL) and prints its result. It can also be a shebang:
`#!/usr/bin/env -S colab run --gpu T4`. For anything with inputs or outputs on this machine, use
the ssh route.

## 5. Things that hang, fail or surprise

- `colab repl`, `console`, `auth` and `drivemount` wait for a TTY. Never run them from a Claude
  Code session without piped stdin.
- `colab exec -s NAME -f script.py --timeout N` works but about one call in three from this laptop
  hung or lost its connection, and `--timeout` did not end it. If you must use it, keep each call
  short and wrap it in a local watchdog (`timeout` or a background kill). The ssh route did not
  show this.
- `colab upload` caps near 100 MB (see above); prefer scp. For
  files in the gigabytes, Google Drive: the owner mounts Drive from the session's web UI
  (`colab url -s NAME` prints the link), or shares files by link and the job fetches them with
  `gdown`. Link sharing is outward-facing; the owner decides.
- `colab ssh -s NAME` **creates the session if it does not exist** (CPU unless `--gpu`), so a typo
  in a session name is a new billable VM. `colab sessions` after any surprise.
- `colab ssh --rm` stops the session when the ssh connection closes. Handy for an interactive
  look, wrong for a detached job.
- GPU choice: a T4 is fine for inference-sized models; one decoder here took 16 s per call on a T4
  and 0.9 s on a G4, which looked like a hang in a job that printed nothing. Measure one item
  before committing to a long run.
- The VM's Python and CUDA versions change without notice (Python 3.13 and torch 2.11 in October
  2026). Record `python -V`, `pip freeze` and `nvidia-smi` into the results of every run.
- `colab url -s NAME` opens the web UI on the same session, where the owner can watch or stop it.

## 6. Checklist for a Claude Code session

1. `colab sessions`; `colab usage`. Note the balance.
2. `colab new -s NAME --gpu X`. Smoke test with `cssh.sh NAME 'nvidia-smi -L; python -V'`.
3. scp the code bundle and data. Install pinned requirements. Run the smallest possible test.
4. Launch detached with a fresh log and an `EXIT=` marker. Poll the newest log, with a cap.
5. scp results back. `colab stop -s NAME`. `colab sessions` shows it gone. `colab usage` again.
6. Write the environment record, the units spent and the incidents into the result set's notes.
