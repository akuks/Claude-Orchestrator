# Spec: close cheap bypasses in co-guard secret-read and send-data (+ four old gaps)

Engine: `backend/app/guard/rules.py` (Bash parsed by `guard/shell.py`; Ruling R1: stdlib + siblings only).
All new hits are confirmable (ask a person), never hard deny. Builds on `spec-secret-read-and-send-data.md`.

## 1. secret-read, glob-aware
A non-dynamic word with glob characters (`* ? [`) is a hit when it could match a secret name:
- Expand it against the real directory (relative to the command's cwd, else the project) with `glob`.
  A secret match (`is_secret_name`, `.pub` excluded) is a hit. Matches that are all templates
  (`.env.example`) do not count and also end the check (no hit).
- If the expansion found nothing at all (no such file, unreadable folder), fnmatch the last component against
  representative names: `.env .env.local id_rsa id_ed25519 x.pem x.key` always; `credentials.json secrets.yml`
  only when the pattern itself holds a literal `cred` or `secret`, so `cat *.json` stays allowed. A pattern needs
  at least two literal characters (so `*` and `*e*` never match).

## 2. secret-read, inverted reader list
Any command whose argument (a positional, or the value of `key=value` / `--opt=value` / `-o value`) names a secret
file is a hit, except commands that do not read content: `ls stat test [ [[ echo printf touch rm rmdir chmod chown
chgrp mkdir cd pushd popd dirname basename realpath readlink which type pwd du df export unset declare local
readonly alias read set unlink shred tee ssh sftp ssh-add ssh-keygen ssh-keyscan`; `git add|rm|status|check-ignore`
(git other subcommands count only when they show content: show diff log blame cat-file grep archive annotate
format-patch apply hash-object). Output options (`-o -out -keyout --output --out of=`) and filter options
(`--exclude* --include* --ignore* -g --glob`) are not reads. Words containing white space (messages) are not file
names. Writes are still `secret-files`.
- `find`: a `-name/-iname/-path/-ipath` pattern (or root) that matches a secret AND a consumer (`-exec`, `-execdir`,
  `-ok`, `-okdir` running a command that is not on the list above, or an `xargs` stage later in the pipeline) is a hit.
- `xargs -a FILE` / `--arg-file FILE` naming a secret is a hit.

## 3. rename-then-read
`ln`, `ln -s`, `mv`, `cp`, `install` with a secret as SOURCE (not the destination) is secret-read.

## 4. Grep tool
`Grep` with `glob` matching a secret name (same glob rules as 1, no directory expansion) or `type` that is a secret
extension (`pem`, `key`, `env`, `dotenv`) is secret-read. `Glob` listing names stays allowed.

## 5. send-data, more channels (host not in `allowed_hosts`, same logic as curl)
- `git push <url>` / `git push --repo=<url>` where the remote operand is a URL or `[user@]host.tld:path`
  (not a remote name); `git remote add|set-url NAME <url>`.
- `scp`, `rsync`, `sftp` with a `host:path` / `user@host:` / `rsync://host` operand (`sftp host`).
- `gh gist create`, `gh release upload` (host github.com); `aws s3 cp|sync|mv` to `s3://BUCKET` (host = bucket);
  `gsutil cp|rsync|mv` to `gs://BUCKET`; `npm|yarn|pnpm publish` (registry.npmjs.org, or `--registry URL`),
  `twine upload` (upload.pypi.org), `cargo publish` (crates.io), `docker push IMAGE` (registry of the image,
  docker.io when it names none), `gem push` (rubygems.org). `--dry-run` is not a send.
- `dig`, `nslookup`, `host` with `$(` or a backtick in an operand (DNS tunnel).

## 6. data in headers and URLs
`curl -H/--header` whose value holds `$(`, a backtick or `$VAR`, and any curl URL with `$(`/backtick after the host
(a GET with a command substitution in the query), is send-data when a URL's host is not allowed. Literal headers and
URLs stay allowed. Substitution in the host part counts as an unknown host (as before).

## 7. new rules (RULES, DISABLEABLE, frontend `RULE_NAMES`)
- `privileged`: `sudo doas su pkexec` (also as a wrapper); the inner command is still evaluated.
- `disk-write`: `dd of=/dev/X` (X not null, stdout, stderr, tty, zero, full, shm, fd), `mkfs*`,
  `diskutil erase*|partitionDisk|zeroDisk`, `fdisk`, `wipefs`, and `>`/`>>` to `/dev/disk* /dev/rdisk* /dev/sd*
  /dev/nvme* /dev/hd* /dev/vd* /dev/xvd* /dev/mmcblk*`.
- `mass-kill`: `kill` with pid `-1` or `0`; `killall` with no name (`-u USER` only) or a wildcard name (`killall -m .`);
  `pkill -u/-U` with no pattern; `pkill .` / `pkill -f .` (pattern of only `. * + ? ^ $`).
- `shell-startup`: a write (redirect, `>>`, tee, `sed -i`, cp/mv destination, curl -o, Edit/Write tools) to
  `~/.bashrc .bash_profile .bash_login .profile .zshrc .zprofile .zshenv .zlogin .config/fish/config.fish`
  in the policy's home folder. `touch`/`chmod` do not count.

## Not caught (documented limits)
`env`/`printenv`/`echo $VAR`, `/proc/self/environ`, interpreter code (`python -c`), URL query data built from
literals. README: the agent's own Claude and GitHub tokens are in its environment; only network isolation stops them
leaving.

## Known false-positive risks
Auth headers with `$TOKEN` to a host that is not allowed; `cat *.pem`/`*.key` in a folder of certs; `kubectl
--kubeconfig ~/.kube/config`, `docker run --env-file .env`, `dotenv -f .env cmd`, `terraform -var-file=secrets.tfvars`
(they do read the file); `git push git@host:org/r` to an unlisted host; every `sudo`; `npm publish` to the public registry.
