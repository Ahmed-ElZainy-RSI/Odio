# Deploying the AI engine on Windows Server

For the person who deploys and operates the engine. You need to know Windows Server and
PowerShell, not this codebase.

<!-- VERIFY: controller. The Task 10 scripts and status.py were read while still uncommitted
and the end-to-end CI smoke test had not been seen to pass. Re-check parameters, the
deploy-summary.json fields, Event IDs and messages against the committed files. -->

## What you are installing

- One Windows service, `ai-engine` (shown as **Reading First AI Engine**).
- Two modes, chosen by `host.toml`:
  - **IIS mode** (an `[iis]` table; the default on a server with IIS): the engine listens
    on `127.0.0.1` only, behind its **own** IIS site and certificate. See
    [IIS mode](#iis-mode) below.
  - **Direct mode** (no `[iis]`): it serves HTTPS itself, on its own port (normally 9443)
    with its own self-signed certificate. No IIS is used.
- It keeps jobs **in memory only**. A restart or crash erases them; the Backend resubmits.
- Run **exactly one** engine per environment. No load balancing.
- One script, `Deploy-AiEngine.ps1`, installs, updates and rolls back.
- It touches only its own folder, service, firewall rule group `AI Engine`, scheduled task
  `AiEngine-Status` and Event Log source `AiEngine`. It also turns on Windows long paths
  (`LongPathsEnabled`) if they are off.

The examples use `D:\ai-engine` as the install folder (the *root*). Run every command in an
**elevated, 64-bit Windows PowerShell 5.1**.

## IIS mode

Add to `host.toml` (the values are the current server's):

```toml
[iis]
host_name = "ai-engine.5.9.241.170.sslip.io"  # the name the Backend calls; must resolve here
ip = "5.9.241.170"                             # address of the https binding ("*" = all)
# certificate = "acme"                         # default; "self-signed" for CI/offline hosts
# log_retention_days = 30                      # IIS request logs kept this long (1-3650)
```

Needs IIS with **URL Rewrite 2.1** and **ARR 3.0**; the deploy stops before touching
anything if one is missing. It enables the server-level ARR proxy if it is off (and says
so); nothing else at server level changes.

What the deploy then owns, all matched by exact name, and adopts as-is when it is already
there (nothing is recreated):

- App pool and site **`AI-Engine`** (no managed code, AlwaysRunning), physical path
  `<root>\iis` (every `iis\*.html` page and `web.config`, which forwards only `/api/` to
  `http://127.0.0.1:<internal port>` with the original, still-encoded URL).
- Bindings `http *:80:<host_name>` (only for Let's Encrypt's check) and
  `https <ip>:<public port>:<host_name>` with SNI.
- Its **own Let's Encrypt certificate** in `LocalMachine\WebHosting`, from its **own
  win-acme** in `<root>\tools\win-acme` (client `ai-engine-acme`, data in
  `<root>\tools\win-acme\data`, renewal task `ai-engine-acme renew
  (acme-v02.api.letsencrypt.org)`). win-acme runs only when the binding has no
  certificate for `host_name` good for more than 30 days, or with `-RenewCertificate`.
- Request logs in `<root>\logs\iis\W3SVC<site id>\`; the 5-minute `AiEngine-Status` task
  deletes `*.log` there older than `log_retention_days`.

Ports: the **public** port is the site's https binding port (kept), else chosen like the
direct-mode port (9443-9543). The **internal** loopback port is the previous one, else
9548-9598. Both are in `deploy-summary.json` (`public_port`, `internal_port`), with `url`,
`iis_site`, `certificate_thumbprint`, `certificate_expires` and `certificate_issuer`. The
firewall group `AI Engine` opens the public port only; port 80 rules are never touched.

The Backend calls `https://<host_name>:<public port>/api/` (today
`https://ai-engine.5.9.241.170.sslip.io:9447/api/`). In acme mode the certificate is a
public one: **the Backend needs no `.cer`**. In self-signed mode give them
`<root>\services\tls\ai-engine.cer`.

A rollback restores the previous release, its service settings and `web.config`'s port; the
site and certificate stay. Uninstall also removes the site, app pool, renewal task and our
certificate (never another site's), with `<root>\iis`, `<root>\tools` and
`<root>\logs\iis`.

## Site record

Fill this in before the first deployment.

| Question | Answer / date |
|---|---|
| Windows Server version and edition | |
| Outbound proxy? Does the network inspect TLS? | |
| Domain-joined? Which monitoring and log tools? | |
| Is there a secret vault this host can read? | |
| Expected volume: pages per day, peak hour, share of audio | |
| Backend team has agreed [the stateless addendum](v2-stateless-addendum.md) | |
| Agreed Windows Update window | |

## 1. Prerequisites

| Item | Requirement |
|---|---|
| Windows | Server 2019 (build 17763) or later, x64. Server Core is fine |
| Disk | A fixed NTFS drive with at least 20 GB free. Suggested: a 100 GB SSD data volume |
| Size | Suggested start: 8 vCPU, 16 GB RAM |
| Runtime | Microsoft Visual C++ 2015-2022 x64 redistributable. Python is in the release zip; do not install it |
| Clock | Synchronised to NTP or the domain. Check `w32tm /query /source`: it must not say `Local CMOS Clock` |
| Service account | A gMSA (domain) or a local user such as `svc-ai-engine`. Create it first |
| Outbound HTTPS | The Backend URL, the storage hosts of its file URLs, `generativelanguage.googleapis.com` (Gemini), and LightOn if used |
| Inbound | The Backend's outbound IP addresses. Ask the Backend team |
| Antivirus | Ask the security team for a real-time scan exclusion on `D:\ai-engine\state\` |
| No `.env` files | None in the install folder or any folder above it |

Create a local service account, if you do not use a gMSA:

```powershell
$password = Read-Host 'Password for svc-ai-engine' -AsSecureString
New-LocalUser -Name 'svc-ai-engine' -Password $password -PasswordNeverExpires -AccountNeverExpires
```

The install gives it the "Log on as a service" right. If Group Policy controls that right,
add the account there.

## 2. Get the release

CI builds the release: workflow `service-ci`, job `windows-release` (on pushes to `dev` and
`main`, or started by hand). The artifact is `ai-engine-windows-release`, holding
`ai-engine-<version>-win-amd64.zip` (about 615 MB). GitHub keeps it for **14 days**.

```powershell
gh run download <run-id> -n ai-engine-windows-release
Get-FileHash .\ai-engine-<version>-win-amd64.zip -Algorithm SHA256
```

A browser download wraps the artifact in one extra zip: unpack that outer zip only. After
copying to the server, run `Get-FileHash` again and compare.

**Keep every release zip you deploy.** You need the current one to change settings or renew
the certificate. The kit holds no secrets.

Unpack a copy to get the scripts, outside the install folder:

```powershell
Expand-Archive C:\kit\ai-engine-<version>-win-amd64.zip C:\kit\<version>
Set-ExecutionPolicy -Scope Process Bypass
cd C:\kit\<version>\deploy\scripts
```

## 3. First deployment

**1. Create the locked folder.** Only Administrators and SYSTEM can read it.

```powershell
.\Deploy-AiEngine.ps1 -Prepare -Root D:\ai-engine
```

If `D:\ai-engine` already exists with other content, the script refuses it. Check what is
there, then delete it or choose another folder.

**2. Write `host.toml`.**

```powershell
Copy-Item ..\host.example.toml D:\ai-engine\services\host.toml
notepad D:\ai-engine\services\host.toml
```

Replace every `__REPLACE_ME__` (delete the line where the example says you may). See
[host.toml reference](#hosttoml-reference) and [Secrets](#secrets).

**3. Deploy.**

```powershell
.\Deploy-AiEngine.ps1 -Zip C:\kit\ai-engine-<version>-win-amd64.zip -HostConfig D:\ai-engine\services\host.toml
```

It checks the machine and every file in the zip, installs, picks the port, makes the
certificate, opens the firewall, starts the service, waits for `/ready`, then runs an offline
self-test (about 90 seconds, limit 5 minutes) and a signed probe. The self-test calls no
paid provider.

It ends with a summary and exit code `0`. On failure it prints `Deploy failed: …` and exits
`1`. Fix the cause and run the same command again; it is safe to repeat.

**Port:** the previous one if still free, else 9443, else the lowest free port up to 9543.

**4. Check.**

```powershell
D:\ai-engine\current\deploy\scripts\Get-AiEngineStatus.ps1 -Root D:\ai-engine
```

Expected: `service Running, ready True` and `No alerts.`

### `host.toml` reference

Use `'single quotes'` for paths and account names. A value may not contain `%NAME%` of an
existing environment variable. Unknown keys are refused.

| Key | Default | Meaning |
|---|---|---|
| `root` | required | Install folder, for example `'D:\ai-engine'`. Not a drive root |
| `workers` | 4 | Jobs run at once (1-16) |
| `max_queued` | 100 | Waiting jobs before the Backend gets `429` (1-10000) |
| `service_account` | required | `'DOMAIN\svc-ai-engine$'` (gMSA) or `'.\svc-ai-engine'`. No built-in accounts |
| `account_password` | required for a local or ordinary domain user | Delete the line for a gMSA |
| `[tls] names` | this host's name and FQDN | DNS names the Backend uses. **Set this**: the first one goes in the URL. `localhost` is always added |
| `[tls] ips` | none | IP addresses the Backend uses. `127.0.0.1` is always added |
| `[firewall] allow` | required | Backend addresses or networks, such as `["10.1.2.0/24"]`. `["Any"]` opens the port to everyone and must be alone |

`[env]`, ordinary settings:

| Key | Meaning |
|---|---|
| `ENVIRONMENT` | `"production"`: the engine refuses to start with unsafe settings |
| `BACKEND_BASE_URL` | Where callbacks go. Not `localhost` in production |
| `SOURCE_URL_ALLOWED_HOSTS` | Storage hosts the file URLs may point to, comma-separated. Required in production |
| `OCR_ENGINE` | `auto` or `gemini` |
| `TTS_ENGINE` | `gemini` (paid) or `synthetic` (silent test audio) |
| `PROVIDER_CALL_BUDGETS` | Spend limit, `provider=calls/seconds`. Required in production with a paid engine |
| `JOB_DEADLINE_SECONDS` | Longest a job may run (7200). Change only with the Backend team |
| `STATELESS_RETRY_AFTER_SECONDS` | Retry delay sent with `429`/`503` (30) |
| `STATELESS_RETAIN_SECONDS` | How long a finished job is remembered (86400) |
| `STATELESS_MAX_RETAINED_JOBS` | Most finished jobs remembered (50000) |
| `HTTPS_PROXY`, `NO_PROXY` | Outbound proxy. Put `localhost,127.0.0.1` in `NO_PROXY` |
| `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE` | Only if the network inspects TLS: the inspecting root CA as a PEM file. Set both |

The script sets the role, port, folders, TLS files and worker settings itself, and refuses
them in `[env]` or `[secrets]`.

### Secrets

Type them into `D:\ai-engine\services\host.toml` on the server. Get them from whoever holds
them, over a secure channel. **Never** send them by chat or email, put them in the release
zip or a repository, or copy the development `.env`.

| `[secrets]` key | Notes |
|---|---|
| `BACKEND_TO_AI_SECRET` | Shared with the Backend. Signs what they send |
| `AI_TO_BACKEND_SECRET` | Shared with the Backend. Signs what we send. Must differ from the first |
| `GEMINI_API_KEY` | For OCR and paid TTS |
| `LIGHTON_API_KEY` | Only for the verified tier; otherwise delete the line |

`account_password` is also a secret. A proxy URL with a password goes in `[secrets]`. Names
ending `_SECRET`, `_KEY`, `_TOKEN` or `_PASSWORD` are refused in `[env]`.

The secrets are also stored in `D:\ai-engine\services\ai-engine\ai-engine.xml`. Do not copy
or share that file. If anyone else could read either file, rotate every secret.

To rotate or change any setting, edit `services\host.toml` and run step 3 again with the
installed release's zip. It restarts the engine. Agree HMAC secret changes with the Backend
team first.

## 4. Hand over to the Backend team

The values are in `D:\ai-engine\services\deploy-summary.json` (no secrets in it):

| Send | Field |
|---|---|
| URL, `https://<host>:<port>/api/` | `url` |
| The certificate file `D:\ai-engine\services\tls\ai-engine.cer` | `certificate_file` |
| SHA-256 fingerprint | `certificate_sha256` |
| Expiry date | `certificate_expires` |
| The [stateless addendum](v2-stateless-addendum.md) | |

The Backend must **trust the `.cer`** or **pin its SHA-256 fingerprint**, and keep
certificate verification on. They must use a host name from `certificate_names`.

Never send `key.pem`. To check a `.cer` against the fingerprint (same digits, no colons):
`certutil -hashfile D:\ai-engine\services\tls\ai-engine.cer SHA256`.

Then ask them to send a test request from their network. To test only the network path, run
on their side:

```powershell
Test-NetConnection <host> -Port <port>
```

`/ready` and `/metrics` answer only on the engine server itself.

## 5. Update

```powershell
Expand-Archive C:\kit\ai-engine-<new>-win-amd64.zip C:\kit\<new>
cd C:\kit\<new>\deploy\scripts
.\Deploy-AiEngine.ps1 -Zip C:\kit\ai-engine-<new>-win-amd64.zip -HostConfig D:\ai-engine\services\host.toml
```

- Announce it to the Backend: the engine stops, so expect `503`, refused connections or
  `ENGINE_RESTARTING` failures for a few minutes.
- A damaged or changed zip is refused before the running engine is touched.
- The port and certificate stay. If the old port has been taken, the script warns you: tell
  the Backend the new URL.
- If any later step fails, the previous release is started again on the same port and the
  script exits `1`. Check with `Get-AiEngineStatus.ps1`. It uses the `host.toml` you passed,
  so undo a bad setting yourself.
- Within 30 days of expiry, or after changing `[tls]`, a deploy makes a **new certificate**.
  Send it to the Backend.

## 6. Roll back

```powershell
D:\ai-engine\current\deploy\scripts\Deploy-AiEngine.ps1 -Rollback -Root D:\ai-engine
```

It switches to `previous_version` from `deploy-summary.json`, with the same port,
certificate and `host.toml`. It waits for `/ready` but runs no self-test or probe. Running it
again switches forward again. A first installation has nothing to roll back to.

## 7. Certificate renewal

The certificate lasts **2 years**. Event **1010** warns 30 days before it expires. Plan the
change with the Backend team, then run the deploy with the **installed** release's zip:

```powershell
.\Deploy-AiEngine.ps1 -Zip C:\kit\ai-engine-<version>-win-amd64.zip -HostConfig D:\ai-engine\services\host.toml -RenewCertificate
```

The new certificate is used immediately. Send the new `.cer` and fingerprint at once, or the
Backend cannot connect. If they can trust two certificates, they keep the old entry until
the change is done. If this run fails, compare the `.cer` fingerprint with the summary: the
certificate may already be new.

## 8. Start, stop, status, reboots

From `D:\ai-engine\current\deploy\scripts`:

| Task | Command |
|---|---|
| Stop (with drain) | `.\Stop-AiEngine.ps1 -Root D:\ai-engine` |
| Start | `.\Start-AiEngine.ps1 -Root D:\ai-engine` |
| Status | `.\Get-AiEngineStatus.ps1 -Root D:\ai-engine` |

**Stop** takes up to about 3 minutes (the script waits 195 seconds). Running jobs get up to
120 seconds to finish, then callbacks up to 30 seconds. New jobs get `503`; unfinished ones
are reported `ENGINE_RESTARTING` and the Backend resubmits them. The script says whether the
log shows `stateless.drained`.

**Start** waits up to 60 seconds for `/ready`.

**Before every planned reboot or Windows Update, run `Stop-AiEngine.ps1`.** During an OS
shutdown Windows gives the service only seconds, so the Backend sees a crash. The service
starts again by itself after boot (delayed start). After a failure Windows restarts it after
10 seconds, up to three times per hour.

**After a crash**, jobs in progress or queued are lost and their history answers `404`. The
Backend's watchdog resubmits them; paid OCR or speech work is repeated. You only need to make
sure the service is running.

## 9. Uninstall

Run from the unpacked kit folder, not from inside the install folder:

```powershell
C:\kit\<version>\deploy\scripts\Uninstall-AiEngine.ps1 -Root D:\ai-engine
```

It drains and deletes the service, then removes the `AI Engine` firewall group, the status
task, the Event Log source and the whole install folder. The service account stays.
`-KeepData` keeps the folder, **including the secrets** in `services\`.

## 10. Logs and monitoring

| What | Where |
|---|---|
| Engine log (one JSON object per line) | `D:\ai-engine\logs\ai-engine\ai-engine.out.log` |
| Errors and service wrapper | `ai-engine.err.log`, `ai-engine.wrapper.log`, same folder |
| Self-test report | `D:\ai-engine\logs\ai-engine\selftest-<version>.json` |
| Alerts | Windows **Application** log, source `AiEngine` |

<!-- VERIFY: the three WinSW log file names are WinSW 2.12 defaults, not set by repo code;
confirm on the CI smoke test or a real server. -->

Logs roll at 10 MB and 8 old files are kept. `job_id` is the Backend's job ID: search for it
to follow one job.

The scheduled task `AiEngine-Status` checks every 5 minutes and repeats an event while the
problem lasts. Forward these to your monitoring tool:

| Event ID | Level | Condition | First action |
|---|---|---|---|
| 1001 | Error | Service not running | Read the logs, then `Start-AiEngine.ps1` |
| 1002 | Error | `/ready` not `200` | See [Troubleshooting](#11-troubleshooting) |
| 1003 | Error | Callbacks pending on two checks in a row | Check the Backend is reachable |
| 1004 | Error | Callbacks parked (the Backend did not take them) | Tell the Backend team; see the log |
| 1005 | Error | Pages were force-failed | Search the log for `page.force_failed` |
| 1006 | Warning | A provider spend budget ran out | Review `PROVIDER_CALL_BUDGETS` |
| 1007 | Warning | Queue full, jobs refused | See capacity below |
| 1008 | Warning | Under 10 GB free, or the engine uses over 60% of RAM | Free disk; lower `workers` |
| 1009 | Error | Callbacks lost at exit (`stateless.undelivered` or `stateless.forced_exit`) | Send any job IDs on the log line to the Backend |
| 1010 | Warning | Certificate expires within 30 days | [Renew](#7-certificate-renewal) |

A manual `Get-AiEngineStatus.ps1` run also resets the "since the last check" comparison, so
note what it shows. Add `-Alert` to write its findings to the Event Log.

For Prometheus, have a local agent scrape `https://127.0.0.1:<port>/metrics`, trusting
`D:\ai-engine\services\tls\cert.pem`.

**Capacity:** for frequent `429`s (Event 1007), check CPU and memory first. Raise `workers`
if there is headroom, or `max_queued` to absorb short peaks, then deploy again. A longer
queue means longer waits and more jobs lost in a crash.

## 11. Troubleshooting

Check readiness on the server:

```powershell
$root = 'D:\ai-engine'
$port = (Get-Content "$root\services\ports.json" -Raw | ConvertFrom-Json).port
& "$root\current\venv\Scripts\python.exe" -I "$root\current\deploy\status.py" `
  --url "https://127.0.0.1:$port" --ca-file "$root\services\tls\cert.pem" --wait-ready 10
Get-Content "$root\logs\ai-engine\ai-engine.err.log" -Tail 50
```

| Symptom | Cause and fix |
|---|---|
| Port in use; the engine moved from 9443 | Another program holds or reserved it. The script picks another by itself: give the Backend the new URL. See owners with `Get-NetTCPConnection -State Listen -LocalPort 9443` |
| `no free TCP port in 9443-9543` | Free one. See reservations with `netsh int ipv4 show excludedportrange protocol=tcp` and `netsh http show urlacl` |
| Backend says the certificate is not trusted or the name does not match | They need the current `ai-engine.cer` or fingerprint, and a host name in `certificate_names`. To add a name, set `[tls] names`, deploy again, send the new `.cer` |
| Backend cannot connect (timeout) | Check `[firewall] allow` holds the address they really connect from (NAT, proxy), then deploy again. `Get-NetFirewallRule -Group 'AI Engine'`. Check network firewalls too |
| `401` in the deploy's signed probe | `BACKEND_TO_AI_SECRET` the service runs with is not the one in `host.toml`, or the clock moved. Run `w32tm /resync`, then deploy again |
| `401` on the Backend's calls | The two sides' secrets differ, or a clock is more than 5 minutes off. Run `w32tm /resync` on both |
| `/ready` not `200`, or the service stops at once | The engine did not start. Read `ai-engine.err.log` and `ai-engine.out.log`; match the rows below |
| `ENVIRONMENT=production refuses to start with unsafe settings` | The message lists the settings. Fix them in `host.toml` and deploy again |
| `refusing to start: …\.env exists` | Delete that `.env` file |
| `UnsafeWipeError` | `state\scratch` or `backend-v2` under the root is a link or has the wrong owner. Do not delete what a link points to. Remove the link and deploy again |
| `PermissionError [WinError 32]` | Antivirus or the indexer holds a file. Check the scan exclusion |
| First audio job fails with a Hugging Face error | The `models` folder is damaged. Deploy the same zip again; it checks and unpacks it |
| `msvcp140.dll is missing` | Install the Visual C++ 2015-2022 x64 redistributable |
| `The clock is not synchronised` | Configure NTP with `w32tm`, then check `w32tm /query /source` |
| `… can be read by …` (host.toml) | Keep it in `services\`. If others could read it, rotate every secret |
| `These processes run as the service account…` | Stop the listed processes, then deploy again |
| `… already exists, is not empty and was not locked` | The folder may hold planted files. Check it, delete it, run `-Prepare` again |
| `Hash mismatch in the zip` | Copy the release zip again and compare `Get-FileHash` |
| `holds a different build with the same version` | Use a zip built under a new version |
