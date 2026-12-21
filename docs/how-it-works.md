# How it works

Details behind the steps in the [README](../README.md). You don't need any of
this to install or use the dashboard, but it explains what the installer,
restore, and uninstaller do on your server.

## Install and update

Application files in `/opt/simple-network-dashboard`, including the Python
environment, are root-owned and read-only to the `snd` service account.
`sudo snd-reset-password` refuses to run if application files are owned by or
writable by anyone other than root. Run the latest installer if it reports
unsafe application files.

An update replaces the whole application folder from the release, lists files
that are not part of the release, and deletes them with the saved copy after
success. If an update fails, the installer automatically puts the previous
version back. Running the installer again puts back the previous version after
an interrupted update.

The installer does not add your user to the `snd` group. If an older installer
added you to that group, you can remove your membership with
`sudo gpasswd -d "$USER" snd`.

The service runs in a systemd sandbox: it can write only its data and log
folders and gets no extra system rights. Check it with
`systemd-analyze security simple-network-dashboard`. If either of those
folders, `/var/lib/simple-network-dashboard` or
`/var/log/simple-network-dashboard`, is deleted, the service will not start
until you run the installer again.

Without `--https-port`, an update keeps the HTTPS port from the previous
install while it is still free; otherwise the installer uses 443. If 443 is
already used by something other than this dashboard's own Caddy setup, it
picks a free port instead, without stopping or asking. A port given with `--https-port` is used as given.
The installer also checks whether port 80 is already
in use. Caddy normally wants port 80 for redirecting plain HTTP requests to
HTTPS, so when something else already holds that port, the installer
configures Caddy to leave port 80 alone rather than letting the install fail.

The `--signer-repo` flag in the attestation check is required because the
release workflow lives in a separate repository, JDE-Projects/Build-Tools.

## Custom commands

- A single-line command runs in the SSH account's own shell. A multiline script
  runs through bash. As in a terminal, a failing line does not stop the script,
  and the exit code shown is the last line's. Put `set -e` on the first line to
  stop at the first error.
- With **sudo** ticked, the whole command runs as root using your SSH password.
  If the password is refused, nothing runs. `~` and `$USER` mean root's home
  folder and name, including in a command you typed starting with `sudo`.
- With **sudo** unticked, a `sudo` you type works as in a terminal. Where the
  device asks no sudo password (the usual Raspberry Pi OS setup), it just runs.
  Otherwise sudo asks for the password in the live terminal; type it there.
  What you type at that prompt is hidden on screen and is not written to the
  console export or the debug log.
- **Stop** sends Ctrl+C. If the command has not ended a few seconds later, or
  you click **Stop** again, the dashboard closes the connection. A command that
  ignores this can keep running on the device, and the console says so. Check
  the device directly if that matters.
- In the console, a command shows as **Custom Command** until you click to
  reveal it. A multiline one adds its line count, for example
  **Custom Command (12 lines)**. In the Command Library, a multiline command
  shows its first line and its line count.
- All devices and saved commands together are limited to 1 MB; a save that
  would go past it is refused with a message. If the service log reports the
  saved configuration is over the limit, remove saved commands or devices until
  it is back under.

## Backup and restore

- Older configurations that exceed the current size, device count, saved
  command count, or text length limits can be downloaded and restored in full.
  Both the Backup and Restore tabs show a warning when these limits are
  exceeded. A backup file over 2 MB cannot be restored by the dashboard. The
  download warning asks you to remove saved commands or devices and download a
  new backup if the file is too large to restore.
- **Choose backup file…** shows how many devices and saved commands the file
  holds, the date it was made, and the dashboard version that made it. A file
  that fails any check is refused as a whole with the reason, and nothing
  changes. A backup made by a newer dashboard version is refused.
- SNMP logins for devices that do not match the backup, or that have SNMP
  turned off in it, are deleted. The restart after a restore closes every open
  SSH session, and the page reconnects.
- Before writing, the dashboard copies the previous `devices.json`,
  `devices.json.bak`, and `settings.json` into the `pre-restore` folder in
  `/var/lib/simple-network-dashboard`. Each restore replaces that copy. The
  previous SNMP logins are not copied there: the dashboard keeps them in its
  private restore record only until the restore finishes or is undone.
- If a restore fails, the dashboard puts the previous data back and shows an
  error. If the dashboard stops partway through a restore, it puts the previous
  data back the next time it starts and says so in its log.
- Running without the system service (a local test run), the dashboard asks
  you to restart it by hand after a restore, and changes cannot be saved until
  you do.

## SNMP logins

- The dashboard checks the login before saving anything. A failed check saves
  nothing.
- Turning SNMP off and saving removes the saved login. The dashboard warns you
  if it cannot remove it.
- The dashboard derives keys from the passwords that work only with that
  device's SNMP identity. It saves those keys in `snmp-credentials.json` in
  `/var/lib/simple-network-dashboard`, readable only by the dashboard's service
  account and root (the Linux administrator). It discards the passwords after
  the check.
- If the dashboard can't read or save its SNMP login file, it shows an error.
  It checks the file again when needed, so after the disk recovers you can
  retry without restarting the dashboard.

## Uninstall

The uninstaller's own backup holds only `devices.json` and `known_hosts`. The
SNMP login file is removed with the private data. After restoring a backed-up
`devices.json`, devices with SNMP turned on show "No SNMP login saved." until
you enter the login again.

The installer and uninstaller wait up to 5 minutes when another package
manager, such as Ubuntu's daily automatic update, is busy. If the uninstaller
still cannot remove a Caddy the dashboard installed, it keeps the `snd` account
and its installation record, says so, and exits with an error. If Caddy is only
partly removed, the account and record are kept until you finish the removal by
running the uninstaller again with `--remove-caddy`. If the partly removed
Caddy cannot be checked safely, the uninstaller tells you to run
`sudo apt-get purge caddy` by hand, then run
`sudo bash uninstall.sh --yes --remove-caddy`.

If Caddy is not running as a service the uninstaller can check, the
uninstaller stops before the backup and removes nothing. What it suggests
depends on what it found. If the Caddy program or service is missing (for
example, Caddy was removed by hand while the dashboard was still installed),
it suggests reinstalling Caddy and starting it. If the service is masked, it
suggests unmasking it. If systemd can't report on the service, it points you
to `systemctl status caddy`. If Caddy is set up in a way the uninstaller
doesn't support, such as a JSON config, a `--resume` service, or a Caddyfile
path it can't safely edit, it says reinstalling isn't likely to help and asks
you to point the service back at a Caddyfile. In each case, you run the
uninstaller again afterward. When the dashboard installed that Caddy, it also
offers a full purge, followed by
`sudo bash uninstall.sh --yes --remove-caddy`. A purge deletes `/etc/caddy`,
including any other sites, and the certificates in `/var/lib/caddy`.
