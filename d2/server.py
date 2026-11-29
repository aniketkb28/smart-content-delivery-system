#!/usr/bin/env python3
"""
Content server built on raw TCP sockets, with in-band UDP load reports.

TCP application protocol (text header line, then binary body):
  client -> server : "GET <size_bytes>\n"
  server -> client : "OK <server_name> <size_bytes>\n" + <size_bytes of data>
  client -> server : "PING\n"
  server -> client : "PONG <server_name> <active_connections>\n"
  on bad input     : "ERR <reason>\n"

UDP load report (server -> SDN controller, every REPORT_INTERVAL seconds):
  JSON datagram sent to REPORT_IP:REPORT_PORT (a virtual address inside the
  Mininet network).  The switch has no rule for it, so it is punted to the
  controller as a PacketIn; the controller parses the payload.  The report
  doubles as the availability heartbeat: no report for a few seconds means
  the server is considered down.

Concurrency : one thread per accepted TCP connection.
Usage       : python3 server.py <name> [port]
Env         : REPORT_IP (10.0.0.200), REPORT_PORT (9999), REPORT_INTERVAL (0.5)
"""
import json
import os
import socket
import sys
import threading
import time

NAME = sys.argv[1]
PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 8080
REPORT_IP = os.environ.get('REPORT_IP', '10.0.0.200')
REPORT_PORT = int(os.environ.get('REPORT_PORT', '9999'))
REPORT_INTERVAL = float(os.environ.get('REPORT_INTERVAL', '0.5'))
STATUS_DIR = os.environ.get('STATUS_DIR', '/tmp/cds_status')   # debug / fallback
MAX_SIZE = 50_000_000
CONN_TIMEOUT = 10
CHUNK = b'x' * 16384

lock = threading.Lock()
active = 0
total = 0
bytes_sent = 0


def read_line(conn, limit=128):
    """Read bytes until newline (or limit). Returns str, or None on EOF."""
    buf = b''
    while b'\n' not in buf and len(buf) < limit:
        data = conn.recv(64)
        if not data:
            return None
        buf += data
    return buf.split(b'\n', 1)[0].decode('ascii', 'replace').strip()


def handle(conn, addr):
    global active, total, bytes_sent
    with lock:
        active += 1
        total += 1
    try:
        conn.settimeout(CONN_TIMEOUT)
        line = read_line(conn)
        if line is None:
            return
        parts = line.split()
        if len(parts) == 2 and parts[0] == 'GET' and parts[1].isdigit():
            size = int(parts[1])
            if size > MAX_SIZE:
                conn.sendall(b'ERR size-too-large\n')
                return
            conn.sendall(f'OK {NAME} {size}\n'.encode())
            sent = 0
            while sent < size:
                n = min(len(CHUNK), size - sent)
                conn.sendall(CHUNK[:n])
                sent += n
                with lock:
                    bytes_sent += n
        elif parts == ['PING']:
            with lock:
                a = active
            conn.sendall(f'PONG {NAME} {a}\n'.encode())
        else:
            conn.sendall(b'ERR bad-request\n')
    except (socket.timeout, BrokenPipeError, ConnectionResetError, OSError):
        pass                      # client vanished or path failed mid-transfer
    finally:
        with lock:
            active -= 1
        try:
            conn.close()
        except OSError:
            pass


def snapshot(seq):
    with lock:
        return {'name': NAME, 'seq': seq, 'ts': time.time(),
                'active': active, 'total': total, 'bytes': bytes_sent}


def reporter():
    """UDP load report to the controller + a status file for debugging."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    seq = 0
    last_file = 0.0
    while True:
        seq += 1
        d = snapshot(seq)
        try:
            sock.sendto(json.dumps(d).encode(), (REPORT_IP, REPORT_PORT))
        except OSError:
            pass                  # network not ready / unreachable: try again
        if time.time() - last_file >= 1.0:        # file copy, fallback mode
            last_file = time.time()
            try:
                os.makedirs(STATUS_DIR, exist_ok=True)
                tmp = f'{STATUS_DIR}/{NAME}.tmp'
                with open(tmp, 'w') as f:
                    json.dump(d, f)
                os.replace(tmp, f'{STATUS_DIR}/{NAME}.json')
            except OSError:
                pass
        time.sleep(REPORT_INTERVAL)


def main():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(('0.0.0.0', PORT))
    srv.listen(128)
    threading.Thread(target=reporter, daemon=True).start()
    print(f'[{NAME}] listening on 0.0.0.0:{PORT}, reporting to '
          f'{REPORT_IP}:{REPORT_PORT}', flush=True)
    while True:
        try:
            conn, addr = srv.accept()
        except OSError:
            break
        threading.Thread(target=handle, args=(conn, addr), daemon=True).start()


if __name__ == '__main__':
    main()
