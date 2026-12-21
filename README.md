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

The installer asks you to set a dashboard password (15 to 128 characters).
Change it later with `sudo snd-reset-password`. Then open the HTTPS address
the installer prints and sign in. The installer sets up Caddy and, when UFW is
active, its HTTPS rule. Do not open the internal backend port yourself.

Give the server a stable address (a DHCP reservation in your router, or a
static IP). If the address changes, run the installer again; the local
certificate is kept, so browsers that trust it need nothing new.

Optional installer arguments:

- `--https-host HOST`: use a DNS name that resolves to the server, or a private IPv4 address assigned to it.
- `--https-port N`: use an external HTTPS port other than 443. Without it, the installer uses 443, or picks a free port if 443 is taken.
- `--port N`: override the internal backend port, which is normally selected automatically.

File ownership, update rollback, the service sandbox, and port handling are
described in [How it works](docs/how-it-works.md#install-and-update).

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

This proves the tarball was packaged by the published GitHub Actions pipeline from this public source, not on a personal machine.

## Updating

Download the new release tarball, extract it, and re-run the installer:
```bash
tar -xzf simple-network-dashboard-vX.Y.Z.tar.gz
cd simple-network-dashboard-vX.Y.Z
sudo bash install.sh
```
Your data, password, internal port, and local certificate are kept. If you
use a custom HTTPS host or port, pass those options again.

**Help > Check for updates** checks for a newer release. When one is out,
**Update available** appears in the header with a **How to update** link.

## Using it
1. Sign in with the dashboard password. Check **Remember this browser** to stay
   signed in on that browser for 30 days; otherwise the session lasts 24 hours.
2. Click **Add Device** and fill in **Name**, **Host**, and **SSH Username**.
   Under **Stats sources**, tick **Node Exporter** (port 9100 by default),
   **SNMP** (port 161 by default), or both. For SNMP, enter the username and
   password and choose the **Authentication Protocol** the device uses; it
   must match. Untick **Use the same password for encryption** if the device
   has a separate encryption password. Click **Save & Close**.
3. Stats appear automatically: CPU, RAM, disk, temperature, and network rates.
4. To manage a device via SSH, enter the password for that device and click **Connect**.
5. To run a one-off command, type it in the **Custom command** box on the
   device card. **Enter** runs it. **Shift+Enter** adds a line, so you can
   type or paste a multiline script, and its line breaks and indentation are
   kept. Tick **sudo** to run the whole command as root, using your SSH
   password. **Stop** sends Ctrl+C, then closes the connection if the command
   keeps going; a command that ignores both can keep running on the device,
   and the console says so. More detail is in
   [How it works](docs/how-it-works.md#custom-commands).
6. Use the **Command Library** to save and reuse commands per device. All
   devices and saved commands together are limited to 1 MB.
7. **File > Restart Dashboard…** restarts the service. Every SSH session on
   every browser disconnects; the page reconnects and you stay signed in.
8. Choose **File > Log Off…** to end your session on that browser. This
   disconnects your SSH sessions and clears the console, so use **Export**
   first to keep its output.

## Backup and restore

Choose **File > Backup & Restore…**. The window has a **Backup** tab and a
**Restore** tab.

- **Download backup** saves `snd-backup-YYYY-MM-DD.json` with every device,
  its saved commands, and the dashboard settings. It never holds the dashboard
  password, SNMP logins, or approved SSH host keys, so after restoring onto a
  new server, re-enter each SNMP login and approve each SSH key on first
  connect.
- The file holds device hostnames, usernames, and command text, so keep it
  private. Only restore a backup you made yourself: its saved commands can run
  with sudo.
- On the **Restore** tab, **Choose backup file…** checks the file and shows
  what it holds. **Restore…** asks you to confirm, then replaces all devices,
  saved commands, and settings, and the dashboard restarts on its own.
- SNMP logins are kept only for devices that match the backup (same device,
  host, and port) and have SNMP turned on in it. Your password and approved
  SSH host keys stay as they are.
- If a restore fails or is cut off, the dashboard puts the previous data back.
  More detail is in [How it works](docs/how-it-works.md#backup-and-restore).

## SNMP logins and polling

- The device must be online when you add or re-enter its SNMP login, because
  the dashboard checks it before saving.
- Changing **Host** or **SNMP Port** requires entering the login again if SNMP
  stays on. Turning SNMP off and saving removes the saved login.
- If the device's SNMP identity (engine ID) changes, for example after a
  Net-SNMP reinstall, the dashboard asks you to "re-enter the SNMP passwords".
  With Net-SNMP, recreate the user on the device first. Then edit the device,
  tick **Change SNMP login**, and enter the login again.
- Each device's stats panel has **Node Exporter** and **SNMP** tabs. While
  selected, Node Exporter polls about every 2 seconds and SNMP about every 10.
  How logins are stored is in [How it works](docs/how-it-works.md#snmp-logins).

## Uninstall

Run the uninstaller from the extracted release folder or from an installed system:
```bash
sudo bash uninstall.sh
# or, on an installed system:
sudo bash /opt/simple-network-dashboard/uninstall.sh
```

Before removing data, the uninstaller offers to back up `devices.json` and
`known_hosts`. SNMP logins are not backed up. To move devices, saved commands,
and settings to another server, use **File > Backup & Restore…** first.

It removes the dashboard service, files, private data, logs, and its own Caddy
configuration and UFW rules. Shared Caddy configuration and the local
certificate authority are kept. Pass `--yes` to run without questions. If the
dashboard installed Caddy, the uninstaller asks whether to remove it too (with
`--yes`, add `--remove-caddy`); it is kept if anything else still uses it.
Removing Caddy also deletes `/etc/caddy` and the certificates in
`/var/lib/caddy`.

If the uninstaller stops with an error, follow the steps it prints and run it
again. See [How it works](docs/how-it-works.md#uninstall) for those cases.

## Security and privacy
- The dashboard is protected by a single password stored only as an Argon2id
  hash. Traffic is encrypted with the locally issued HTTPS certificate.
  Sign-in sets a browser cookie that only that browser can use; repeated
  failed logins are slowed down automatically.
- SSH passwords are never written to disk. They are held in server memory only while a session is active and wiped immediately on disconnect.
- SNMP passwords are not saved, only keys derived from them that work with that one device, readable only by the service account and root.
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
