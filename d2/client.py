#!/usr/bin/env python3
"""
Download client using raw TCP sockets.

Each request opens a NEW TCP connection to the virtual IP, so the SDN
controller sees a fresh SYN and can pick a server and path for it.  When an
attempt fails (server crash, link failure, timeout) the client retries, and the
retry is load-balanced again.

Usage : python3 client.py [num_requests] [size_bytes] [gap_seconds]
                          [--duration SEC] [--csv FILE] [--tag NAME]
  --duration SEC  keep issuing requests for SEC seconds (ignores num_requests)
  --csv FILE      append one row per attempt (used by the experiments)
  --tag NAME      client label in the CSV (default: hostname)
Env   : CDS_HOST (default 10.0.0.100), CDS_PORT (default 8080)
Output: 12:01:07 req=3 server=srv2 status=OK time=0.84s
"""
import argparse
import csv
import os
import socket
import time

HOST = os.environ.get('CDS_HOST', '10.0.0.100')
PORT = int(os.environ.get('CDS_PORT', '8080'))
TIMEOUT = 4          # seconds; applies to connect and to each recv
MAX_ATTEMPTS = 3


def fetch(size):
    """One download over one TCP connection. Returns (server_name, bytes)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(TIMEOUT)
    try:
        s.connect((HOST, PORT))
        s.sendall(f'GET {size}\n'.encode())

        buf = b''                                   # header line
        while b'\n' not in buf:
            data = s.recv(1024)
            if not data:
                raise ConnectionError('closed before header')
            buf += data
        header, body = buf.split(b'\n', 1)
        parts = header.decode('ascii', 'replace').split()
        if len(parts) != 3 or parts[0] != 'OK':
            raise ValueError('bad header: ' + header.decode('ascii', 'replace'))
        name, expected = parts[1], int(parts[2])

        got = len(body)                             # body
        while got < expected:
            data = s.recv(65536)
            if not data:
                raise ConnectionError('closed mid-transfer')
            got += len(data)
        return name, got
    finally:
        s.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('n', nargs='?', type=int, default=20)
    ap.add_argument('size', nargs='?', type=int, default=500000)
    ap.add_argument('gap', nargs='?', type=float, default=0.5)
    ap.add_argument('--duration', type=float, default=0)
    ap.add_argument('--csv', default='')
    ap.add_argument('--tag', default=os.uname().nodename)
    a = ap.parse_args()

    writer, fh = None, None
    if a.csv:
        new = not os.path.exists(a.csv)
        fh = open(a.csv, 'a', newline='')
        writer = csv.writer(fh)
        if new:
            writer.writerow(['client', 'req', 'attempt', 't_start', 't_end',
                             'server', 'status', 'bytes', 'duration'])

    start, i = time.time(), 0
    while (time.time() - start < a.duration) if a.duration else (i < a.n):
        for attempt in range(1, MAX_ATTEMPTS + 1):
            if a.duration and time.time() - start >= a.duration:
                break
            t0 = time.time()
            try:
                srv, got = fetch(a.size)
                status = 'OK'
            except Exception as e:
                srv, got, status = '-', 0, 'FAIL:' + type(e).__name__
            t1 = time.time()
            print(f'{time.strftime("%H:%M:%S")} req={i} server={srv} '
                  f'status={status} time={t1 - t0:.2f}s', flush=True)
            if writer:
                writer.writerow([a.tag, i, attempt, f'{t0:.3f}', f'{t1:.3f}',
                                 srv, status, got, f'{t1 - t0:.3f}'])
                fh.flush()
            if status == 'OK':
                break
            time.sleep(0.5)                         # pause, then retry
        i += 1
        time.sleep(a.gap)
    if fh:
        fh.close()


if __name__ == '__main__':
    main()
