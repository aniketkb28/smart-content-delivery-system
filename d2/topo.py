#!/usr/bin/env python3
"""
Mininet topology for the Smart Content Delivery System.

        h1 h2 h3 (clients)
            |
           [s1]---- s2 (10 Mbps, 5 ms) ----+
            +------ s3 ( 5 Mbps, 20 ms) ---[s4]--- srv1 (20 Mbps)
                                                  srv2 (10 Mbps)
                                                  srv3 ( 5 Mbps)

Run it directly for an interactive CLI:   sudo python3 topo.py
experiment.py imports build() to run scripted experiments.
Start the Ryu controller FIRST (it must listen on CONTROLLER_PORT).
"""
import os
import sys

from mininet.cli import CLI
from mininet.link import TCLink
from mininet.log import setLogLevel
from mininet.net import Mininet
from mininet.node import OVSSwitch, RemoteController

HERE = os.path.dirname(os.path.abspath(__file__))
VIP, VMAC = '10.0.0.100', '00:00:00:00:00:64'          # service address
REPORT_IP, REPORT_MAC = '10.0.0.200', '00:00:00:00:00:c8'   # load-report sink
CONTROLLER_IP = os.environ.get('CONTROLLER_IP', '127.0.0.1')
CONTROLLER_PORT = int(os.environ.get('CONTROLLER_PORT', '6633'))


def start_server(net, name):
    """Start (or restart) a content server process on host <name>."""
    host = net.get(name)
    log = open(f'/tmp/{name}.log', 'w')
    proc = host.popen(['python3', os.path.join(HERE, 'server.py'), name],
                      stdout=log, stderr=log)
    net.srv_procs[name] = proc
    return proc


def build(start_servers=True):
    net = Mininet(controller=None, switch=OVSSwitch, link=TCLink,
                  autoSetMacs=False)
    net.addController('c0', controller=RemoteController,
                      ip=CONTROLLER_IP, port=CONTROLLER_PORT)
    s = {i: net.addSwitch(f's{i}', protocols='OpenFlow13',
                          dpid=f'{i:016x}', failMode='secure')
         for i in range(1, 5)}
    # MACs are derived from the IP's last octet; controller.py relies on this.
    clients = [net.addHost(f'h{i}', ip=f'10.0.0.{i}/24',
                           mac=f'00:00:00:00:00:{i:02x}') for i in (1, 2, 3)]
    servers = [net.addHost(f'srv{i}', ip=f'10.0.0.{10 + i}/24',
                           mac=f'00:00:00:00:00:{10 + i:02x}') for i in (1, 2, 3)]

    for i, h in enumerate(clients, 1):
        net.addLink(h, s[1], port2=i, bw=100)
    net.addLink(s[1], s[2], port1=4, port2=1, bw=10, delay='5ms')
    net.addLink(s[1], s[3], port1=5, port2=1, bw=5, delay='20ms')
    net.addLink(s[2], s[4], port1=2, port2=1, bw=10, delay='5ms')
    net.addLink(s[3], s[4], port1=2, port2=2, bw=5, delay='20ms')
    for srv, bw, port in zip(servers, (20, 10, 5), (3, 4, 5)):
        net.addLink(srv, s[4], port2=port, bw=bw)

    net.start()
    net.waitConnected()
    net.staticArp()                        # real hosts know each other
    for h in clients:                      # clients resolve the VIP to a fake MAC
        h.cmd(f'arp -s {VIP} {VMAC}')
    for srv in servers:                    # servers send load reports to a fake sink
        srv.cmd(f'arp -s {REPORT_IP} {REPORT_MAC}')
    net.srv_procs = {}
    if start_servers:
        for srv in servers:
            start_server(net, srv.name)
    return net


if __name__ == '__main__':
    setLogLevel('info')
    network = build()
    CLI(network)
    for p in network.srv_procs.values():
        p.terminate()
    network.stop()
