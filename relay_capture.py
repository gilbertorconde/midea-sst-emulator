#!/usr/bin/env python3
"""Midea phone-home relay WITH full frame capture.

Listens on TCP 443 (configurable). Relays to the real Midea cloud.
For each dongle connection it:
  1. connects to the real Midea cloud (hardcoded IPs, no DNS loop),
  2. captures ALL SST frames in both direction (hello, response, key_log_upload, etc.),
  3. relays byte-for-byte after capture.

All events are logged to stdout and to captures/<client-ip>/session.log.
Frames are saved as captures/<ip>/frame_NNN_dir.bin with metadata JSON.

Env vars:
  MIDEA_RELAY_PORT          - listen port (default 443)
  MIDEA_RELAY_UPSTREAM_HOSTS - comma-separated upstream IPs (default cloud IPs)
  MIDEA_RELAY_UPSTREAM_PORT  - upstream port (default 443)
  MIDEA_FOCUS_IP            - highlight a specific dongle IP
  MIDEA_CAPTURE_DIR         - capture output directory
"""
import asyncio, os, time, json, logging

RELAY_HOST = os.environ.get("MIDEA_RELAY_HOST", "0.0.0.0")
RELAY_PORT = int(os.environ.get("MIDEA_RELAY_PORT", "443"))
UPSTREAM_HOSTS = os.environ.get("MIDEA_RELAY_UPSTREAM_HOSTS",
    "75.2.77.198,99.83.179.178").split(",")
UPSTREAM_PORT = int(os.environ.get("MIDEA_RELAY_UPSTREAM_PORT", "443"))
CAPTURE_DIR = os.environ.get("MIDEA_CAPTURE_DIR",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "captures"))
FOCUS_IP = os.environ.get("MIDEA_FOCUS_IP", "")
MAGIC = b"\x83\x70"

LOG = logging.getLogger("relay_capture")


async def read_sst_frame(reader, timeout=15.0):
    """Read one SST/V3 frame: 6-byte header + (2 + payload_len) body."""
    try:
        header = await asyncio.wait_for(reader.readexactly(6), timeout)
    except Exception:
        return None
    if header[:2] != MAGIC:
        return header + b"__RAW__"
    length = int.from_bytes(header[2:4], "big")
    if length > 65535:
        return None
    try:
        body = await asyncio.wait_for(reader.readexactly(2 + length), timeout)
    except Exception:
        return header
    return header + body


def frame_type(data):
    if len(data) >= 6 and data[:2] == MAGIC:
        return data[5] & 0xF
    return -1


def save_frame(ip, direction, seq, data):
    d = os.path.join(CAPTURE_DIR, ip)
    os.makedirs(d, exist_ok=True)
    name = f"frame_{seq:04d}_{direction}.bin"
    path = os.path.join(d, name)
    with open(path, "wb") as f:
        f.write(data)
    meta = {
        "ip": ip, "direction": direction, "seq": seq,
        "ts": time.strftime("%Y%m%d-%H%M%S"),
        "len": len(data), "type": frame_type(data),
        "hex_first64": data[:64].hex(),
    }
    with open(os.path.join(d, f"{name}.json"), "w") as f:
        json.dump(meta, f)
    return name


async def connect_upstream():
    last = None
    for host in UPSTREAM_HOSTS:
        host = host.strip()
        if not host:
            continue
        try:
            r, w = await asyncio.wait_for(
                asyncio.open_connection(host, UPSTREAM_PORT), timeout=10)
            LOG.info("upstream connected %s:%d", host, UPSTREAM_PORT)
            return r, w
        except Exception as e:
            last = e
            LOG.warning("upstream %s:%d failed: %s", host, UPSTREAM_PORT, e)
    raise RuntimeError(f"no upstream: {last}") from last


async def capture_and_relay(src, dst, ip, direction, logf, state):
    """Read frames from src, save each one, forward to dst."""
    while True:
        try:
            frame = await read_sst_frame(src, timeout=60.0)
        except Exception as e:
            logf.write(f"{time.strftime('%H:%M:%S')} [{direction}] read error: {e!r}\n")
            logf.flush()
            break
        if frame is None:
            break
        if frame.endswith(b"__RAW__"):
            frame = frame[:-7]
            ftype = -1
        else:
            ftype = frame_type(frame)

        seq = state[direction]
        state[direction] += 1
        name = save_frame(ip, direction, seq, frame)
        ts = time.strftime("%H:%M:%S")
        logline = f"{ts} [{direction}] #{seq:04d} type={ftype} len={len(frame)} -> {name}"
        LOG.info("%s %s", ip, logline.strip())
        logf.write(logline + "\n")
        logf.flush()

        dst.write(frame)
        await dst.drain()


async def handle(client_reader, client_writer):
    peer = client_writer.get_extra_info("peername")
    ip = peer[0] if peer else "unknown"
    focus = " [FOCUS]" if ip == FOCUS_IP else ""
    LOG.info("client connected %s:%d%s", ip, peer[1] if peer else 0, focus)

    os.makedirs(os.path.join(CAPTURE_DIR, ip), exist_ok=True)
    logf = open(os.path.join(CAPTURE_DIR, ip, "session.log"), "a")

    def log(msg):
        line = f"{time.strftime('%H:%M:%S')} {msg}"
        LOG.info("%s %s", ip, msg)
        logf.write(line + "\n"); logf.flush()

    state = {"up": 0, "down": 0}

    try:
        up_reader, up_writer = await connect_upstream()
    except Exception as e:
        log(f"upstream failed: {e}")
        client_writer.close(); logf.close(); return

    log(f"session started, upstream={UPSTREAM_HOSTS[0].strip()}:{UPSTREAM_PORT}")

    try:
        await asyncio.gather(
            capture_and_relay(client_reader, up_writer, ip, "up", logf, state),
            capture_and_relay(up_reader, client_writer, ip, "down", logf, state),
            return_exceptions=True,
        )
    except Exception as e:
        log(f"session error: {e!r}")
    finally:
        for w in (client_writer, up_writer):
            try: w.close()
            except Exception: pass
        logf.close()
        LOG.info("client closed %s (frames: up=%d down=%d)", ip, state["up"], state["down"])


async def main():
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    os.makedirs(CAPTURE_DIR, exist_ok=True)
    server = await asyncio.start_server(handle, host=RELAY_HOST, port=RELAY_PORT,
                                        reuse_address=True)
    LOG.info("relay_capture listening %s:%d -> %s:%d ; captures in %s ; focus=%s",
             RELAY_HOST, RELAY_PORT, UPSTREAM_HOSTS, UPSTREAM_PORT, CAPTURE_DIR, FOCUS_IP or "-")
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())