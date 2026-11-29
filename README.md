# Smart Content Delivery System (SDN + TCP sockets)

Multiple TCP content servers behind one virtual IP. A Ryu OpenFlow 1.3
controller selects a server and path per connection from live server health and
link load, and reroutes when a link or server fails. Built and tested in Mininet.

## Team
- ANIKET K B
- KAVANA RAO
- ATIT B SHETTY 
## Project overview

Smart Content Delivery System: three TCP content servers sit behind one virtual IP (10.0.0.100:8080). A Ryu (OpenFlow 1.3) controller decides which server and which path each new connection uses, based on server load and link usage, and reroutes traffic when a link or a server fails. Everything runs in Mininet on one machine.

## Deliverables

| Deliverable | Folder | What it contains |
| --- | --- | --- |
| D1 | root of the repo ([tag d1-submission](https://github.com/aniketkb28/smart-content-delivery-system/tree/d1-submission)) | Base system: raw socket server and client, Mininet topology, Ryu controller with round robin, least connections and aware policies, basic link and server failure demo |
| D2 | [d2/](https://github.com/aniketkb28/smart-content-delivery-system/tree/main/d2) ([tag d2-submission](https://github.com/aniketkb28/smart-content-delivery-system/tree/d2-submission)) | Final system: UDP load reports to the controller, link monitoring, static baseline policy, make-before-break rerouting, server failure detection, rebalancing, scripted experiments and analysis |

Reports: `docs/D1_report.pdf` and `docs/D2_report.pdf`.

## Quick start (D2)

```bash
cd d2
# terminal 1: controller first
./start_controller.sh aware          # static | rr | least | aware

# terminal 2: network
sudo mn -c && sudo python3 topo.py
# at the mininet> prompt
h1 python3 client.py 10
link s2 s4 down
link s2 s4 up
```

Experiments:

```bash
TIME_SCALE=0.25 POLICIES="aware" SCENARIOS="linkfail" ./run_experiments.sh 1   # short test
./run_experiments.sh 3
python3 analyze.py
```

The full step by step guide is in `d2/D2_GUIDE.txt` and the details of the design are in `d2/README.md`.

## Requirements

Ubuntu 20.04 or 22.04, Python 3, Mininet, Open vSwitch and Ryu (with `setuptools==58.0.0` and `eventlet==0.30.2`). Start the controller before Mininet and make it listen on port 6633.

## Repository layout

```
.
├── (D1 files)          D1 code and scripts
├── d2/                 D2 code, scripts, results and screenshots
├── docs/               D1 and D2 reports
└── README.md
```

## Architecture
- Topology: 3 clients (h1-h3), 4 switches (s1-s4), 3 servers (srv1-srv3)
- Two paths between s1 and s4: via s2 (10 Mbps, 5 ms) or via s3 (5 Mbps, 20 ms)
- Clients connect to VIP 10.0.0.100:8080; the controller rewrites headers to the chosen server
- Details: docs/architecture.md

## Files
| File | Purpose |
| --- | --- |
| topo.py | Mininet topology, starts servers |
| controller.py | Ryu controller (selection, monitoring, rerouting) |
| server.py | TCP content server (raw sockets, heartbeat) |
| client.py | TCP download client (raw sockets, retries) |
| start_controller.sh | Starts the controller with a chosen policy |

## Requirements
Ubuntu 22.04 (or 20.04), Python 3, Mininet, Open vSwitch, Ryu (see "Setup").

## Setup
    sudo apt install -y mininet openvswitch-switch iperf tcpdump
    pip3 install --user "setuptools==58.0.0" "eventlet==0.30.2" ryu
    echo 'export PATH=$PATH:$HOME/.local/bin' >> ~/.bashrc && source ~/.bashrc

## How to run
Terminal 1 (controller, policy = rr | least | aware):

    ./start_controller.sh aware

Terminal 2 (network; start the controller first):

    sudo mn -c
    sudo python3 topo.py

At the `mininet>` prompt:

    h1 python3 client.py 10

## Failure scenarios
    link s2 s4 down          # path failure
    link s2 s4 up
    srv1 pkill -f "server.py srv1"     # server crash (wait 15 s)
    srv1 python3 server.py srv1 > /tmp/srv1.log 2>&1 &

## Tests and results
See docs/test-cases.md and the results/ folder.

## Limitations
Single controller, 2 s polling interval, in-flight connections to a crashed server are lost.
