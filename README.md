# midea-sst-emulator

Local emulator for the Midea SST cloud phone-home protocol. Keeps Midea AC dongles (SK105 / RTL8720CF) connected when `module.appsmb.com` is unreachable — no internet required.

## How it works

Midea AC dongles phone home to `module.appsmb.com:443` using a raw SST protocol (not TLS). The handshake:

1. Device sends a **type-0 hello** (424 bytes) containing its RSA public key
2. Cloud responds with a **type-1 response** (168 bytes): RSA-encrypted `[key1 | session_key]`
3. Device decrypts, verifies `key1` against its stored secret, and stays connected

**The key discovery:** the type-1 response is **nonce-independent** — it does not incorporate the hello's random component. A single captured response can be replayed forever for that device. No `key1` extraction needed. No license AES reversal. No UART. No flash dump.

## Architecture

```
┌─────────┐  DNS: module.appsmb.com → <SERVER_IP>    ┌──────────────┐
│  Midea   │ ────────────────────────────────────────▶ │  your server │
│  AC      │  TCP :443 (SST hello)                    │  :443         │
│  dongle  │ ◀──────────────────────────────────────── │  emulator     │
└─────────┘  type-1 response (replayed)               └──────────────┘
                                                         │
                                                         │ first connection per device:
                                                         │ passthrough to real cloud
                                                         ▼
                                                   ┌──────────┐
                                                   │ Midea    │
                                                   │ Cloud    │
                                                   └──────────┘
```

## Files

| File | Purpose |
|------|---------|
| `sst_emulator.py` | Hybrid capture/replay emulator (the main service) |
| `relay_capture.py` | Passthrough relay with full frame capture (one-time setup tool) |
| `midea-sst-emulator.service` | Systemd unit file |
| `captures/` | Per-device captured cloud responses |
| `research_notes.md` | Full reverse-engineering findings |

## Deployment

### 1. Install on your server

**Gentoo (ebuild provided):**

```bash
emerge app-misc/midea-sst-emulator
systemctl enable --now midea-sst-emulator
```

The ebuild is in the [ha-bleeding-edge](https://github.com/tabascoz/ha-bleeding-edge) overlay under `app-misc/midea-sst-emulator`. It installs the emulator to `/usr/share/midea-sst-emulator/`, creates the state directory at `/var/lib/midea-sst-emulator/captures/`, and (with `USE=systemd`) installs and enables the systemd service.

**Manual install:**

```bash
sudo mkdir -p /var/lib/midea-sst-emulator/captures
sudo cp sst_emulator.py /var/lib/midea-sst-emulator/
sudo cp midea-sst-emulator.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now midea-sst-emulator
```

### 2. DNS override — redirect `module.appsmb.com` to your server

The Midea dongles resolve `module.appsmb.com` via DNS and connect to whatever IP it returns on port 443. To make them reach the emulator instead of the real cloud, you need to **override that DNS resolution** so the hostname points at your server's LAN IP.

**How this is typically done:** most routers (OpenWrt, pfSense, OPNsense, UniFi, Mikrotik, etc.) support a local DNS override or "DNS entry" / "address" feature in their DHCP/DNS configuration. You add a single entry mapping `module.appsmb.com` to your server's IP. The router's built-in DNS resolver (usually dnsmasq) then returns your server IP instead of the real cloud IP for any device asking.

**OpenWrt example (dnsmasq):**

```bash
uci add_list dhcp.@dnsmasq[0].address='/module.appsmb.com/<SERVER_IP>'
uci commit dhcp
/etc/init.d/dnsmasq restart
```

Replace `<SERVER_IP>` with the LAN IP of the machine running the emulator (e.g. `192.168.1.50`).

**LuCI (web UI) equivalent:** Network → DHCP and DNS → scroll to "Addresses" (or "Custom domains") → add:
```
/module.appsmb.com/<SERVER_IP>
```
Save & apply.

**Other routers:** look for a "DNS override", "DNS entry", "Address", "Local DNS", or "Host overrides" section in your router's DNS/DHCP settings. The concept is the same — a single A-record mapping `module.appsmb.com` to your server IP.

> **Note:** after changing DNS, devices may hold a cached resolution for up to their DNS TTL (typically minutes to an hour). Power-cycling the AC dongle forces an immediate re-resolution.

### 3. Firewall (optional — block ACs from internet)

Once the emulator is serving all devices, you can optionally block the AC dongles from reaching the WAN entirely. This ensures they never fall back to the real cloud and confirms the emulator is doing its job.

Add a firewall rule to DROP lan→wan traffic from your AC dongle IPs:

```bash
# Example: block specific AC IPs from reaching the WAN
uci add firewall rule
uci set firewall.@rule[-1].name='Drop Midea-ac'
uci set firewall.@rule[-1].src='lan'
uci set firewall.@rule[-1].dest='wan'
uci set firewall.@rule[-1].target='DROP'
uci add_list firewall.@rule[-1].src_ip='<AC_IP_1>'
uci add_list firewall.@rule[-1].src_ip='<AC_IP_2>'
# ... add all your AC dongle IPs
uci commit firewall
/etc/init.d/firewall restart
```

> **Note:** the emulator server itself must NOT be in this block list — it needs WAN access for the initial capture phase (first connection per device is relayed to the real cloud).

### 4. Seed a device capture

Run `relay_capture.py` once per device (passthrough mode), or let the emulator
capture automatically on first connection (hybrid mode does this).

## Emulator modes

- **REPLAY** — if `captures/<ip>/cloud_response.bin` exists, replay it for every hello
- **CAPTURE** — if no stored response, relay to real cloud, capture the type-1 response, save it

After all devices have been captured once, the emulator works fully offline.

## Revert

```bash
# Router: remove DNS override
uci del_list dhcp.@dnsmasq[0].address='/module.appsmb.com/<SERVER_IP>'
uci commit dhcp && /etc/init.d/dnsmasq restart

# Router: disable firewall rule (if added)
uci set firewall.@rule[-1].enabled=0
uci commit firewall && /etc/init.d/firewall restart

# Host: stop emulator
systemctl disable --now midea-sst-emulator
```

## Requirements

- Python 3.10+ (stdlib only — no pip dependencies)
- Root/sudo for binding port 443 (or `CAP_NET_BIND_SERVICE`)
- A router with DNS override capability (OpenWrt, pfSense, UniFi, etc.)

## Credits

- Protocol reverse-engineering: [mill1000/midea-msmart](https://github.com/mill1000/midea-msmart) issue #277 + firmware RE
- Stock firmware dump: [sammothxc/midea-sk105-esphome](https://github.com/sammothxc/midea-sk105-esphome)
- LAN protocol library: [msmart-ng](https://github.com/mill1000/midea-msmart) (Python)

## Disclaimer

This software is an independent, community-driven interoperability tool.
It was developed through reverse engineering of publicly available firmware
dumps and observation of network traffic generated by hardware purchased
and owned by the author. It does not incorporate, distribute, or link
against any Midea proprietary code, binaries, or libraries.

The software communicates with Midea air-conditioning dongles using the
same SST protocol that the devices already speak natively. It does not
modify the dongle firmware, does not bypass any hardware protection
mechanism, and does not redistribute any captured data beyond the user's
own local network.

Each `cloud_response.bin` capture is obtained by relaying a single
phone-home request from the user's own device to Midea's cloud service
and recording the response — the same exchange that occurs on every
dongle boot under normal operation.

**This disclaimer is provided for informational purposes.** It does not
constitute legal advice, nor does it guarantee immunity from any claim
by Midea Corporation or any other entity. The author makes no warranty
regarding the legality of use in any particular jurisdiction. Users are
responsible for ensuring compliance with applicable local laws.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS
OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL
THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES, OR
OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT, OR OTHERWISE,
ARISING FROM, OUT OF, OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR
OTHER DEALINGS IN THE SOFTWARE.

## License

MIT