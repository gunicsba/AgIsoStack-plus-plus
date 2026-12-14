# Proemion CANlink hub

`proemion_hub.py` is a CAN bus over TCP. Programs connect to it as if it were a
Proemion CANlink Wifi-CAN device, and the hub can itself connect to real CANlink
devices. Every frame from one of them goes to all the others, like on a real bus.

Python 3.8 or newer, standard library only. It runs on Linux and Windows.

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
| `--listen HOST:PORT` | `0.0.0.0:30000` | Where clients connect |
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

## How it behaves

- A frame is sent to every other node, never back to the one that sent it.
- The hub answers the bitrate commands itself. A client asking for another
  bitrate gets the hub's bitrate in the reply, and nothing is passed on to the
  upstream devices.
- On connecting to an upstream device, the hub reads its bitrate and sets it if
  it differs. A lost connection is retried every 1 to 3 seconds.
- A client that cannot keep up, so that more than 256 KiB waits to be sent to
  it, is disconnected instead of slowing down the others.

Do not link the same bus twice, such as two devices on the same wires, or two
hubs that are each other's upstream. Frames would go round in a loop.
