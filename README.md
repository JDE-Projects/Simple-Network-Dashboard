# Simple Network Dashboard
A self-hosted web dashboard for monitoring and managing home lab devices over a private local network.
Built by [JDE-Projects](https://jde-projects.com), home of the Simple X Tools suite.

If you enjoyed this project and would like to buy me a coffee, check out my [Ko-fi](https://ko-fi.com/jdeprojects).

## Preview
<p align="center">
  <img src="screenshots/network-dashboard-light-dark.png" width="900" alt="Simple Network Dashboard in dark and light themes">
  <br><em>Dark and light themes</em>
</p>

## Highlights
- Live device stats for CPU, RAM, disk, temperature, and network activity
- SNMPv3 is a second source of device stats alongside Node Exporter. Use either or both.
- SSH management per device: run saved commands or one-off custom commands in a live terminal you can type into, so prompts, `nano`, `less`, and `top` work
- Per-device command library with optional sudo and optional confirm prompts
- SSH passwords are never saved: held in server memory only while connected, wiped immediately on disconnect
- Local HTTPS out of the box: Caddy terminates the connection and proxies to the dashboard
- A single password protects the dashboard, with an optional "remember this browser" setting at sign-in

## Deploy

**Prerequisites for each device you want to monitor:** Set up Node Exporter,
SNMPv3, or both; see [Device setup](docs/device-setup.md). For SSH only, you
can leave both off.

**On the server that will host the dashboard (requires Python 3.11+):**

1. Download the latest release tarball (`simple-network-dashboard-vX.Y.Z.tar.gz`) from the [Releases](https://github.com/JDE-Projects/Simple-Network-Dashboard/releases) page.
2. Optionally [verify the download](#verify-this-download-optional).
3. Extract and install:
```bash
tar -xzf simple-network-dashboard-vX.Y.Z.tar.gz
cd simple-network-dashboard-vX.Y.Z
sudo bash install.sh
```

During install you will be asked to set a dashboard password (15 to 128
characters). This is the only credential the dashboard checks; it is stored
only as a salted Argon2id hash, never in plain text. Change it later with
`sudo snd-reset-password`.
The password reset command refuses to run if application files are owned by
or writable by anyone other than root. Run the latest installer if it reports
unsafe application files.

Application files in `/opt/simple-network-dashboard`,
including the Python environment, are root-owned and read-only to the `snd`
service account. An update replaces the whole application folder from the
release, lists files that are not part of the release, and deletes them with
the saved copy after success. If an update fails, the installer automatically
puts the previous version back. Running the installer again puts back the
previous version after an interrupted update. The installer does not add
your user to the `snd` group.
If an older installer added you to that group, you can remove your membership
with `sudo gpasswd -d "$USER" snd`.

The service runs in a systemd sandbox: it can write only its data and log
folders and gets no extra system rights. Check it with
`systemd-analyze security simple-network-dashboard`.

Open the HTTPS address printed by the installer and sign in with that
password. The installer configures Caddy and, when UFW is active, its HTTPS
rule automatically. Do not open the internal backend port manually.

The dashboard is reached at the server's own network address, so give the
server a stable address: set a DHCP reservation for it in your router, or
assign it a static IP. If the address does change, re-run the installer to
point the dashboard at the new address; the local certificate is preserved,
so there is nothing to reinstall in your browser.

If the HTTPS port you chose is already used by something other than this
dashboard's own Caddy setup, the installer automatically picks a free port
instead, without stopping or asking. It also checks whether port 80 is already
in use. Caddy normally wants port 80 for redirecting plain HTTP requests to
HTTPS, so when something else already holds that port, the installer
configures Caddy to leave port 80 alone rather than letting the install fail.

Optional installer arguments:

- `--https-host HOST`: use a DNS name that resolves to the server, or a private IPv4 address assigned to it.
- `--https-port N`: use an external HTTPS port other than 443.
- `--port N`: override the internal backend port, which is normally selected automatically.

### Trust the local certificate on Windows

Open the certificate-setup address printed by the installer and download
`caddy-root-ca.crt`. Before trusting it, compare the installer's SHA-256 value
with:

```powershell
Get-FileHash -Path "$env:USERPROFILE\Downloads\caddy-root-ca.crt" -Algorithm SHA256
```

Only after the values match, import it for the current Windows user:

```powershell
Import-Certificate -FilePath "$env:USERPROFILE\Downloads\caddy-root-ca.crt" -CertStoreLocation Cert:\CurrentUser\Root
```

Uninstalling the dashboard does not remove a certificate imported into Windows.

### Verify this download (optional)

Check the SHA-256 checksum:
```bash
sha256sum -c simple-network-dashboard-vX.Y.Z.tar.gz.sha256
```

Check the build attestation (requires the [GitHub CLI](https://cli.github.com/)):
```
gh attestation verify simple-network-dashboard-vX.Y.Z.tar.gz --repo JDE-Projects/Simple-Network-Dashboard --signer-repo JDE-Projects/Build-Tools
```

This proves the tarball was packaged by the published GitHub Actions pipeline from this public source, not on a personal machine. The `--signer-repo` flag is required because the workflow lives in a separate repository.

## Updating

Download the new release tarball, extract it, and re-run the installer:
```bash
tar -xzf simple-network-dashboard-vX.Y.Z.tar.gz
cd simple-network-dashboard-vX.Y.Z
sudo bash install.sh
```
The installer preserves dashboard data, your dashboard password, the internal
backend port, and the local certificate authority. If you use a custom HTTPS
host or port, pass those options again when updating; the default HTTPS port
is 443.

Open **Help > Check for updates** to check for a newer release. If one is available,
**Update available** appears in the header and opens the result with a **How to update** link.

## Using it
1. Sign in with the dashboard password. Check **Remember this browser** to stay
   signed in on that browser for 30 days; otherwise the session lasts 24 hours.
2. Click **Add Device** and fill in **Name**, **Host**, and **SSH Username**.
   Under **Stats sources**, tick **Node Exporter** and set **Node Exporter Port**
   (default 9100) if needed. Tick **SNMP** to show **SNMP Port** (default 161), **SNMP Username**,
   **Authentication Protocol**, and **SNMP Password**. **Authentication Protocol**
   starts on **Select a protocol** and must match the device. Save stays off
   until one is chosen. **Use the same password for encryption** is ticked by default. Untick it to enter a separate **Encryption
   Password**. Click **Save & Close**.
3. Stats appear automatically: CPU, RAM, disk, temperature, and network rates.
4. To manage a device via SSH, enter the password for that device and click **Connect**.
5. To run a one-off command, type it in the **Custom command** box on the
   device card. **Enter** runs it. **Shift+Enter** adds a line, so you can
   type or paste a multiline script, and its line breaks and indentation are
   kept.
   - A single-line command runs in the SSH account's own shell. A multiline
     script runs through bash. As in a terminal, a failing line does not stop
     the script, and the exit code shown is the last line's. Put `set -e` on
     the first line to stop at the first error.
   - Tick **sudo** to run the whole command as root, using your SSH password.
     If the password is refused, nothing runs. With **sudo** ticked, `~` and
     `$USER` mean root's home folder and name, including in a command you
     typed starting with `sudo`.
   - With **sudo** unticked, a `sudo` you type works as in a terminal. Where
     the device asks no sudo password (the usual Raspberry Pi OS setup), it
     just runs. Otherwise sudo asks for the password in the live terminal;
     type it there. What you type at that prompt is hidden on screen and is
     not written to the console export or the debug log.
   - **Stop** sends Ctrl+C. If the command has not ended a few seconds
     later, or you click **Stop** again, the dashboard closes the
     connection. A command that ignores this can keep running on the
     device, and the console says so. Check the device directly if that
     matters.
   - In the console, a command shows as **Custom Command** until you click
     to reveal it. A multiline one adds its line count, for example
     **Custom Command (12 lines)**.
6. Use the **Command Library** to save and reuse commands per device. A
   multiline command shows its first line and its line count. All
   devices and saved commands together are limited to 1 MB; a save that would
   go past it is refused with a message. If the service log reports the saved
   configuration is over the limit, remove saved commands or devices until it
   is back under.
7. Choose **File > Restart Dashboard…** and confirm to restart the dashboard
   service. This disconnects every SSH session on every browser. The page
   reconnects on its own, and you stay signed in.
8. Choose **File > Log Off…** and confirm to end your session on that browser.
   Logging off disconnects your SSH sessions and clears the console output
   on screen. Use **Export** first to keep it. The current tab returns to
   sign-in, and the browser's other dashboard tabs stop receiving updates within
   about ten seconds.

## Backup and restore

Choose **File > Backup & Restore…**. The window has a **Backup** tab and a
**Restore** tab.

- **Download backup** saves one file, `snd-backup-YYYY-MM-DD.json`, holding
  every device, its saved commands, and the dashboard settings.
- A backup never holds the dashboard password, SNMP logins, or approved SSH
  host keys. After restoring onto a new server, re-enter each device's SNMP
  login and approve each device's SSH key when you first connect.
- The backup file holds device hostnames, usernames, and command text. Keep it
  private. Only restore a backup you made yourself: its saved commands can run
  with sudo.
- On the **Restore** tab, **Choose backup file…** checks the file and shows how
  many devices and saved commands it holds, the date it was made, and the
  dashboard version that made it. A file that fails any check is refused as a
  whole with the reason, and nothing changes. A backup made by a newer
  dashboard version is refused.
- Older configurations that exceed the current size, device count, saved
  command count, or text length limits can be downloaded and restored in full.
  Both the Backup and Restore tabs show a warning when these limits are
  exceeded. A backup file over 2 MB cannot be restored by the dashboard.
  The download warning asks you to remove saved commands or devices and
  download a new backup if the file is too large to restore.
- **Restore…** asks you to confirm, then replaces all devices, saved commands,
  and settings. SNMP logins are kept only for devices that match the backup
  (same device, host, and port) and have SNMP turned on in it. The others are
  deleted. Your password and approved SSH host keys stay as they are.
- The dashboard then restarts on its own, closing every open SSH session, and
  the page reconnects. Running without the system service (a local test run),
  it asks you to restart it by hand, and changes cannot be saved until you do.
- Before writing, the dashboard copies the previous `devices.json`,
  `devices.json.bak`, and `settings.json` into the `pre-restore` folder in
  `/var/lib/simple-network-dashboard`. Each restore replaces that copy. The
  previous SNMP logins are not copied there: the dashboard keeps them in its
  private restore record only until the restore finishes or is undone. If a
  restore fails, the dashboard puts the previous data back and shows an
  error. If the dashboard stops partway through a restore, it puts the
  previous data back the next time it starts and says so in its log.

## SNMP logins and polling

- The device must be online when you add or re-enter its SNMP login. The
  dashboard checks the login before saving anything. A failed check saves nothing.
- Changing **Host** or **SNMP Port** requires entering the login again if SNMP
  stays on. Turning SNMP off and saving removes the saved login. The dashboard
  warns you if it cannot remove it.
- The dashboard derives keys from the passwords that work only with that
  device's SNMP identity. It saves those keys in `snmp-credentials.json` in
  `/var/lib/simple-network-dashboard`, readable only by the dashboard's service
  account and root (the Linux administrator). It discards the passwords after
  the check.
- If the dashboard can't read or save its SNMP login file, it shows an error.
  It checks the file again when needed, so after the disk recovers you can retry
  without restarting the dashboard.
- The engine ID is the device's SNMP identity. If it changes, for example
  after a reset or reinstall of Net-SNMP, the dashboard asks you to "re-enter
  the SNMP passwords". With Net-SNMP, first recreate the user on the device
  because the user is tied to the old engine ID. Then edit the device in the
  dashboard, tick **Change SNMP login**, and enter the login again.
- Each device's stats panel has **Node Exporter** and **SNMP** tabs. A tab
  for a source that's off explains how to turn it on. While selected, Node
  Exporter polls about every 2 seconds and SNMP about every 10 seconds.

## Uninstall

Run the uninstaller from the extracted release folder or from an installed system:
```bash
sudo bash uninstall.sh
# or, on an installed system:
sudo bash /opt/simple-network-dashboard/uninstall.sh
```

Before removing data, the uninstaller offers to back up only `devices.json` and
`known_hosts`. The SNMP login file is removed with the private data. After
restoring a backed-up `devices.json`, devices with SNMP turned on show
"No SNMP login saved." until you enter the login again.

The uninstaller removes the dashboard service, files, private data, logs,
owned Caddy configuration, and owned UFW rules. Shared Caddy configuration and
its local certificate authority are preserved. Pass `--yes` for a
non-interactive backup and uninstall.

The installer and uninstaller wait up to 5 minutes when another package
manager, such as Ubuntu's daily automatic update, is busy. If the uninstaller
still cannot remove a Caddy the dashboard installed, it keeps the `snd`
account and its installation record, says so, and exits with an error. If Caddy
is only partly removed, the account and record are kept until you finish the
removal by running the uninstaller again with `--remove-caddy`. If the partly
removed Caddy cannot be checked safely, the uninstaller tells you to run
`sudo apt-get purge caddy` by hand, then run
`sudo bash uninstall.sh --yes --remove-caddy`.

If Caddy is not running as a service the uninstaller can check (for example,
its program was removed by hand while the dashboard was still installed), the
uninstaller stops before the backup and removes nothing. It suggests
reinstalling Caddy and starting it, then running the uninstaller again. When
the dashboard installed that Caddy, it also offers a full purge, followed by
`sudo bash uninstall.sh --yes --remove-caddy`. A purge deletes `/etc/caddy`,
including any other sites, and the certificates in `/var/lib/caddy`.

## Security and privacy
- The dashboard is protected by a single password stored only as an Argon2id
  hash. Traffic is encrypted with the locally issued HTTPS certificate.
  Sign-in sets a browser cookie that only that browser can use; repeated
  failed logins are slowed down automatically.
- SSH passwords are never written to disk. They are held in server memory only while a session is active and wiped immediately on disconnect.
- The SNMP login file keeps device-locked keys derived from the passwords. Only the dashboard's service account and root can read `snmp-credentials.json` in the private data folder.
- `devices.json` contains no credentials, but it maps internal hosts and usernames. Treat it as sensitive and do not share it publicly.
- The dashboard is intended for use on a private, trusted LAN only. Do not expose or port-forward it to the internet, even with the password in place.
- **Network use.** The dashboard contacts only the devices you add. It uses SSH when you connect, and polls Node Exporter over HTTP or SNMPv3 over UDP only when that source is turned on for the device. When you choose **Help > Check for updates**, it sends a version request to GitHub. The dashboard also sends that version request once at startup and once a day while **Settings > Automatic update check** is on (the default), and stops checking automatically after it finds an update. It collects and sends no personal data, usage data, or analytics.
- **Privacy policy.** The full privacy policy for this app and the other JDE-Projects tools is at https://jde-projects.com/privacy.

## A note on how this was built
This project was built with AI assistance. The design decisions, feature direction, and real-world testing were directed by me. The code was written and revised with an AI assistant against that direction. Treat it like any community tool: review and test it before relying on it.

## License
Released under the [PolyForm Noncommercial License 1.0.0](LICENSE).
Personal and noncommercial use, modification, and redistribution are
permitted; commercial use is not. See [THIRD-PARTY-LICENSES.txt](THIRD-PARTY-LICENSES.txt)
for notices on bundled dependencies.

For commercial licensing, see the [JDE-Projects support page](https://jde-projects.com/support/#commercial-licensing).
