# Deploying Northstar Trading to an AWS EC2 Ubuntu server

This guide deploys this repository as a website on one Ubuntu EC2 instance, with MySQL on the same instance, Nginx in front of FastAPI, and HTTPS. It is written for the Windows PowerShell computer where the project currently lives at `D:\robot_trading\trading`.

The commands assume Ubuntu 22.04/24.04, SSH access, and a domain name such as `trade.example.com`. Replace every value in angle brackets with your own value; do not type the angle brackets. If your server is Amazon Linux, its login user and package commands differ (`ec2-user` and `dnf`).

> This deploys the application but does not make a trading strategy profitable. Start with Local Demo and exchange sandbox credentials. Do not connect live keys until you have checked the testnet behavior, fills, fees, and recovery process.

## 1. Prepare the EC2 instance in AWS

1. In the AWS Console, open **EC2 > Instances** and note the instance's Region, public IPv4 address, operating system, and key pair. This guide assumes an Ubuntu image and a running instance.
2. Allocate and associate an **Elastic IP** if the address must stay stable across instance stops/starts. AWS public IPv4 addresses, including Elastic IPs, can incur charges. See [AWS Elastic IP documentation](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/elastic-ip-addresses-eip.html).
3. In the instance's security group, set inbound rules:

   | Type | Port | Source |
   |---|---:|---|
   | SSH | 22 | My IP only |
   | HTTP | 80 | `0.0.0.0/0` and, if using IPv6, `::/0` |
   | HTTPS | 443 | `0.0.0.0/0` and, if using IPv6, `::/0` |

   Do not open ports 3306 (MySQL) or 8000 (Uvicorn) to the internet. AWS recommends limiting SSH sources; web servers need HTTP/HTTPS ingress. See [AWS security group examples](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/security-group-rules-reference.html).
4. In your domain registrar's DNS page, create an **A record** for `trade.example.com` pointing to the Elastic IP. Allow DNS time to propagate before requesting the HTTPS certificate.
5. Keep your EC2 private key file private. Never copy it into the repository or onto the server.

## 2. Connect from Windows

Open PowerShell on your development computer. Change the key path and address to match yours:

```powershell
$Key = "$env:USERPROFILE\.ssh\my-ec2-key.pem"
$Server = "ubuntu@<EC2_PUBLIC_IP>"
ssh -i $Key $Server
```

If SSH reports that the key file permissions are too open, restrict its Windows ACL permissions before connecting. If your image is Amazon Linux, use `ec2-user@<EC2_PUBLIC_IP>` instead.

## 3. Install server packages

Run these commands in the SSH terminal on the EC2 server:

```bash
sudo apt update
sudo apt upgrade -y
sudo apt install -y python3 python3-venv python3-pip mysql-server nginx certbot python3-certbot-nginx
sudo timedatectl set-ntp true
timedatectl status
```

Python 3.11 or newer is required by this project. Check the installed version:

```bash
python3 --version
```

## 4. Create the production database and a restricted MySQL user

Generate a strong database password on the server and copy it temporarily into your password manager. This command prints a secret; do not paste it into chat or commit it:

```bash
openssl rand -hex 32
```

Open the local MySQL administrator console:

```bash
sudo mysql
```

Run the following SQL, replacing `REPLACE_WITH_GENERATED_HEX_PASSWORD` with the generated password, then exit MySQL:

```sql
CREATE DATABASE tradding CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER 'trading_app'@'localhost' IDENTIFIED BY 'REPLACE_WITH_GENERATED_HEX_PASSWORD';
GRANT ALL PRIVILEGES ON tradding.* TO 'trading_app'@'localhost';
FLUSH PRIVILEGES;
EXIT;
```

The app connects to `127.0.0.1`; its database account is scoped to the `tradding` database and is not MySQL root.

## 5. Package and upload the project from Windows

Open a **second PowerShell window** on your development computer (leave the SSH session available). From the project directory, create an archive excluding local secrets, virtual environments, Git metadata, and Python caches:

```powershell
Set-Location D:\robot_trading\trading
$Key = "$env:USERPROFILE\.ssh\my-ec2-key.pem"
$Server = "ubuntu@<EC2_PUBLIC_IP>"
$Archive = "$env:TEMP\northstar-trading.tar.gz"
tar.exe -czf $Archive --exclude=.git --exclude=.venv --exclude=.env --exclude=__pycache__ --exclude=.pytest_cache .
scp -i $Key $Archive "${Server}:/tmp/northstar-trading.tar.gz"
```

The archive intentionally excludes `.env`; you will create a new production-only environment file on the server. Do not upload development API keys or local database credentials.

## 6. Install the application under a dedicated Linux account

Back in the SSH session:

```bash
sudo useradd --system --create-home --home-dir /opt/robot-trading --shell /usr/sbin/nologin trading
sudo tar -xzf /tmp/northstar-trading.tar.gz -C /opt/robot-trading
sudo chown -R trading:trading /opt/robot-trading
sudo -u trading python3 -m venv /opt/robot-trading/.venv
sudo -u trading /opt/robot-trading/.venv/bin/python -m pip install --upgrade pip
sudo -u trading /opt/robot-trading/.venv/bin/pip install -r /opt/robot-trading/requirements.txt
```

If you redeploy to this same server later, `useradd` will say the account already exists; continue with the archive extraction and ownership commands.

## 7. Create production secrets and `.env`

Generate two independent secrets. Save the outputs in a password manager before continuing. The Fernet key is needed to decrypt exchange credentials already stored in the database; losing it makes those credentials unrecoverable.

```bash
/opt/robot-trading/.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(48))'
/opt/robot-trading/.venv/bin/python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
```

Create the production environment file:

```bash
sudo -u trading nano /opt/robot-trading/.env
```

Enter the following, replacing every placeholder. The MySQL password is hex, so it can be inserted directly in the URL. Do not add quotes around values:

```dotenv
APP_ENVIRONMENT=production
BOOTSTRAP_ENABLED=false
SESSION_COOKIE_SECURE=true
JWT_SECRET=<first-generated-secret>
CREDENTIAL_ENCRYPTION_KEY=<generated-Fernet-key>
DATABASE_URL=mysql+pymysql://trading_app:<generated-hex-database-password>@127.0.0.1:3306/tradding?charset=utf8mb4
ACCESS_TOKEN_MINUTES=60
ESTIMATED_FEE_RATE=0.001
```

Save and close nano with **Ctrl+O**, Enter, **Ctrl+X**. Then restrict access:

```bash
sudo chown trading:trading /opt/robot-trading/.env
sudo chmod 600 /opt/robot-trading/.env
```

Production must not seed the development-only `demo@local.test` account. With `BOOTSTRAP_ENABLED=false`, create your account through the website's Register page after deployment. Back up the Fernet key separately from the encrypted database backup; restrict access to both.

## 8. Initialize the schema

This project creates missing tables during application startup. You can initialize explicitly using the same production `.env` first:

```bash
cd /opt/robot-trading
sudo -u trading .venv/bin/python -m app.init_db
```

It should report that the schema was initialized and that the bootstrap account was not created. If it fails, check the database URL and MySQL service:

```bash
sudo systemctl status mysql --no-pager
```

## 9. Run FastAPI as a supervised service

Create the service unit:

```bash
sudo nano /etc/systemd/system/trading.service
```

Paste:

```ini
[Unit]
Description=Northstar Trading FastAPI application
After=network-online.target mysql.service
Wants=network-online.target

[Service]
Type=simple
User=trading
Group=trading
WorkingDirectory=/opt/robot-trading
EnvironmentFile=/opt/robot-trading/.env
ExecStart=/opt/robot-trading/.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1 --proxy-headers --forwarded-allow-ips=127.0.0.1
Restart=always
RestartSec=5
TimeoutStopSec=30
PrivateTmp=true
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
```

Use **one worker**. The trading poller runs inside the application process; multiple workers could start multiple pollers. Do not add `--reload` in production. Enable and start the service:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now trading
sudo systemctl status trading --no-pager
```

Read application logs with:

```bash
sudo journalctl -u trading -n 100 --no-pager
sudo journalctl -u trading -f
```

At this point Uvicorn listens only on `127.0.0.1:8000`; it is not publicly exposed.

## 10. Configure Nginx as the HTTPS front door

Replace `trade.example.com` below with your DNS name:

```bash
sudo nano /etc/nginx/sites-available/trading
```

Paste:

```nginx
server {
    listen 80;
    listen [::]:80;
    server_name trade.example.com;

    client_max_body_size 2m;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 120s;
    }
}
```

Enable it, validate the config, and reload Nginx:

```bash
sudo ln -s /etc/nginx/sites-available/trading /etc/nginx/sites-enabled/trading
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t
sudo systemctl reload nginx
```

Request and install the TLS certificate after DNS points to the server and inbound ports 80/443 are reachable:

```bash
sudo certbot --nginx -d trade.example.com
sudo certbot renew --dry-run
```

Certbot's Nginx flow configures HTTPS and can redirect HTTP to HTTPS. See the [Certbot Nginx instructions](https://certbot.eff.org/instructions?os=ubuntujammy&tab=standard&ws=nginx). HTTPS is required for the app's production secure session cookie.

## 11. Verify the deployed website

From your computer, open `https://trade.example.com` (replace with your domain) and check:

1. The home page loads and the browser shows a valid HTTPS certificate.
2. Register a normal user, sign in, and reach `/dashboard`.
3. Confirm the seeded development credentials are not accepted on this deployment.
4. Select **Local Demo**, check the virtual balance, and verify the chart, strategy, and trade history.
5. Connect Binance Spot Testnet or OKX Demo Trading credentials and verify balance only in the matching sandbox mode. Do not begin with live API keys.
6. If you test the strategy, confirm it waits for the configured new signal and inspect bot status, trade history, and server logs.

Useful server checks:

```bash
curl -I http://127.0.0.1:8000
curl -I https://trade.example.com
sudo systemctl is-enabled trading
sudo systemctl is-active trading nginx mysql
```

Do not open port 8000 to make the first command work; it runs locally on the EC2 server.

## 12. Keep it running and know what a restart means

Systemd starts the app after server boot and restarts the process after a crash. Inspect status and logs with `systemctl` and `journalctl` above. A server reboot, app restart, network outage, or exchange API outage interrupts market polling. The app can pause a strategy after a data gap when a position is open; inspect/reconcile the exchange position before restarting automation. Stopping the robot does **not** close an exchange position or cancel an exchange order.

Avoid multiple EC2 copies of this app using the same database while bots are active. The current trading poller is process-local and this project is configured for one app worker on one instance.

## 13. Back up MySQL and protect recovery keys

Create a private backup directory and take a compressed snapshot:

```bash
sudo install -d -m 700 /var/backups/trading
sudo sh -c 'umask 077; mysqldump --single-transaction tradding | gzip > /var/backups/trading/tradding-$(date +%F-%H%M).sql.gz'
sudo ls -lh /var/backups/trading
```

Copy backups off the instance regularly and test restoring a backup on a separate database. Restrict the backup storage, enable encryption and block public access if using S3. If the instance stops or is lost, its attached disk/backups and the Fernet key are needed to recover encrypted exchange credentials. Prefer an EC2 IAM role with only the specific S3 permissions needed over long-lived AWS access keys on the server; see [AWS IAM roles for EC2](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/iam-roles-for-amazon-ec2.html).

## 14. Deploy a later code update

Before changing code, stop the service and check exchange positions/orders; stopping the process does not close them. Back up the database first. Create and upload a fresh archive with the PowerShell commands in step 5, then on the server:

```bash
sudo systemctl stop trading
sudo tar -xzf /tmp/northstar-trading.tar.gz -C /opt/robot-trading
sudo chown -R trading:trading /opt/robot-trading
sudo -u trading /opt/robot-trading/.venv/bin/pip install -r /opt/robot-trading/requirements.txt
sudo systemctl start trading
sudo systemctl status trading --no-pager
sudo journalctl -u trading -n 100 --no-pager
```

Keep `/opt/robot-trading/.env` out of deployment archives. Before upgrading dependencies or code, retain a database backup and be ready to restore the previous code if startup fails.

## Common problems

| Symptom | Checks |
|---|---|
| Browser cannot connect | Confirm DNS A record, Elastic IP association, security-group ports 80/443, and `sudo systemctl status nginx trading`. |
| HTTPS certificate fails | Confirm DNS has propagated, port 80 is reachable, and the Nginx `server_name` matches the requested domain. |
| HTTP 502 Bad Gateway | Check `sudo systemctl status trading` and `sudo journalctl -u trading -n 100 --no-pager`; confirm Uvicorn binds to `127.0.0.1:8000`. |
| Database connection error | Check `mysql.service`, database/user/password in `.env`, and that the database is named `tradding`. |
| App refuses production startup | Check `APP_ENVIRONMENT=production`, `BOOTSTRAP_ENABLED=false`, `SESSION_COOKIE_SECURE=true`, strong `JWT_SECRET`, and valid `CREDENTIAL_ENCRYPTION_KEY`. |
| Login cookie is not retained | Use the HTTPS domain, not the raw IP or HTTP address; check browser cookie settings and Nginx forwarded headers. |
| Bot pauses or does not resume | Inspect dashboard notification and `journalctl`; check exchange connectivity and reconcile an open position after gaps. |

## AWS references

- [EC2 security-group rules for web servers and SSH](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/security-group-rules-reference.html)
- [Elastic IP addresses](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/elastic-ip-addresses-eip.html)
- [IAM roles for applications on EC2](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/iam-roles-for-amazon-ec2.html)
- [Certbot with Nginx](https://certbot.eff.org/instructions?os=ubuntujammy&tab=standard&ws=nginx)
