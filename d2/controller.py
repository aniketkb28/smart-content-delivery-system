#!/usr/bin/env python3
"""
Smart Content Delivery System - Ryu (OpenFlow 1.3) controller, D2 version.

What the controller does
  * VIP load balancing: clients connect to 10.0.0.100:8080; the first SYN of
    every TCP connection is a PacketIn; the controller picks a server and a
    path and installs forward + reverse flows that rewrite the headers.
  * Monitoring: (1) port-stats polling gives link utilisation, (2) servers send
    UDP load reports in-band to a virtual address (10.0.0.200:9999); the
    switch punts them to the controller, which parses the payload.  A report
    also acts as the heartbeat (no report for HB_TIMEOUT s => server down).
  * Selection policies (env POLICY):
        static : BASELINE. Client pinned to one server and one fixed path, no
                 monitoring, no failover (a traditional static configuration).
        rr     : round-robin over live servers.
        least  : fewest connections assigned by the controller.
        aware  : weighted least-load: server-reported load, server capacity and
                 server-link utilisation; paths use delay + utilisation cost.
  * Dynamic forwarding changes: path failure -> make-before-break reroute;
    server failure -> its flows are removed and clients retry elsewhere;
    congestion -> long-lived flows are moved to a clearly cheaper path
    (env REBALANCE=1, default on for 'aware').
  * Every decision and failure is written to METRICS_FILE (jsonl) so the
    experiments can be analysed afterwards.

Other env: HB_MODE (udp|file), POLL (1.0 s), HB_TIMEOUT (2.0 s), W_LOAD, W_NET,
           REBAL_HOLD (6 s), REBAL_MARGIN (0.6), METRICS_FILE.
"""
import heapq
import json
import os
import time

from ryu.base import app_manager
from ryu.controller import ofp_event
from ryu.controller.handler import CONFIG_DISPATCHER, MAIN_DISPATCHER, set_ev_cls
from ryu.lib import hub
from ryu.lib.packet import packet, ipv4, tcp, udp
from ryu.ofproto import ofproto_v1_3

VIP, VMAC, SPORT = '10.0.0.100', '00:00:00:00:00:64', 8080
REPORT_IP, REPORT_PORT = '10.0.0.200', 9999
STATUS_DIR = '/tmp/cds_status'                  # only used when HB_MODE=file
POLICIES = ('static', 'rr', 'least', 'aware')

# (dpid, port) -> (neighbour dpid, neighbour port)
LINKS = {(1, 4): (2, 1), (2, 1): (1, 4), (1, 5): (3, 1), (3, 1): (1, 5),
         (2, 2): (4, 1), (4, 1): (2, 2), (3, 2): (4, 2), (4, 2): (3, 2)}
# propagation delay (ms) of each directed switch-to-switch link
LINK_DELAY = {(1, 4): 5, (2, 1): 5, (2, 2): 5, (4, 1): 5,
              (1, 5): 20, (3, 1): 20, (3, 2): 20, (4, 2): 20}
# capacity (Mbps) of every switch egress port whose utilisation we track
BW = {(1, 4): 10, (2, 1): 10, (2, 2): 10, (4, 1): 10,
      (1, 5): 5, (3, 1): 5, (3, 2): 5, (4, 2): 5,
      (4, 3): 20, (4, 4): 10, (4, 5): 5}
HOSTS = {'10.0.0.1': (1, 1), '10.0.0.2': (1, 2), '10.0.0.3': (1, 3),
         '10.0.0.11': (4, 3), '10.0.0.12': (4, 4), '10.0.0.13': (4, 5)}
SERVERS = {'10.0.0.11': 'srv1', '10.0.0.12': 'srv2', '10.0.0.13': 'srv3'}
SERVER_CAP = {'10.0.0.11': 20.0, '10.0.0.12': 10.0, '10.0.0.13': 5.0}
STATIC_MAP = {'10.0.0.1': '10.0.0.11', '10.0.0.2': '10.0.0.12',
              '10.0.0.3': '10.0.0.13'}
STATIC_PATH = [1, 2, 4]
PENDING_WINDOW = 1.0     # s: new flows not yet visible in a server's report


def mac_of(ip):
    """MAC of a real host: topo.py gives every host 00:00:00:00:00:<last octet>."""
    return '00:00:00:00:00:%02x' % int(ip.split('.')[-1])


class CDS(app_manager.RyuApp):
    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        env = os.environ.get
        self.policy = env('POLICY', 'aware')
        if self.policy not in POLICIES:
            raise ValueError('POLICY must be one of %s' % (POLICIES,))
        self.hb_mode = env('HB_MODE', 'udp')
        self.poll = float(env('POLL', '1.0'))
        self.hb_timeout = float(env('HB_TIMEOUT', '2.0'))
        self.w_load = float(env('W_LOAD', '1.0'))
        self.w_net = float(env('W_NET', '0.5'))
        self.rebalance_on = env('REBALANCE',
                                '1' if self.policy == 'aware' else '0') == '1'
        self.rebal_hold = float(env('REBAL_HOLD', '6'))
        self.rebal_margin = float(env('REBAL_MARGIN', '0.6'))
        self.metrics_file = env('METRICS_FILE', '/tmp/cds_metrics.jsonl')

        self.dps = {}
        self.port_down = set()       # switch ports reported down (endpoints)
        self.host_down = set()       # host-facing ports reported down
        self.util, self.prev = {}, {}
        self.flows = {}              # (client ip, client port) -> flow info
        self.reports = {}            # server ip -> last UDP load report
        self.srv_state = {}          # server ip -> last known alive flag
        self.rr = 0
        self.logger.info('policy=%s hb=%s rebalance=%s poll=%.1fs',
                         self.policy, self.hb_mode, self.rebalance_on, self.poll)
        hub.spawn(self.monitor_loop)

    # ------------------------------------------------------------ logging
    def _write(self, row):
        try:
            with open(self.metrics_file, 'a') as f:
                f.write(json.dumps(row) + '\n')
        except OSError:
            pass                      # never let a full disk kill the controller

    def log_event(self, kind, **kw):
        row = {'t': round(time.time(), 3), 'event': kind}
        row.update(kw)
        self._write(row)
        self.logger.warning('%s %s', kind,
                            ' '.join('%s=%s' % kv for kv in kw.items()))

    def log_metrics(self):
        self._write({
            't': round(time.time(), 3), 'policy': self.policy,
            'util': {'%d:%d' % k: round(v, 3) for k, v in self.util.items()},
            'flows': {n: self.count_flows(s) for s, n in SERVERS.items()},
            'active': {n: (self.status(s) or {}).get('active', 0)
                       for s, n in SERVERS.items()},
            'alive': {n: self.alive(s) for s, n in SERVERS.items()}})

    # ------------------------------------------------------ switch handshake
    @set_ev_cls(ofp_event.EventOFPSwitchFeatures, CONFIG_DISPATCHER)
    def features(self, ev):
        dp = ev.msg.datapath
        p, o = dp.ofproto_parser, dp.ofproto
        self.dps[dp.id] = dp
        self.add_flow(dp, 0, p.OFPMatch(),
                      [p.OFPActionOutput(o.OFPP_CONTROLLER, o.OFPCML_NO_BUFFER)])

    def add_flow(self, dp, prio, match, actions, idle=0, flags=0):
        p, o = dp.ofproto_parser, dp.ofproto
        inst = [p.OFPInstructionActions(o.OFPIT_APPLY_ACTIONS, actions)]
        dp.send_msg(p.OFPFlowMod(datapath=dp, priority=prio, match=match,
                                 instructions=inst, idle_timeout=idle,
                                 flags=flags))

    # ------------------------------------------- link / port failure detection
    def link_down(self, a, p):
        """A link is down if either of its two ends reported down."""
        return (a, p) in self.port_down or LINKS[(a, p)] in self.port_down

    @set_ev_cls(ofp_event.EventOFPPortStatus, MAIN_DISPATCHER)
    def port_status(self, ev):
        msg = ev.msg
        dpid, port, o = msg.datapath.id, msg.desc.port_no, msg.datapath.ofproto
        is_down = bool(msg.desc.state & o.OFPPS_LINK_DOWN) or \
            bool(msg.desc.config & o.OFPPC_PORT_DOWN)
        key = (dpid, port)
        if key in LINKS:
            before = self.link_down(*key)
            (self.port_down.add if is_down else self.port_down.discard)(key)
            after = self.link_down(*key)
            if after != before:       # log each real transition exactly once
                self.log_event('LINK_DOWN' if after else 'LINK_UP',
                               link='s%d-s%d' % (dpid, LINKS[key][0]))
                self.reroute_affected()
        elif key in HOSTS.values():
            was = key in self.host_down
            (self.host_down.add if is_down else self.host_down.discard)(key)
            if is_down != was:
                self.log_event('HOST_PORT_DOWN' if is_down else 'HOST_PORT_UP',
                               dpid=dpid, port=port)
                if is_down:
                    self.reroute_affected()

    # ---------------------------------------------------------- monitoring
    def monitor_loop(self):
        while True:
            try:
                for dp in list(self.dps.values()):
                    dp.send_msg(dp.ofproto_parser.OFPPortStatsRequest(
                        dp, 0, dp.ofproto.OFPP_ANY))
                self.check_servers()
                self.reroute_affected()
                self.rebalance()
                self.log_metrics()
            except Exception as e:     # keep monitoring alive whatever happens
                self.logger.error('monitor_loop error: %r', e)
            hub.sleep(self.poll)

    @set_ev_cls(ofp_event.EventOFPPortStatsReply, MAIN_DISPATCHER)
    def stats(self, ev):
        dpid, now = ev.msg.datapath.id, time.time()
        for s in ev.msg.body:
            k = (dpid, s.port_no)
            if k not in BW:
                continue
            if k in self.prev:
                b0, t0 = self.prev[k]
                bps = max(0, s.tx_bytes - b0) * 8 / max(now - t0, 1e-3)
                u = min(1.0, bps / (BW[k] * 1e6))
                old = self.util.get(k)
                self.util[k] = u if old is None else 0.6 * u + 0.4 * old
            self.prev[k] = (s.tx_bytes, now)

    def handle_report(self, src_ip, payload):
        """A server's UDP load report arrived (as a PacketIn)."""
        if src_ip not in SERVERS:
            return
        d = json.loads(payload.decode('utf-8', 'replace'))
        self.reports[src_ip] = {'t': time.time(),
                                'active': int(d.get('active', 0)),
                                'total': int(d.get('total', 0)),
                                'bytes': int(d.get('bytes', 0))}

    def status(self, sip):
        """Latest fresh status of a server, or None if it is silent."""
        if self.hb_mode == 'file':
            try:
                with open('%s/%s.json' % (STATUS_DIR, SERVERS[sip])) as f:
                    d = json.load(f)
                return d if time.time() - d['ts'] <= 3 else None
            except Exception:
                return None
        r = self.reports.get(sip)
        return r if r and time.time() - r['t'] <= self.hb_timeout else None

    def alive(self, sip):
        return self.status(sip) is not None and HOSTS[sip] not in self.host_down

    def check_servers(self):
        for sip, name in SERVERS.items():
            ok = self.alive(sip)
            if ok != self.srv_state.get(sip, False):
                self.log_event('SERVER_UP' if ok else 'SERVER_DOWN', server=name)
            self.srv_state[sip] = ok

    # ------------------------------------------------- path computation
    def port_to(self, a, b, force=False):
        for (d, p), (n, _) in LINKS.items():
            if d == a and n == b and (force or not self.link_down(d, p)):
                return p
        return None

    def link_cost(self, a, p):
        """Delay-based cost plus a heavy penalty for congested links."""
        u = max(self.util.get((a, p), 0.0), self.util.get(LINKS[(a, p)], 0.0))
        return LINK_DELAY[(a, p)] / 5.0 + 10.0 * u

    def path(self, src, dst):
        if src == dst:
            return [src], 0.0
        dist, prev, pq = {src: 0.0}, {}, [(0.0, src)]
        while pq:
            d, u = heapq.heappop(pq)
            if u == dst:
                break
            if d > dist.get(u, 1e9):
                continue
            for (a, p), (n, _) in LINKS.items():
                if a != u or self.link_down(a, p):
                    continue
                nd = d + self.link_cost(a, p)
                if nd < dist.get(n, 1e9):
                    dist[n], prev[n] = nd, u
                    heapq.heappush(pq, (nd, n))
        if dst not in dist:
            return None
        r = [dst]
        while r[-1] != src:
            r.append(prev[r[-1]])
        return r[::-1], dist[dst]

    def path_valid(self, path):
        return all(self.port_to(a, b) is not None
                   for a, b in zip(path, path[1:]))

    def path_cost(self, path):
        c = 0.0
        for a, b in zip(path, path[1:]):
            p = self.port_to(a, b)
            if p is None:
                return None
            c += self.link_cost(a, p)
        return c

    # ----------------------------------------------------- server selection
    def count_flows(self, sip):
        return sum(1 for f in self.flows.values() if f['server'] == sip)

    def pending_flows(self, sip):
        now = time.time()
        return sum(1 for f in self.flows.values()
                   if f['server'] == sip and now - f['t0'] < PENDING_WINDOW)

    def choose(self, cip):
        """Return (server ip, path) for a new connection, or None."""
        if self.policy == 'static':
            return STATIC_MAP.get(cip, '10.0.0.11'), list(STATIC_PATH)
        cands = []
        for sip in SERVERS:
            if not self.alive(sip):
                continue
            r = self.path(HOSTS[cip][0], HOSTS[sip][0])
            if not r:
                continue
            path, cost = r
            assigned = self.count_flows(sip)
            load = self.status(sip)['active'] + self.pending_flows(sip)
            weight = 20.0 / SERVER_CAP[sip]            # slower server = heavier
            sl = self.util.get(HOSTS[sip], 0.0)        # server access link load
            score = self.w_load * (load + 1) * weight + \
                self.w_net * (cost + 10.0 * sl)
            cands.append((sip, path, assigned, score))
        if not cands:
            return None
        if self.policy == 'rr':
            self.rr += 1
            c = cands[self.rr % len(cands)]
        elif self.policy == 'least':
            c = min(cands, key=lambda x: (x[2], x[0]))
        else:
            c = min(cands, key=lambda x: (x[3], x[0]))
        return c[0], c[1]

    # ------------------------------------------------- flow install / remove
    def install(self, cip, cport, sip, path):
        """Install forward and reverse rules along `path`; return the actions
        of the first hop (used to forward the triggering packet)."""
        force = self.policy == 'static'     # the baseline ignores link state
        n, first = len(path), None
        for i, dpid in enumerate(path):                        # client -> server
            dp = self.dps[dpid]
            p, o = dp.ofproto_parser, dp.ofproto
            out = HOSTS[sip][1] if i == n - 1 else \
                self.port_to(dpid, path[i + 1], force)
            m = p.OFPMatch(eth_type=0x0800, ip_proto=6, ipv4_src=cip,
                           ipv4_dst=VIP if i == 0 else sip,
                           tcp_src=cport, tcp_dst=SPORT)
            acts = []
            if i == 0:
                acts = [p.OFPActionSetField(ipv4_dst=sip),
                        p.OFPActionSetField(eth_dst=mac_of(sip))]
            acts.append(p.OFPActionOutput(out))
            if i == 0:
                first = acts
            self.add_flow(dp, 10, m, acts, idle=10,
                          flags=o.OFPFF_SEND_FLOW_REM if i == 0 else 0)
        rp = path[::-1]
        for i, dpid in enumerate(rp):                          # server -> client
            dp = self.dps[dpid]
            p = dp.ofproto_parser
            out = HOSTS[cip][1] if i == n - 1 else \
                self.port_to(dpid, rp[i + 1], force)
            m = p.OFPMatch(eth_type=0x0800, ip_proto=6,
                           ipv4_src=sip if i == 0 else VIP, ipv4_dst=cip,
                           tcp_src=SPORT, tcp_dst=cport)
            acts = []
            if i == 0:
                acts = [p.OFPActionSetField(ipv4_src=VIP),
                        p.OFPActionSetField(eth_src=VMAC)]
            acts.append(p.OFPActionOutput(out))
            self.add_flow(dp, 10, m, acts, idle=10)
        return first

    def delete_rules(self, dpid, cip, cport, sip):
        dp = self.dps.get(dpid)
        if dp is None:
            return
        p, o = dp.ofproto_parser, dp.ofproto
        for s, d, sp, dpt in [(cip, VIP, cport, SPORT), (cip, sip, cport, SPORT),
                              (VIP, cip, SPORT, cport), (sip, cip, SPORT, cport)]:
            m = p.OFPMatch(eth_type=0x0800, ip_proto=6, ipv4_src=s, ipv4_dst=d,
                           tcp_src=sp, tcp_dst=dpt)
            dp.send_msg(p.OFPFlowMod(datapath=dp, command=o.OFPFC_DELETE,
                                     out_port=o.OFPP_ANY, out_group=o.OFPG_ANY,
                                     match=m))

    # ---------------------------------------------------- dynamic rerouting
    def reroute_flow(self, key, new_path, reason):
        """Make-before-break: install the new path, then clear switches that
        are only on the old path, so the TCP connection survives."""
        cip, cport = key
        f = self.flows[key]
        old, sip = f['path'], f['server']
        self.install(cip, cport, sip, new_path)
        for dpid in old:
            if dpid not in new_path:
                self.delete_rules(dpid, cip, cport, sip)
        f['path'], f['moved_at'] = new_path, time.time()
        self.log_event('REROUTE', reason=reason, client='%s:%d' % key,
                       server=SERVERS[sip], old=old, new=new_path)

    def drop_flow(self, key, reason):
        cip, cport = key
        f = self.flows.pop(key)
        for dpid in f['path']:
            self.delete_rules(dpid, cip, cport, f['server'])
        self.log_event('DROP_FLOW', reason=reason, client='%s:%d' % key,
                       server=SERVERS[f['server']])

    def reroute_affected(self):
        """React to link or server failures for every active flow."""
        if self.policy == 'static':
            return                     # the baseline never adapts
        for key, f in list(self.flows.items()):
            sip = f['server']
            srv_ok, path_ok = self.alive(sip), self.path_valid(f['path'])
            if srv_ok and path_ok:
                continue
            if srv_ok:                              # path failed: same server
                r = self.path(HOSTS[key[0]][0], HOSTS[sip][0])
                if r:
                    self.reroute_flow(key, r[0], 'link failure')
                    continue
                self.drop_flow(key, 'no path')
            else:                                   # server failed: client retries
                self.drop_flow(key, 'server down')

    def rebalance(self):
        """Move at most one long-lived flow per tick to a clearly cheaper path."""
        if not self.rebalance_on:
            return
        now = time.time()
        for key, f in list(self.flows.items()):
            if now - f['moved_at'] < self.rebal_hold:
                continue
            sip = f['server']
            if not self.alive(sip):
                continue
            cur = self.path_cost(f['path'])
            r = self.path(HOSTS[key[0]][0], HOSTS[sip][0])
            if cur is None or not r:
                continue
            new, new_cost = r
            if new != f['path'] and new_cost < cur * self.rebal_margin:
                self.reroute_flow(key, new, 'congestion')
                return

    # ---------------------------------------------------- new connections
    @set_ev_cls(ofp_event.EventOFPPacketIn, MAIN_DISPATCHER)
    def packet_in(self, ev):
        try:
            self._packet_in(ev)
        except Exception as e:         # a bad packet must not kill the handler
            self.logger.error('packet_in error: %r', e)

    def _packet_in(self, ev):
        msg = ev.msg
        dp = msg.datapath
        pkt = packet.Packet(msg.data)
        ip = pkt.get_protocol(ipv4.ipv4)
        if not ip:
            return
        u = pkt.get_protocol(udp.udp)
        if u and ip.dst == REPORT_IP and u.dst_port == REPORT_PORT:
            payload = pkt.protocols[-1]
            if isinstance(payload, (bytes, bytearray)):
                self.handle_report(ip.src, bytes(payload))
            return
        t = pkt.get_protocol(tcp.tcp)
        if not t or ip.dst != VIP or t.dst_port != SPORT:
            return
        key = (ip.src, t.src_port)
        f = self.flows.get(key)
        if f is None:
            if not (t.bits & tcp.TCP_SYN):
                return                 # stray packet of an unknown connection
            c = self.choose(ip.src)
            if not c:
                self.log_event('NO_SERVER', client=ip.src)
                return
            sip, path = c
            now = time.time()
            f = self.flows[key] = {'server': sip, 'path': path,
                                   't0': now, 'moved_at': now}
            self.logger.info('SELECT %s:%d -> %s via %s [%s]', ip.src,
                             t.src_port, SERVERS[sip], path, self.policy)
        first = self.install(ip.src, t.src_port, f['server'], f['path'])
        dp.send_msg(dp.ofproto_parser.OFPPacketOut(
            datapath=dp, buffer_id=dp.ofproto.OFP_NO_BUFFER,
            in_port=msg.match['in_port'], actions=first, data=msg.data))

    @set_ev_cls(ofp_event.EventOFPFlowRemoved, MAIN_DISPATCHER)
    def flow_removed(self, ev):
        msg = ev.msg
        if msg.reason == msg.datapath.ofproto.OFPRR_IDLE_TIMEOUT:
            try:
                self.flows.pop((msg.match['ipv4_src'], msg.match['tcp_src']),
                               None)
            except KeyError:
                pass
