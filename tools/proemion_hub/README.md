# Proemion CANlink hub

`proemion_hub.py` is a CAN bus over TCP. Programs connect to it as if it were a
Proemion CANlink Wifi-CAN device, and the hub can itself connect to real CANlink
devices. Every frame from one of them goes to all the others, like on a real bus.
`proemion_client.py` joins a Linux CAN interface, such as `vcan0`, to the hub.

Python 3.8 or newer, standard library only. The hub runs on Linux and Windows,
the client on Linux.

## Running it

Hub only, so programs can talk to each other:

```bash
python3 proemion_hub.py
```

On start, the hub lists the computer name and the IP addresses clients can use
in `--interface`, such as:

```
INFO Clients can connect to any of:
INFO     --interface tractor-pc:30000
INFO     --interface 192.168.1.145:30000
```

Hub joined to a CANlink device on the implement bus:

```bash
python3 proemion_hub.py --upstream 192.168.1.50
```

Options:

| Option | Default | Meaning |
|---|---|---|
| `--listen HOST:PORT` | `0.0.0.0:30000` | Where clients connect, and the first port |
| `--ports COUNT` | `5` | How many consecutive ports to accept clients on, so 30000 to 30004 by default |
| `--upstream HOST[:PORT]` | none | A CANlink device or another hub to join to the bus. Can be given more than once. Port 30000 if left out. |
| `--bitrate KBIT` | `250` | Set on upstream devices and reported to clients |
| `--stats SECONDS` | `30` | How often to log frame counts, `0` for never |
| `-v` | off | Log every frame |

## Connecting programs

AgIsoStack++ programs use the Proemion driver with the hub's address:

```bash
./DiagnosticProtocolExample --driver proemion --interface 192.168.1.10:30000
```

Each program, on Windows, Linux or Android, is then one node on the bus.

## Joining a Linux CAN interface

`proemion_client.py` joins a SocketCAN interface to the hub, so every program
using that interface on a Linux computer is on the hub's bus. The interface can
be a virtual `vcan` or a real adapter. It runs on Linux only and needs no root;
only creating a `vcan` interface does.

```bash
python3 proemion_client.py 192.168.1.10            # joins vcan0
python3 proemion_client.py 192.168.1.10 --can can0
```

| Option | Default | Meaning |
|---|---|---|
| `HUB[:PORT]` | | The hub's computer name or IP address, port 30000 if left out |
| `--can NAME` | `vcan0` | The CAN interface to join |
| `--stats SECONDS` | `30` | How often to log frame counts, `0` for never |
| `-v` | off | Log every frame |

The client reconnects by itself when the hub restarts. Frames on the CAN
interface are dropped while there is no hub. Remote and error frames are not
sent to the hub, as the CANlink protocol has no way to carry them. When a real
adapter's transmit queue is full, a frame from the hub is retried for 100 ms
and then dropped, which is logged.

## How it behaves

- A CANlink takes one client per port, so several programs use ports 30000,
  30001 and so on. The hub accepts clients on the same ports, so those settings
  work unchanged, but every port is the same bus and takes any number of clients.
- A frame is sent to every other node, never back to the one that sent it.
- The hub answers the bitrate commands itself. A client asking for another
  bitrate gets the hub's bitrate in the reply, and nothing is passed on to the
  upstream devices.
- On connecting to an upstream device, the hub reads its bitrate and sets it if
  it differs. A lost connection is retried every 1 to 3 seconds.
- A client that cannot keep up, so that more than 256 KiB waits to be sent to
  it, is disconnected instead of slowing down the others.

Do not link the same bus twice, such as two devices on the same wires, two
hubs that are each other's upstream, or two ports of the same CANlink as
upstreams. A CANlink passes the frames from each port to its other ports, like
the hub does, so frames would go round in a loop. The hub warns about the last
case on start.
