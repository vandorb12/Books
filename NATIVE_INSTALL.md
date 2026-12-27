# Native Books v0.1 Â· private network only

The GitHub release contains source. Build the kit locally, then extract the ZIP. Keep all outputs private.

## Build notes for maintainers

For the current 26.04 release target use a clean Linux amd64 builder with
CPython 3.14 and zstandard 0.26.0. Use the official Proxmox archive from
the [PVE 9 template feed](https://download.proxmox.com/images/aplinfo-pve-9.dat).
Start with new vendor and kit directories. Run these commands from the source root inside an isolated Python environment. For LXC, place the named archive in the project root before building.

    python3.14 -m pip install zstandard==0.26.0
    python3.14 -m pip install --no-compile --no-deps --only-binary=:all: --require-hashes --target dist/vendor26 -r deploy/native/requirements-linux-amd64-py314.lock
    python3.14 deploy/native/build.py --target ubuntu-26.04 dist/vendor26 ubuntu-26.04-standard_26.04-1_amd64.tar.zst --out dist/kit26
    python3.14 deploy/native/pack.py --kit dist/kit26

Omit the archive for a package-only build. Keep the lab output and all
codes outside the distributable kit. Never ship a personalized installer.

## Fresh Ubuntu 26.04 amd64 guest

**Keep generated packages private.** Extract the whole ZIP. Inside Books,
open **Prepare Books.html** locally in Chrome or Edge. For Proxmox, use
the **Books-LXC-26.04.payload** file. For an existing blank Ubuntu guest,
use **Books-Ubuntu-26.04.payload** and transfer the resulting package
privately to the guest. From its download directory on the guest run

    sudo dpkg -i ./books-preview_0.1_amd64.deb

Continue at [Built-in HTTPS](#built-in-https). Use a blank guest for each installation.

Use a new Ubuntu 26.04 amd64 guest, on a private network, with a reserved
address. There is no upgrade from a preview or experimental installation.
If the installer finds Books files or an existing service account, stop.
Do not delete them to make the check pass. For recovery, open
docs/manuals/Books.html and search for Restore. Keep the exact kit
that created the book alongside the verified recovery materials.

For a real blank book, leave lab data off. Prepare the package or
template once per server. Keep the pairing code private. After setup,
check your business and invoice details, opening balances and dates.
Verify the first backup, an independently stored encrypted copy and a
restore before entering live transactions. Use a separate disposable
guest for practice. Do not promote a practice book to real use.

### Proxmox LXC

In Prepare Books, choose LXC and select the matching payload. Record
the one-time code privately. In Proxmox upload the generated tar.gz to
CT Templates. Create a new unprivileged container on a private network,
reserve its address and start it. Never share or reuse a prepared
template. Remove that template from shared storage after use.
## Built-in HTTPS

Keep Books on a private LAN or VPN and reserve its address in DHCP when possible.

1. Choose your target and payload. Leave the defaults for a personal
   server with IPv4 and IPv6. **Advanced** can limit Books to IPv4 or
   select Managed administration. This choice leaves Ubuntu networking
   alone. An existing proxy handles its own IPv6 access and certificate.
2. Prepare the installer and save the one-time code privately. Install
   on a fresh guest only. If an existing book cannot be found, stop and
   investigate storage before doing anything else.
3. In the guest console use `sudo journalctl -u books -e` to find the
   latest private HTTPS links and public root SHA-256 fingerprint.
   Look for the entry from this boot. If the guest has several possible
   networks, review the selection request before connecting.
4. From the trusted guest console run
   `sudo /usr/bin/python3 -I -B -S /opt/books/server.py network-root`.
   Save the public certificate from BEGIN CERTIFICATE through END
   CERTIFICATE inclusive as `books-root.crt` on your device. Keep
   private keys on the server.
5. Open **Trust this device** in the new installer. Select the certificate
   and enter the fingerprint from the guest console. This works on a
   second device without preparing a new installer. The check compares
   SHA-256 fingerprints locally. It does not install the certificate.
   On a system with OpenSSL use
   `openssl x509 -in books-root.crt -noout -fingerprint -sha256`.
   Ignore case and colon separators. Stop on any mismatch. A trusted
   root can authorize certificates on this device. Install it only
   after verification and only on devices that need Books.
6. Open the printed link, keeping the brackets around IPv6 addresses.
   Never bypass a certificate warning. After a secure connection, claim
   the book and sign in as `owner`.

## Diagnostics

The operator command `sudo /usr/bin/python3 -IBS /opt/books/server.py tls-readiness` checks the TLS 1.3 policy in `tls_policy.py`. A successful check alone cannot confirm that a specific connection negotiated X25519MLKEM768. See the [administrator manual](docs/manuals/Administrator.md) for backup and restore.
