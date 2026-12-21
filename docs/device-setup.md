# Device setup

Each device you want to monitor needs Node Exporter, SNMPv3, or both. A device
you only manage over SSH needs neither. After setup, add the device in the
dashboard and tick its stats sources (see the
[README](../README.md#using-it)).

## Node Exporter

On Ubuntu or Raspberry Pi OS:

```bash
sudo apt install prometheus-node-exporter
```

Node Exporter listens on TCP port 9100. Allow the dashboard server to reach
that port if the device has a firewall.

## SNMP

The dashboard has these requirements:

- SNMPv3 only. SNMPv1 and SNMPv2c are unsupported.
- Authentication with SHA (SHA-1), SHA-224, SHA-256, SHA-384, or SHA-512.
  The dashboard has no default: choose the protocol the device uses.
- AES-128 privacy (encryption).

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

In the dashboard, choose **SHA-256** as the authentication protocol for this
device.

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

How the dashboard saves and checks SNMP logins is covered in the README's
[SNMP logins and polling](../README.md#snmp-logins-and-polling) section.
