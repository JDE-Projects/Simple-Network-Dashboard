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
[SNMPv3](#snmp), or both. For SSH only, you can leave both off.

To install Node Exporter on Ubuntu or Raspberry Pi OS:
```bash
sudo apt install prometheus-node-exporter
```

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
   **Authentication Protocol**, and **SNMP Password**. **Use the same password for
   encryption** is ticked by default. Untick it to enter a separate **Encryption
   Password**. Click **Save & Close**.
3. Stats appear automatically: CPU, RAM, disk, temperature, and network rates.
4. To manage a device via SSH, enter the password for that device and click **Connect**.
5. Use the **Command Library** to save and reuse commands per device. All
   devices and saved commands together are limited to 1 MB; a save that would
   go past it is refused with a message. If the service log reports the saved
   configuration is over the limit, remove saved commands or devices until it
   is back under.
6. Choose **File > Restart Dashboard…** and confirm to restart the dashboard
   service. This disconnects every SSH session on every browser. The page
   reconnects on its own, and you stay signed in.
7. Choose **File > Log Off…** and confirm to end your session on that browser.
   Logging off disconnects your SSH sessions and clears the console output
   on screen. Use **Export** first to keep it. The current tab returns to
   sign-in, and the browser's other dashboard tabs stop receiving updates within
   about ten seconds.

## SNMP

Simple Network Management Protocol (SNMP) lets the dashboard read stats from a
device without an SSH connection. The dashboard requires SNMPv3 with password
authentication and AES-128 privacy, which encrypts the replies and requests.
It supports SHA (SHA-1), SHA-224, SHA-256, SHA-384, and SHA-512. SHA-256 is
preselected. SNMPv1 and SNMPv2c are unsupported. SNMP uses UDP, a protocol
for sending messages across a network.

### Ubuntu and Raspberry Pi OS

On the device you want to monitor, install and stop the Net-SNMP service (`snmpd`),
then create a read-only user with SHA-256 authentication and AES encryption.
Enter the username and passwords when prompted. The helper can print the
passwords on screen, so run it in a private terminal.

```bash
sudo apt install snmpd
sudo systemctl stop snmpd
sudo net-snmp-create-v3-user -ro -a SHA-256 -x AES
```

In `/etc/snmp/snmpd.conf`, update the generated read-only rule to require
encryption. Replace `YOUR_SNMP_USER` with the username you created. Replace
the existing listen setting with the line below, substituting the device's
actual network IP for `192.0.2.10` so the dashboard can reach it. Allow the
dashboard server to reach UDP port 161 if the device has a firewall.
[Net-SNMP configuration manual](https://manpages.debian.org/bookworm/snmpd/snmpd.conf.5.en.html)

`rouser YOUR_SNMP_USER priv`

`agentaddress udp:192.0.2.10:161`

Restart the service:

```bash
sudo systemctl restart snmpd
```

### Synology NAS

In DiskStation Manager (DSM), the NAS settings interface, open **Control
Panel > Terminal & SNMP** and select the **SNMP** tab.

1. Tick **Enable SNMP service** and **SNMPv3 service**. Leave **SNMPv1,
   SNMPv2c service** unticked.
2. Enter a **Username**, set **Protocol** to **SHA**, and enter a
   **Password**.
3. Tick **Enable SNMP privacy**, set its **Protocol** to **AES**, and enter
   its **Password**.
4. Click **Apply**.

In the dashboard, choose **SHA** as the authentication protocol for this
device. If you used the same password for both, leave **Use the same password
for encryption** ticked.
[Synology DSM SNMP help](https://kb.synology.com/en-ca/DSM/help/DSM/AdminCenter/system_snmp?version=7)

### Logins and polling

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
