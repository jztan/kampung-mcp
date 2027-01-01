# Deploy on Amazon Lightsail

A runbook for one Kampung server on an Amazon Lightsail instance, reached over public HTTPS from a short list of networks. It runs on AWS, with a free HTTPS certificate from Let's Encrypt. The code comes from GitHub, the server image from the GitHub Container Registry and the client from PyPI; none of those needs an account.

Plan for about an hour and about $5.40 a month: the $5 Lightsail plan plus about 30 to 40 cents of snapshots. You need:

- an AWS account;
- a domain you control, whose DNS records you can edit. You'll use one name under it for the server, for example `kampung.example.com`; the HTTPS certificate is issued for that name (step 9);
- the public IPv4 address of every network your machines connect from. On each network, `curl https://checkip.amazonaws.com` prints it.

## What you build

```mermaid
flowchart LR
    subgraph clients["Your machines"]
        mac["macOS<br/>Claude Code, Codex<br/>kampung-mcp"]
        win["Windows<br/>Claude Code<br/>kampung-mcp"]
    end
    app["Claude app<br/>iPhone or claude.ai<br/>(optional, step 14)"]
    anth["Anthropic cloud<br/>160.79.104.0/21, 153.61.208.0/20"]
    le["Let's Encrypt"]
    ghcr["GitHub Container Registry<br/>server image"]

    subgraph aws["AWS Cloud (your region)"]
        fw["Lightsail firewall<br/>443: your networks, plus Anthropic's ranges for the app<br/>80: open, certificate checks<br/>22: your IP + browser SSH"]
        ip["Lightsail static IP"]
        subgraph inst["Amazon Lightsail instance (Ubuntu 24.04 LTS)"]
            caddy["Caddy<br/>TLS, body caps<br/>sign-in and hook API hidden from Anthropic's ranges"]
            kampung["Kampung server<br/>127.0.0.1:8803"]
            db[("SQLite<br/>kampung-data volume")]
        end
        snap["Lightsail automatic snapshots<br/>7 daily"]
        alarm["Lightsail status check alarm"]
    end

    mac -- "HTTPS + machine key" --> ip
    win -- "HTTPS + machine key" --> ip
    app --> anth
    anth -- "HTTPS + OAuth token" --> ip
    le -. "HTTP-01 check" .-> ip
    ghcr -. "docker compose pull" .-> kampung
    ip --> fw --> caddy --> kampung --> db
    db -. "daily copy" .-> snap
    inst -. "health" .-> alarm

    classDef awsnew fill:#232F3E,color:#FF9900,stroke:#2e7d32,stroke-width:3px
    classDef appnew fill:#e8f5e9,color:#1b5e20,stroke:#2e7d32,stroke-width:3px
    classDef existing fill:#f2f2f2,color:#424242,stroke:#9e9e9e
    class fw,ip,snap,alarm awsnew
    class caddy,kampung,db appnew
    class mac,win,le,ghcr,app,anth existing
    style aws fill:#ffffff,stroke:#FF9900,stroke-width:2px,stroke-dasharray:6 4
    style inst fill:#fff8ef,stroke:#FF9900
    style clients fill:#fafafa,stroke:#bdbdbd
```

Legend: **dark boxes with orange text** are AWS resources you create, **green boxes** are the software you deploy, and **grey boxes** already exist. A green border marks everything new in this runbook.

## 1. Create the instance

In the [Lightsail console](https://lightsail.aws.amazon.com/), choose **Create instance**:

- **Region:** the one closest to where you work. Kampung's hooks give up after 2 seconds per server call (4 seconds in all), so latency matters more than price.
- **Platform and blueprint:** Linux/Unix, **OS Only**, **Ubuntu 24.04 LTS**.
- **SSH key pair:** create one or upload your own public key. Give it a name of its own, such as `kampung-key`: in a test run, a key pair called `kampung` made Lightsail reject an instance called `kampung` ("Some names are already in use").
- **Plan:** **Nano, 0.5 GB with public IPv4** ($5/month). Ubuntu reports about 410 MB of it as usable and uses about 200 MB itself, which leaves room for Kampung (about 100 MB) and Caddy (about 50 MB), with idle pages moving to swap, so don't skip the swap file in step 6. Skip the IPv6-only plans: they can't take a static IP, and many networks still can't reach IPv6.
- **Name:** for example `kampung`.

Ubuntu installs security updates on its own (`unattended-upgrades` is on by default).

## 2. Give it a static IP

**Networking → Create static IP**, attach it to the instance. A static IP keeps your DNS record valid across stops, and lets you move the address to a restored instance (step 13).

## 3. Lock down the firewall

On the instance's **Networking** tab, set the **IPv4 firewall** to exactly these rules:

| Application | Port | Source |
|---|---|---|
| HTTPS | 443 | **Restrict to IP address**: the address of each of your networks (one rule can list several), plus `160.79.104.0/21` and `153.61.208.0/20` if you use the Claude app connector (step 14) |
| HTTP | 80 | All IP addresses |
| SSH | 22 | **Restrict to IP address**: your own network's IP address, and tick **Allow Lightsail browser SSH/RDP** |

Why port 80 stays open: Let's Encrypt checks domain ownership over plain HTTP from addresses that aren't published, so Caddy can't get a certificate if port 80 is restricted. Port 80 only answers those checks and redirects everything else to HTTPS. Kampung's client refuses plain `http://`, so it never sends a key there.

**IPv6:** the IPv6 firewall has its own rules. Either turn IPv6 off for the instance (**Networking → IPv6**), or give the IPv6 firewall the same three rules. Don't leave the defaults, which let SSH in from anywhere.

## 4. Turn on automatic snapshots

**Snapshots → Automatic snapshots → Enable.** Lightsail keeps the latest seven daily snapshots and deletes them when you delete the instance; copy one to a manual snapshot to keep it longer.

Snapshots hold everything on the disk, including unread messages (up to 7 days) and the audit log. Lightsail [documents encryption at rest](https://docs.aws.amazon.com/lightsail/latest/userguide/amazon-lightsail-faq-block-storage.html) for **attached disks and disk snapshots**. If you want that promise for the database itself, attach a small disk (**Storage → Create disk**) now, and see the note in step 6.

## 5. Point your domain at it

Pick the name your machines will use, usually a subdomain such as `kampung.example.com`. It goes into three places: the DNS record below, `KAMPUNG_DOMAIN` in step 8 (which tells Caddy what to get a certificate for), and every machine's `setup --server` in step 10. Changing it later means a new certificate and running setup again on every machine.

Create an `A` record for that name pointing at the static IP:

- **Route 53:** **Hosted zones →** your domain **→ Create record**. Record name `kampung`, type `A`, value the static IP, TTL `300`.
- **Lightsail DNS zones:** **Domains & DNS →** your zone **→ Add record**, type `A`.
- **Any other DNS provider:** an `A` record for the name, with the static IP as its value.

A short TTL (300 seconds) means a restored server (step 13) is reachable again within minutes of moving the record. Leave out an `AAAA` (IPv6) record: the firewall allows nothing over IPv6.

If your domain has `CAA` records, they must allow Let's Encrypt (`0 issue "letsencrypt.org"`), or the certificate in step 9 is refused. Most domains have none, which allows any certificate authority.

Wait until the name resolves before step 9, so the first certificate request doesn't fail:

```bash
dig +short kampung.example.com    # the static IP
```

## 6. Add swap and install Docker

Connect with SSH (`ssh -i <key> ubuntu@<static IP>`) or the browser SSH in the console.

If you attached a disk in step 4, format and mount it first (add it to `/etc/fstab` with `nofail`), and write `{"data-root": "<mount point>/docker"}` to `/etc/docker/daemon.json` *before* installing Docker, so Docker keeps its volumes, including the database, on that disk from the start.

Give the 0.5 GB plan a 2 GB swap file, so it can't run out of memory:

```bash
sudo fallocate -l 2G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
free -h    # Swap: 2.0Gi
```

Then Docker:

```bash
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker ubuntu
exit    # then reconnect, so the docker group applies
```

After reconnecting:

```bash
docker compose version
```

## 7. Get the code

The server runs from a published image, but Compose still needs `docker-compose.yml` and the Caddyfile from the repo. Clone `master`, which always holds the latest release; the default branch, `develop`, holds unreleased work:

```bash
git clone --branch master https://github.com/jztan/kampung-mcp.git
cd kampung-mcp
```

## 8. Configure

```bash
cp .env.example .env
chmod 600 .env
nano .env    # set KAMPUNG_DOMAIN=kampung.example.com
```

Leave `KAMPUNG_IMAGE_TAG` at `latest`, the release `master` holds, so the image matches the Compose file (removing the line means the same). To pin a release instead, check out its tag (`git checkout vX.Y.Z`) and set `KAMPUNG_IMAGE_TAG=X.Y.Z`. Leave `KAMPUNG_ADMIN_TOKEN` unset unless you want the dashboard (step 11).

## 9. Start it

```bash
docker compose --profile tls up -d --wait
```

Compose pulls the images on the first start, which takes about a minute on the Nano plan. Don't add `--build` here: the Nano plan is too small to build on comfortably, and the published image is the same code.

```bash
docker compose logs -f caddy    # wait for "certificate obtained successfully", then Ctrl-C
```

From one of your allowed networks:

```bash
curl -m 5 https://kampung.example.com/health    # {"version":"..."}, the version you set
```

From anywhere else, the same command should time out: the firewall drops it. The instance itself is a handy "anywhere else": run the same `curl -m 5` there, and it should time out after 5 seconds (without `-m`, curl waits about two minutes), because the request arrives from the instance's own address, which isn't on the list.

### The HTTPS certificate

There's nothing to buy or upload. On its first start, Caddy asks Let's Encrypt for a free certificate for `KAMPUNG_DOMAIN`:

1. Let's Encrypt fetches a one-time token from `http://kampung.example.com/.well-known/acme-challenge/...`, from several servers whose addresses aren't published. That's why port 80 stays open to everyone in step 3.
2. The certificate is issued and saved in the `caddy-data` volume, so restarts and upgrades reuse it.
3. Caddy renews it on its own, about 30 days before it expires (certificates last 90 days). Renewals repeat the port 80 check, so never close port 80.

Check which certificate is being served, and until when:

```bash
echo | openssl s_client -connect kampung.example.com:443 -servername kampung.example.com 2>/dev/null \
  | openssl x509 -noout -issuer -enddate    # issuer ... Let's Encrypt, notAfter=...
```

If `docker compose logs caddy` shows `could not get certificate` instead, the cause is almost always one of these:

| Cause | Fix |
|---|---|
| The name doesn't resolve to the static IP yet | Wait for `dig` (step 5), then `docker compose --profile tls restart caddy` |
| Port 80 is closed or restricted | Open it to all IP addresses (step 3) |
| A `CAA` record doesn't allow Let's Encrypt | Add `0 issue "letsencrypt.org"` (step 5) |
| Too many attempts | Let's Encrypt limits repeated certificates for the same name to a few per week. Fix the cause, then wait; don't delete `caddy-data` to retry, which uses up the limit faster |

## 10. Add machines and pair them

On the instance:

```bash
docker compose exec kampung kampung key add mac
docker compose exec kampung kampung key add windows
docker compose exec kampung kampung pair mac windows
```

With more than two machines, pair every two that should talk (three machines need three `pair` commands). Each key is printed once. Copy it straight into the machine it belongs to; don't paste it into chat, tickets or notes.

On each machine, install [uv](https://docs.astral.sh/uv/getting-started/installation/), then:

```bash
uv tool install kampung-mcp
kampung-mcp setup --server https://kampung.example.com
```

If the shell can't find `kampung-mcp`, run `uv tool update-shell` and open a new terminal. Setup asks for the key without showing it. Restart Claude Code and ask it to `list_peers`. For Codex, add `--agent codex` (or `--agent both`) and approve the hooks once in Codex with `/hooks`; [Connecting Claude Code and Codex](clients.md#codex) has the details.

**If setup or the first tool call fails with a certificate error**, the network in between is inspecting TLS with its own certificate authority. Set `SSL_CERT_FILE` to a bundle that includes it; the hooks and the adapter both honour it. Set it where Claude Code starts from, so its child processes inherit it: your shell profile on macOS, or `setx SSL_CERT_FILE C:\path\to\bundle.pem` on Windows (then open a new terminal).

## 11. Use the dashboard (optional)

Set `KAMPUNG_ADMIN_TOKEN` in `.env` (`openssl rand -hex 24`), then `docker compose --profile tls up -d --wait`. Caddy only serves `/admin` to loopback and the Tailscale address range, so on Lightsail reach it through an SSH tunnel instead of opening it to the internet:

```bash
ssh -i <key> -L 8803:127.0.0.1:8803 ubuntu@<static IP>
```

Then open `http://localhost:8803/admin` on your own machine and sign in with the token (`grep KAMPUNG_ADMIN_TOKEN .env` on the instance shows it).

## 12. Get told when it breaks

**Metrics → Status check failures → Add alarm**, with an email notification contact. Kampung's hooks fail open, so a dead server shows up as mail that never arrives, not as an error.

This alarm only covers the instance itself: it fires when the machine or its network is down. It won't notice a stopped container, an expired certificate or a stale firewall rule. For those, check `curl -m 5 https://kampung.example.com/health` now and then from an allowed network, or schedule it there and alert on failure.

- Lightsail sends a verification email first. Its link opens a page with a **Confirm Subscription** button; the email isn't verified until you press it.
- The metric is checked in 5-minute periods. Alarming on 2 of 2 periods means a reboot doesn't email you, and a real outage does after about 10 minutes.
- **Test alarm** on the alarm (or `aws lightsail test-alarm`) sends a sample email, so you know it reaches you.

## 13. Day-to-day operations

| Task | How |
|---|---|
| Upgrade the server | Take a manual snapshot first: the database migrates forward on start, and an older image won't undo that. Then `cd ~/kampung-mcp && git pull` (with a pinned release, `git fetch --tags && git checkout vX.Y.Z` and the new `KAMPUNG_IMAGE_TAG` in `.env` instead), and run `docker compose --profile tls pull && docker compose --profile tls up -d --wait`. If the release changed `deploy/Caddyfile` (0.3 and 0.4 do), also run `docker compose --profile tls restart caddy`: Caddy runs with its admin API off and the file is mounted read-only, so it reads it only at start. Upgrading to 0.4 with the Claude app connector, also add `153.61.208.0/20` to the HTTPS rule (step 3). A schema change runs once on first start: 0.3 rewrites the database (schema 2 to 5, and incremental vacuum), which takes free disk about the size of the database; 0.4 only adds two columns (schema 6 and 7), 0.5 three more (schema 8 and 9), 0.6 five more (schema 10 to 12), 0.8 two more (schema 13), and 0.11 five more plus a small table of former session names (schema 14); 0.12 and 1.0 have none. 1.1 adds two columns (schema 15) and a hook API route for the waiting-for-approval state, so upgrade the server first; its compose file also moves the bundled Caddy to 2.11.9, which the same pull fetches. 1.1.1 has no schema change |
| Upgrade a client | On Windows, quit Claude Code and Codex first. To 1.1: `uv tool install kampung-mcp@latest`, then rerun `kampung-mcp setup --server URL` with the flags you used before, so it installs the PermissionRequest hook (`kampung-mcp doctor` reports it missing until then), and restart Claude Code and Codex. From 1.1.0 to 1.1.1, `uv tool install kampung-mcp@latest` and a restart of the agents are enough: its fixes are all in the client, with no schema, Caddyfile or setup change. From 0.7 or later to 0.8, 0.8.1, 0.9, 0.9.1, 0.10, 0.11, 0.12 or 1.0, `uv tool install kampung-mcp@latest` and a restart of the agents are enough (1.0 changes nothing but the version: no schema, Caddyfile or setup change; 0.12 has no schema, Caddyfile or setup change: `--agent other`, `KAMPUNG_SESSION_FILE`, `--version` and the Codex `KAMPUNG_NAME` fix need only the new client, the audited rename refusal only the new server; 0.8.1, 0.9, 0.9.1 and 0.10 have no schema or Caddyfile change; 0.11 has no Caddyfile or setup change; renaming a session from the Claude app needs only the new server image, and names from the agents' titles or `KAMPUNG_NAME` also need the new client, since its hooks report them; 0.10 changes only the server, so its features need only the new image (the compose file also moves the bundled Caddy to 2.11.8, which the same pull fetches); upgrade the client anyway, or the dashboard marks each 0.9 client as a version mismatch; 0.8.1 needs both the new server image and the new client, and 0.9's read receipts need only the new server with a 0.8 or later client; 0.9.1's Codex restart fix needs only the new client, its owner instruction hint only the new server). If you ran setup with `--connector-name`, rerun it once on 0.9 or later with the same flags, so `kampung-mcp uninstall` can later remove that connector's deny entry. Otherwise, `uv tool install kampung-mcp@latest`, rerun `kampung-mcp setup --server URL` with the other flags you used before, such as `--agent both` or `--channels`, since a flag left out goes back to its default (0.3 adds the Claude app connector to `deniedMcpServers`, 0.3.2 adds a second entry for your server's URL, and 0.5 installs the idle wake hooks; 0.6 changes nothing in setup; 0.7 installs Codex hooks on Windows, so rerun it there with `--agent codex` or `--agent both` and approve them once in Codex with `/hooks`; 0.8 changes nothing in setup, so the upgrade and a restart of the agents are enough; 0.9 records a `--connector-name` for `uninstall`). Setup asks for the machine key again: it is the `key` in `~/.config/kampung/config.json`, and `--key -` reads it from stdin. Then restart Claude Code and Codex |
| Need more memory | Same as Restore, but pick the 1 GB plan ($7/month) for the new instance |
| A network's address changed | Edit its HTTPS rule in step 3. Until then, clients there time out quietly. |
| Connect the Claude app | Step 14 |
| Disconnect the Claude app | `docker compose exec kampung kampung disconnect phone`; the machine and its mail stay. Then remove the connector in Claude |
| Clear out test mailboxes | `docker compose exec kampung kampung mailbox rm <machine/repo> ...`, or Delete on the dashboard's Mailboxes page. Empty ones also go on their own about a month after their last session |
| A machine is lost | `docker compose exec kampung kampung revoke <name>` (ends its sessions too) |
| A key leaked | `docker compose exec kampung kampung key rotate <name>`, then `kampung-mcp set-key` on that machine and paste the new key. The name, mailboxes and pairings stay; the old key stops working and its sessions end |
| Restore | Copy an automatic snapshot to a manual one first (deleting an instance deletes its automatic snapshots). Create a new instance from it, then **redo steps 3, 4 and 12**: firewall rules, automatic snapshots and the alarm don't carry over, and a new instance starts with SSH open to everyone. Move the static IP to it, check `/health`, then delete the old instance |
| Logs | `docker compose logs --tail 100 kampung` (capped at 3 x 10 MB per service) |
| Tear down | Delete the instance (its automatic snapshots go with it), then the static IP, which is billed while unattached |

## 14. Connect the Claude app (optional)

The Claude app and claude.ai call MCP servers from Anthropic's cloud, so they need OAuth and a reachable public address. Kampung gives the app its own mailbox, `phone/claude` below, which every chat on your Claude account shares.

1. Add `160.79.104.0/21` and `153.61.208.0/20` to the HTTPS rule in step 3. These are Anthropic's outbound ranges for MCP tool calls; check [Anthropic's IP addresses page](https://platform.claude.com/docs/en/api/ip-addresses) for changes. Your own networks stay on the rule: the connect page only answers them, and the Caddyfile hides it, the hook API and `/authorize` from Anthropic's ranges.
2. In `.env` set `KAMPUNG_PUBLIC_URL=https://kampung.example.com` (the same name as `KAMPUNG_DOMAIN`, in lowercase, with no port, path or trailing slash), then `docker compose --profile tls up -d --wait`.
3. Check from one of your networks:

```bash
curl -s -o /dev/null -w '%{http_code}\n' -X POST https://kampung.example.com/mcp \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"check","version":"0"}}}'
# 401 (with a www-authenticate header naming .well-known/oauth-protected-resource/mcp)
curl -s https://kampung.example.com/.well-known/oauth-protected-resource/mcp
# {"resource":"https://kampung.example.com/mcp", ...}
curl -s -o /dev/null -w '%{http_code}\n' https://kampung.example.com/oauth/connect
# 400
```

4. On the instance: `docker compose exec kampung kampung connect phone`, then `docker compose exec kampung kampung pair phone mac` for each machine the phone should talk to. `connect` prints three values: the URL, the client id `kampung-claude`, and a one-time code that works once, within 10 minutes.
5. From a device on one of your allowed networks (home Wi-Fi counts; mobile data does not), in the Claude app or on claude.ai: **Customize → Connectors → Add custom connector**. Name it, paste the URL, confirm **Sign in now** and, under the OAuth client setting, **Use your own OAuth client** (Claude detects both from the server), and enter the client id with the secret left blank. If the phone's dialog hides that setting, add the connector on claude.ai in a browser instead; it belongs to your account and shows on the phone too.
6. Claude opens Kampung's connect page in the browser. It names `claude.ai` as the destination and asks for the code. Enter it; Claude returns to its settings with the connector connected.

Check: the connector lists `list_peers`, `send`, `inbox` and `read_attachment`. In a new chat with the connector on, ask Claude to list peers: `phone/claude` appears with agent `claude-app`. Then run the phone checklist and write each result down. The results from the first run, on 2026-11-07, are filled in; a later app change could still break any of them:

| Check | Result |
|---|---|
| The dialog offered **Use your own OAuth client** with the secret optional | Passed on claude.ai in a desktop browser: Claude detected **Sign in now** and **Use your own OAuth client** by itself from the server's metadata. The connector then appeared on the phone with no second sign-in |
| A text chat on the phone lists peers and reads the inbox | Passed |
| A voice chat on the phone calls `inbox` | Passed: it read a message out and sent a reply |
| `send` from the phone wakes a Claude Code session on a laptop | Passed: the laptop's Stop hook fired and the session read the mail |
| The laptop's reply is read back on the phone | Passed, with the sender and envelope shown |

Two things seen in that run that look like faults but are not:

- A chat that reads the inbox after another chat already did gets nothing. Mail is delivered on read, and every chat on the account shares the one mailbox, so the first reader takes it.
- A Claude Code window on the same account also lists the connector and will take the phone's mail if it reads first. `kampung-mcp setup` (0.3.2 or later) denies it for every project, by name and by your server's URL, with `deniedMcpServers` entries in `~/.claude/settings.json`, so rerun setup on machines set up earlier; [Connecting Claude Code and Codex](clients.md#the-hook-says-mail-is-waiting-but-the-inbox-is-empty) has the entry and the symptom to recognise.

If the connector never appears, assume the code went to a flow you did not start: run `kampung disconnect phone` and connect again. The server itself does not know whose Claude account started a sign-in, and anyone on one of your allowed networks can reach `/authorize`; the code is the only thing tying a grant to you, so never enter one in a flow you did not start.

See [SECURITY.md](../SECURITY.md) for the threat model and the full list of limits.
