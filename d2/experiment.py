#!/usr/bin/env python3
"""
Scripted experiment runner (run with sudo, controller must already be running).

    sudo python3 experiment.py --policy aware --scenario linkfail --run 1

It builds the Mininet topology, starts 3 clients (h1-h3) that download files
continuously, injects the scenario's faults at fixed times, and writes
    results/<scenario>/<policy>/run<k>/
        h1_p0.csv ...          one row per download attempt (see client.py)
        events.json            when each fault was injected
        controller_metrics.jsonl   controller view (utilisation, events)

Scenarios
  normal      steady load, no faults            -> baseline performance
  congestion  3x heavier load (3 procs/client)  -> load balancing / rebalancing
  linkfail    s2-s4 down at t=20 s, up at t=40  -> path failure + recovery
  serverfail  srv1 killed at t=20 s, back at 40 -> server failure + recovery
Use --time-scale 0.25 for a quick smoke test (everything 4x shorter).
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

CLIENTS = ['h1', 'h2', 'h3']
WARMUP = 4          # s: let the servers' UDP reports reach the controller
SCENARIOS = {
    'normal': dict(duration=40, procs=1, size=1_000_000, gap=0.3, faults=[]),
    'congestion': dict(duration=40, procs=3, size=3_000_000, gap=0.0, faults=[]),
    'linkfail': dict(duration=60, procs=1, size=1_000_000, gap=0.3,
                     faults=[(20, 'link_down', 's2', 's4'),
                             (40, 'link_up', 's2', 's4')]),
    'serverfail': dict(duration=60, procs=1, size=1_000_000, gap=0.3,
                       faults=[(20, 'server_kill', 'srv1'),
                               (40, 'server_start', 'srv1')]),
}


def apply_fault(net, start_server, kind, args):
    if kind == 'link_down':
        net.configLinkStatus(args[0], args[1], 'down')
    elif kind == 'link_up':
        net.configLinkStatus(args[0], args[1], 'up')
    elif kind == 'server_kill':               # abrupt crash, like a power loss
        p = net.srv_procs[args[0]]
        p.kill()
        p.wait(timeout=5)
    elif kind == 'server_start':
        start_server(net, args[0])
    else:
        raise ValueError(kind)


def chown_back(path):
    uid, gid = os.environ.get('SUDO_UID'), os.environ.get('SUDO_GID')
    if uid and gid:
        subprocess.run(['chown', '-R', f'{uid}:{gid}', path], check=False)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--policy', required=True,
                    choices=['static', 'rr', 'least', 'aware'],
                    help='must match the POLICY the controller was started with')
    ap.add_argument('--scenario', required=True, choices=sorted(SCENARIOS))
    ap.add_argument('--run', type=int, default=1)
    ap.add_argument('--out', default=os.path.join(HERE, 'results'))
    ap.add_argument('--time-scale', type=float, default=1.0)
    a = ap.parse_args()
    if os.geteuid() != 0:
        sys.exit('Run with sudo: sudo python3 experiment.py ...')

    from mininet.log import setLogLevel
    from topo import build, start_server
    setLogLevel('warning')

    sc = SCENARIOS[a.scenario]
    duration = sc['duration'] * a.time_scale
    faults = [(f[0] * a.time_scale,) + tuple(f[1:]) for f in sc['faults']]
    outdir = os.path.join(a.out, a.scenario, a.policy, f'run{a.run}')
    shutil.rmtree(outdir, ignore_errors=True)
    os.makedirs(outdir)

    net = build()
    events, procs, t0, status = [], [], None, 0
    try:
        time.sleep(WARMUP)
        client = os.path.join(HERE, 'client.py')
        ok = False                              # connectivity check
        for _ in range(5):
            out = net.get('h1').cmd(f'python3 {client} 1 1000 0')
            if 'status=OK' in out:
                ok = True
                break
            time.sleep(2)
        if not ok:
            print('ERROR: no successful download. Is the controller running '
                  f'with POLICY={a.policy} on port 6633?\n{out}')
            status = 2
            return status

        t0 = time.time()
        for h in CLIENTS:
            for k in range(sc['procs']):
                cmd = ['python3', client, '0', str(sc['size']), str(sc['gap']),
                       '--duration', str(duration),
                       '--csv', os.path.join(outdir, f'{h}_p{k}.csv'),
                       '--tag', f'{h}p{k}']
                procs.append(net.get(h).popen(
                    cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))

        for at, kind, *args in faults:
            time.sleep(max(0.0, t0 + at - time.time()))
            apply_fault(net, start_server, kind, args)
            events.append({'t': time.time(), 'offset': round(time.time() - t0, 2),
                           'event': kind, 'args': args})
            print(f'[{time.time() - t0:5.1f}s] {kind} {" ".join(args)}')

        for p in procs:
            try:
                p.wait(timeout=max(5.0, t0 + duration + 30 - time.time()))
            except subprocess.TimeoutExpired:
                p.kill()
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
        with open(os.path.join(outdir, 'events.json'), 'w') as f:
            json.dump({'policy': a.policy, 'scenario': a.scenario, 'run': a.run,
                       't_start': t0, 'duration': duration, 'events': events}, f,
                      indent=1)
        mf = os.environ.get('METRICS_FILE', '/tmp/cds_metrics.jsonl')
        if os.path.exists(mf):
            shutil.copy(mf, os.path.join(outdir, 'controller_metrics.jsonl'))
        for p in getattr(net, 'srv_procs', {}).values():
            if p.poll() is None:
                p.kill()
        net.stop()
        chown_back(a.out)
    print(f'done: {outdir}')
    return status


if __name__ == '__main__':
    sys.exit(main())
