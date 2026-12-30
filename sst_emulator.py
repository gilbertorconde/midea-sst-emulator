#!/usr/bin/env python3
"""Midea SST cloud emulator — hybrid capture/replay mode.

Listens on TCP 443. For each device connection:
  - If a captured type-1 response exists for this source IP: REPLAY it
  - If no captured response exists: RELAY to real cloud, CAPTURE the response,
    then replay it for all subsequent connections from that IP.

This means:
  - First phone-home per device: passthrough (captures the response)
  - All subsequent phone-homes: local replay (no cloud needed)

After all 10 devices have been captured once, the emulator works fully offline.

Env vars:
  MIDEA_RELAY_PORT          - listen port (default 443)
  MIDEA_RELAY_UPSTREAM_HOSTS - upstream IPs for passthrough
  MIDEA_RELAY_UPSTREAM_PORT  - upstream port (default 443)
  MIDEA_FOCUS_IP            - highlight a specific dongle IP
  MIDEA_CAPTURE_DIR         - capture/response storage directory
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

LOG = logging.getLogger("sst_emu")


async def read_sst_frame(reader, timeout=15.0):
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


def get_response_path(ip):
    return os.path.join(CAPTURE_DIR, ip, "cloud_response.bin")


def save_response(ip, data):
    d = os.path.join(CAPTURE_DIR, ip)
    os.makedirs(d, exist_ok=True)
    path = get_response_path(ip)
    with open(path, "wb") as f:
        f.write(data)
    meta_path = path + ".json"
    with open(meta_path, "w") as f:
        json.dump({"ip": ip, "ts": time.strftime("%Y%m%d-%H%M%S"),
                   "len": len(data), "type": frame_type(data),
                   "hex_first64": data[:64].hex()}, f)
    LOG.info("SAVED response for %s: %dB type=%d", ip, len(data), frame_type(data))


def load_response(ip):
    path = get_response_path(ip)
    try:
        return open(path, "rb").read()
    except Exception:
        return None


def list_captured():
    if not os.path.isdir(CAPTURE_DIR):
        return []
    result = []
    for ip in sorted(os.listdir(CAPTURE_DIR)):
        resp = get_response_path(ip)
        if os.path.isfile(resp):
            result.append((ip, os.path.getsize(resp)))
    return result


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


async def handle(client_reader, client_writer):
    peer = client_writer.get_extra_info("peername")
    ip = peer[0] if peer else "unknown"
    focus = " [FOCUS]" if ip == FOCUS_IP else ""
    LOG.info("=== DEVICE CONNECTED %s:%d%s ===", ip, peer[1] if peer else 0, focus)

    os.makedirs(os.path.join(CAPTURE_DIR, ip), exist_ok=True)
    logf = open(os.path.join(CAPTURE_DIR, ip, "session.log"), "a")

    def log(msg):
        line = f"{time.strftime('%H:%M:%S')} {msg}"
        LOG.info("%s %s", ip, msg)
        logf.write(line + "\n"); logf.flush()

    state = {"up": 0, "down": 0}
    replay_response = load_response(ip)

    if replay_response:
        # === REPLAY MODE ===
        log(f"REPLAY mode: {len(replay_response)}B response")
        hello = await read_sst_frame(client_reader, timeout=30)
        if hello is None or (isinstance(hello, bytes) and hello.endswith(b"__RAW__")):
            log("no valid hello — passthrough fallback")
            replay_response = None
        else:
            if isinstance(hello, bytes) and hello.endswith(b"__RAW__"):
                hello = hello[:-7]
            log(f"hello: type={frame_type(hello)} len={len(hello)}")
            client_writer.write(replay_response)
            await client_writer.drain()
            state["down"] = 1
            log("REPLAYED response")

            ack_path = os.path.join(CAPTURE_DIR, ip, "ack_template.bin")
            try:
                ack_template = open(ack_path, "rb").read()
            except Exception:
                ack_template = None

            while True:
                try:
                    frame = await read_sst_frame(client_reader, timeout=120.0)
                except Exception as e:
                    log(f"read error: {e!r}")
                    break
                if frame is None:
                    log("EOF")
                    break
                if isinstance(frame, bytes) and frame.endswith(b"__RAW__"):
                    frame = frame[:-7]
                    ftype = -1
                else:
                    ftype = frame_type(frame)
                state["up"] += 1
                log(f"[up] #{state['up']:04d} type={ftype} len={len(frame)}")
                if ack_template and ftype == 3:
                    client_writer.write(ack_template)
                    await client_writer.drain()

            log("session ended")

    if not replay_response:
        # === CAPTURE MODE (passthrough) ===
        log("CAPTURE mode: relaying to cloud")
        try:
            up_reader, up_writer = await connect_upstream()
        except Exception as e:
            log(f"upstream failed: {e}")
            client_writer.close(); logf.close(); return

        hello = await read_sst_frame(client_reader, timeout=30)
        if hello and not (isinstance(hello, bytes) and hello.endswith(b"__RAW__")):
            log(f"hello: type={frame_type(hello)} len={len(hello)}")
            up_writer.write(hello)
            await up_writer.drain()
        elif hello:
            up_writer.write(hello[:-7] if isinstance(hello, bytes) else b"")
            await up_writer.drain()

        # Capture cloud response
        resp = await read_sst_frame(up_reader, timeout=20)
        if resp and not (isinstance(resp, bytes) and resp.endswith(b"__RAW__")):
            log(f"CLOUD RESPONSE: type={frame_type(resp)} len={len(resp)}")
            save_response(ip, resp)
            client_writer.write(resp)
            await client_writer.drain()
            state["down"] = 1
        else:
            log("no cloud response captured")

        # Relay bidirectionally, capture ACK template
        async def relay_down():
            while True:
                try:
                    frame = await read_sst_frame(up_reader, timeout=60.0)
                except Exception:
                    break
                if frame is None:
                    break
                if isinstance(frame, bytes) and frame.endswith(b"__RAW__"):
                    frame = frame[:-7]
                    ftype = -1
                else:
                    ftype = frame_type(frame)
                state["down"] += 1
                log(f"[down] #{state['down']:04d} type={ftype} len={len(frame)}")
                if ftype == 3 and not os.path.exists(os.path.join(CAPTURE_DIR, ip, "ack_template.bin")):
                    with open(os.path.join(CAPTURE_DIR, ip, "ack_template.bin"), "wb") as f:
                        f.write(frame)
                    LOG.info("saved ACK template %s (%dB)", ip, len(frame))
                client_writer.write(frame)
                await client_writer.drain()

        async def relay_up():
            while True:
                try:
                    frame = await read_sst_frame(client_reader, timeout=60.0)
                except Exception:
                    break
                if frame is None:
                    break
                if isinstance(frame, bytes) and frame.endswith(b"__RAW__"):
                    frame = frame[:-7]
                    ftype = -1
                else:
                    ftype = frame_type(frame)
                state["up"] += 1
                log(f"[up] #{state['up']:04d} type={ftype} len={len(frame)}")
                up_writer.write(frame)
                await up_writer.drain()

        await asyncio.gather(relay_up(), relay_down(), return_exceptions=True)
        log("session ended")
        for w in (client_writer, up_writer):
            try: w.close()
            except Exception: pass

    try: client_writer.close()
    except Exception: pass
    logf.close()
    LOG.info("=== DISCONNECTED %s (up=%d down=%d) ===", ip, state["up"], state["down"])


async def main():
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    os.makedirs(CAPTURE_DIR, exist_ok=True)
    captured = list_captured()
    LOG.info("=== SST EMULATOR (hybrid capture/replay) ===")
    LOG.info("listening %s:%d -> upstream %s:%d", RELAY_HOST, RELAY_PORT, UPSTREAM_HOSTS, UPSTREAM_PORT)
    LOG.info("captures: %s | focus: %s", CAPTURE_DIR, FOCUS_IP or "-")
    if captured:
        LOG.info("captured (%d): %s", len(captured), ", ".join(f"{ip}({sz}B)" for ip,sz in captured))
    else:
        LOG.info("no devices captured yet")
    server = await asyncio.start_server(handle, host=RELAY_HOST, port=RELAY_PORT,
                                        reuse_address=True)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())