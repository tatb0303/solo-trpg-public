# Ubuntu/Debian VPS deployment

This directory contains production templates. Replace every
`YOUR_SUBDOMAIN.duckdns.org` before enabling either service.

## 1. DNS and release transfer

1. Create a DuckDNS name and point it at the VPS public IPv4.
2. On Windows, stop Solo TRPG normally and create plus verify a final backup.
3. Archive the tested Git revision and copy both the source archive and the
   verified backup directory over SSH. Do not publish the repository or data.

Example local commands after the deployment revision is committed:

```powershell
git archive --format=tar.gz -o solo-trpg-linux.tar.gz HEAD
scp .\solo-trpg-linux.tar.gz user@VPS_IP:/tmp/
scp -r .\TRPG_System\backups\manual-YYYY-MM-DD-HHMMSS-NNNNNN user@VPS_IP:/tmp/solo-trpg-backup
```

## 2. Base operating system

Run on the VPS with a sudo-capable account:

```sh
sudo apt update
sudo apt install -y python3 python3-venv python3-pip curl gnupg debian-keyring debian-archive-keyring apt-transport-https ufw
sudo adduser --system --group --home /srv/solo-trpg solo-trpg
sudo install -d -m 0750 -o solo-trpg -g solo-trpg /srv/solo-trpg
sudo tar -xzf /tmp/solo-trpg-linux.tar.gz -C /srv/solo-trpg
sudo chown -R solo-trpg:solo-trpg /srv/solo-trpg
sudo -u solo-trpg python3 -m venv /srv/solo-trpg/.venv
sudo -u solo-trpg /srv/solo-trpg/.venv/bin/pip install -r /srv/solo-trpg/requirements-linux.txt
```

If no swap is configured, create a 1 GiB swap file:

```sh
swapon --show
sudo fallocate -l 1G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
```

Do not run the creation commands again when `/swapfile` already exists.

## 3. Linux credential vault

Create the service directories and a new 256-bit master key. The key must not
be copied into the project, Git, normal backups, or support messages.

```sh
sudo install -d -m 0750 -o root -g solo-trpg /etc/solo-trpg
sudo install -d -m 0700 -o solo-trpg -g solo-trpg /var/lib/solo-trpg-secrets
set -e
sudo test ! -e /etc/solo-trpg/credential-master.key
sudo install -m 0640 -o root -g solo-trpg /dev/null /etc/solo-trpg/credential-master.key
sudo python3 -c "import base64,os,pathlib; p=pathlib.Path('/etc/solo-trpg/credential-master.key'); p.write_bytes(base64.urlsafe_b64encode(os.urandom(32))+b'\\n')"
sudo install -m 0640 -o root -g solo-trpg /srv/solo-trpg/deploy/solo-trpg.env.example /etc/solo-trpg/solo-trpg.env
sudo -u solo-trpg /srv/solo-trpg/.venv/bin/python -B /srv/solo-trpg/launcher.py credential-vault-check
```

The check prints only the backend, schema, existence flag, and entry count.
Existing Windows Credential Manager secrets are intentionally not migrated;
users re-enter their own keys after HTTPS is live.

## 4. Restore business data

Keep the imported backup outside `TRPG_System`, verify it again on Linux, then
restore while the service is stopped:

```sh
sudo mv /tmp/solo-trpg-backup /srv/solo-trpg/import-backup
sudo chown -R solo-trpg:solo-trpg /srv/solo-trpg/import-backup
sudo -u solo-trpg /srv/solo-trpg/.venv/bin/python -B /srv/solo-trpg/launcher.py backup-verify /srv/solo-trpg/import-backup
sudo -u solo-trpg /srv/solo-trpg/.venv/bin/python -B /srv/solo-trpg/launcher.py backup-restore /srv/solo-trpg/import-backup /srv/solo-trpg/TRPG_System --in-place
```

Copy `deploy/auth_config.production.example.json` over
`TRPG_System/users/auth_config.json` only after replacing the DuckDNS name.
This intentionally revokes browser continuity; users log in again on the new
origin while accounts and business records remain intact.

## 5. Application service and Caddy

Install Caddy from its official Debian/Ubuntu repository, then install the
templates:

```sh
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | sudo tee /etc/apt/sources.list.d/caddy-stable.list
sudo chmod o+r /usr/share/keyrings/caddy-stable-archive-keyring.gpg
sudo chmod o+r /etc/apt/sources.list.d/caddy-stable.list
sudo apt update
sudo apt install -y caddy
sudo install -m 0644 /srv/solo-trpg/deploy/solo-trpg.service /etc/systemd/system/solo-trpg.service
sudo install -d -m 0755 /usr/local/lib/solo-trpg
sudo install -m 0755 /srv/solo-trpg/deploy/check-disk.sh /usr/local/lib/solo-trpg/check-disk.sh
sudo install -m 0644 /srv/solo-trpg/deploy/solo-trpg-disk-check.service /etc/systemd/system/solo-trpg-disk-check.service
sudo install -m 0644 /srv/solo-trpg/deploy/solo-trpg-disk-check.timer /etc/systemd/system/solo-trpg-disk-check.timer
sudo install -m 0644 /srv/solo-trpg/deploy/Caddyfile.example /etc/caddy/Caddyfile
sudoedit /etc/caddy/Caddyfile
sudoedit /srv/solo-trpg/TRPG_System/users/auth_config.json
sudo caddy validate --config /etc/caddy/Caddyfile
sudo systemctl daemon-reload
sudo systemctl enable --now solo-trpg.service
curl --fail http://127.0.0.1:8765/api/server/status
sudo systemctl enable --now caddy.service solo-trpg-disk-check.timer
```

The application service deliberately does not start port 8766. Operational
commands are run over SSH.

## 6. Firewall and acceptance checks

Keep the current SSH session open while testing a second SSH login:

```sh
sudo ufw allow OpenSSH
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw deny 8765/tcp
sudo ufw deny 8766/tcp
sudo ufw enable
sudo ufw status verbose
ss -lntp
curl -I http://YOUR_SUBDOMAIN.duckdns.org/lobby
curl -I https://YOUR_SUBDOMAIN.duckdns.org/lobby
```

Acceptance requires trusted HTTPS, an HTTP-to-HTTPS redirect, security headers,
only loopback listeners on 8765, no listener on 8766, successful login/CSRF
flows, two-source client-IP rate-limit tests, and complete Human/AI play flows.

## 7. Backups and rollback

Set `TRPG_BACKUP_MIRROR_DIR` to storage outside this VPS or pull each verified
daily backup to an operator-controlled machine. The 10 GB VPS disk must not be
the only copy. Review `journalctl -u solo-trpg-disk-check` daily warnings. At
85% the timer creates the configured write-pause flag and the application
automatically returns `503 storage_pressure` for DOCX uploads while login and
active games remain available; the flag is removed after usage falls below
85%.

Rollback order:

1. Stop Caddy and `solo-trpg.service`.
2. Restore the last verified business backup.
3. Restore the source from Git tag `pre-linux-vps-deploy-20260713` or the
   independently verified Git Bundle.
4. Run recovery and credential checks before reopening Caddy.
