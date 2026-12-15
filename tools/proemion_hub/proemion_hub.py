#!/usr/bin/env python3
"""A CAN hub that speaks the Proemion CANlink byte protocol over TCP.

Every program that connects to the hub, and every CANlink device the hub connects to
with --upstream, is a node on one shared CAN bus: a frame from one node is sent to all
the others, never back to the node it came from.

To its clients the hub looks like a CANlink device, so any program that has a CANlink
driver, such as AgIsoStack++ with "--driver proemion --interface <hub>:30000", can join
the bus without changes. Like a CANlink, which gives each client its own port, the hub
accepts clients on ports 30000 to 30004 by default, but here they all share one bus and
any port takes any number of clients. The hub answers the bitrate commands itself and
keeps its own bitrate; it never passes a client's bitrate change on to a real device.

Programs built with ISOAgLib, such as the ISOtest tools, normally reach the bus through ISOAgLib's
CAN server. The hub also takes their place: such programs on this computer connect to it on
127.0.0.1, ports 36798 and 36799, as they would to the CAN server, and join the same bus.

Only the standard library is used. Python 3.8 or newer.

Do not link the same bus twice, for example two devices on the same wires or two hubs
that are upstream of each other: frames would then go round in a loop.
"""

import argparse
import asyncio
import logging
import socket
import struct
import sys
import time

DEFAULT_PORT = 30000

SOF_BYTE = 0x43
EOF_BYTE = 0x0D

COMMAND_CAN_11_BIT = 0x00
COMMAND_CAN_11_BIT_TIMESTAMP = 0x01
COMMAND_CAN_29_BIT = 0x02
COMMAND_CAN_29_BIT_TIMESTAMP = 0x03
COMMAND_GET_BITRATE = 0x56
COMMAND_SET_BITRATE = 0x57

CAN_FRAME_COMMANDS = (
    COMMAND_CAN_11_BIT,
    COMMAND_CAN_11_BIT_TIMESTAMP,
    COMMAND_CAN_29_BIT,
    COMMAND_CAN_29_BIT_TIMESTAMP,
)

BITRATE_KEYS = {
    10: 0x00,
    20: 0x01,
    50: 0x02,
    100: 0xFE,
    125: 0x03,
    250: 0x04,
    500: 0x05,
    800: 0x06,
    1000: 0x07,
}

# A node whose unsent data grows past this is too slow to keep up with the bus
MAX_WRITE_BUFFER_BYTES = 256 * 1024

BITRATE_REPLY_TIMEOUT_S = 1.5
FIRST_RECONNECT_DELAY_S = 1.0
MAX_RECONNECT_DELAY_S = 3.0
CONNECT_TIMEOUT_S = 3.0

# ISOAgLib's CAN server protocol, from its can_server_interface.h: a command and a data connection, both
# carrying 32-byte transferBuf_s structures, little endian
ISOAGLIB_COMMAND_PORT = 36798
ISOAGLIB_DATA_PORT = 36799
ISOAGLIB_TRANSFER_SIZE = 32
ISOAGLIB_ACKNOWLEDGE = 1
ISOAGLIB_DEREGISTER = 11
ISOAGLIB_INIT = 20
ISOAGLIB_QUERY_LOCK = 42
ISOAGLIB_SEND_DELAY = 60
ISOAGLIB_DATA = 70
# The acknowledge's content: an error value, which is 0 for success, or the reply to the command
ISOAGLIB_ACKNOWLEDGE_CONTENT = {ISOAGLIB_SEND_DELAY: 2, ISOAGLIB_QUERY_LOCK: 3}
# Command, then the CAN message (ID, extended or not, length, data), bus, message object and send time
ISOAGLIB_FRAME = struct.Struct("<H2xIii8sBB2xi")
# The programs take the earlier of the send time and their own clock as the time of a frame, so this makes them
# use their own clock, which the hub does not know
ISOAGLIB_NO_SEND_TIME = 0x7FFFFFFF

log = logging.getLogger("proemion_hub")


def checksum(data):
    """XOR of all bytes, as the CANlink protocol uses."""
    result = 0
    for byte in data:
        result ^= byte
    return result


def create_pdu(command, data=b""):
    """Builds a message: SOF, length of command and data, command, data, checksum, EOF."""
    pdu = bytearray((SOF_BYTE, 1 + len(data), command))
    pdu += data
    pdu.append(checksum(pdu))
    pdu.append(EOF_BYTE)
    return bytes(pdu)


class PduParser:
    """Splits a TCP byte stream into messages, skipping bytes that do not form a valid one."""

    def __init__(self, name):
        self.name = name
        self.buffer = bytearray()

    def feed(self, data):
        self.buffer += data
        pdus = []
        while self.buffer:
            start = self.buffer.find(SOF_BYTE)
            if start < 0:
                self.buffer.clear()
                break
            if start > 0:
                del self.buffer[:start]
            if len(self.buffer) < 2:
                break
            total_length = self.buffer[1] + 4
            if len(self.buffer) < total_length:
                break
            if self.buffer[total_length - 1] != EOF_BYTE:
                del self.buffer[0]
                continue
            if checksum(self.buffer[: total_length - 2]) != self.buffer[total_length - 2]:
                log.warning("%s: invalid message checksum", self.name)
                del self.buffer[0]
                continue
            pdus.append(bytes(self.buffer[:total_length]))
            del self.buffer[:total_length]
        return pdus


def decode_frame(pdu):
    """Returns the identifier, whether it is extended, and the data of a CAN frame message."""
    command = pdu[2]
    extended = command in (COMMAND_CAN_29_BIT, COMMAND_CAN_29_BIT_TIMESTAMP)
    id_length = 4 if extended else 2
    timestamp_length = 4 if command in (COMMAND_CAN_11_BIT_TIMESTAMP, COMMAND_CAN_29_BIT_TIMESTAMP) else 0
    identifier = int.from_bytes(pdu[3 : 3 + id_length], "big") & (0x1FFFFFFF if extended else 0x7FF)
    data_end = 3 + pdu[1] - 1 - timestamp_length
    return identifier, extended, pdu[3 + id_length : data_end]


def encode_frame(identifier, extended, data):
    """Builds a CAN frame message."""
    if extended:
        return create_pdu(COMMAND_CAN_29_BIT, (identifier & 0x1FFFFFFF).to_bytes(4, "big") + data)
    return create_pdu(COMMAND_CAN_11_BIT, (identifier & 0x7FF).to_bytes(2, "big") + data)


def describe_frame(pdu):
    """A candump-like text of a CAN frame message, for verbose logging."""
    identifier, extended, data = decode_frame(pdu)
    id_text = "%08X" % identifier if extended else "%03X" % identifier
    return "%s [%d] %s" % (id_text, len(data), data.hex(" ").upper())


class Node:
    """One member of the bus: a connected client or an upstream device."""

    def __init__(self, hub, name):
        self.hub = hub
        self.name = name
        self.writer = None
        self.frames_in = 0
        self.frames_out = 0

    @property
    def connected(self):
        return self.writer is not None and not self.writer.is_closing()

    def send(self, pdu):
        if not self.connected:
            return
        if self.writer.transport.get_write_buffer_size() > MAX_WRITE_BUFFER_BYTES:
            log.warning("%s: cannot keep up with the bus, disconnecting it", self.name)
            self.writer.close()
            return
        self.writer.write(pdu)

    def send_frame(self, pdu):
        if self.connected:
            self.frames_out += 1
            self.send(pdu)

    def handle_frame(self, pdu):
        self.frames_in += 1
        if log.isEnabledFor(logging.DEBUG):
            log.debug("%s -> %s", self.name, describe_frame(pdu))
        self.hub.publish(pdu, self)


class ClientNode(Node):
    """A program connected to the hub. To it, the hub is a CANlink device."""

    def handle_pdu(self, pdu):
        command = pdu[2]
        if command in CAN_FRAME_COMMANDS:
            self.handle_frame(pdu)
        elif command == COMMAND_GET_BITRATE:
            self.send(create_pdu(COMMAND_GET_BITRATE, bytes((self.hub.bitrate_key,))))
        elif command == COMMAND_SET_BITRATE:
            requested = pdu[3] if pdu[1] >= 2 else None
            if requested != self.hub.bitrate_key:
                log.warning(
                    "%s: asked for bitrate key %s, but the hub runs at %d kbit/s",
                    self.name,
                    "none" if requested is None else "0x%02X" % requested,
                    self.hub.bitrate_kbit,
                )
            # The reply reports the bitrate the bus really has, so a client that wanted another one can tell
            self.send(create_pdu(COMMAND_SET_BITRATE, bytes((self.hub.bitrate_key,))))
        else:
            log.info("%s: ignoring command 0x%02X: %s", self.name, command, pdu.hex(" ").upper())


class IsoAgLibNode(Node):
    """A program built with ISOAgLib, connected to the hub as to ISOAgLib's CAN server."""

    def __init__(self, hub, name, bus):
        super().__init__(hub, name)
        self.bus = bus
        self.other_bus_reported = False

    def send_frame(self, pdu):
        if self.connected:
            identifier, extended, data = decode_frame(pdu)
            self.frames_out += 1
            message = (identifier, int(extended), len(data), data.ljust(8, b"\0"))
            self.send(ISOAGLIB_FRAME.pack(ISOAGLIB_DATA, *message, self.bus, 0, ISOAGLIB_NO_SEND_TIME))

    def handle_transfer(self, buffer):
        command, identifier, extended, length, data, bus, _, _ = ISOAGLIB_FRAME.unpack(buffer)
        if command != ISOAGLIB_DATA:
            return
        if bus != self.bus:
            if not self.other_bus_reported:
                log.warning("%s: ignoring its frames on bus %d, only bus %d is the hub", self.name, bus, self.bus)
                self.other_bus_reported = True
            return
        self.handle_frame(encode_frame(identifier, extended != 0, data[: max(0, min(length, 8))]))


class UpstreamNode(Node):
    """A CANlink device, or another hub, that the hub connects to and keeps connected."""

    def __init__(self, hub, host, port):
        super().__init__(hub, "upstream %s:%d" % (host, port))
        self.host = host
        self.port = port
        self.bitrate_confirmed = None
        self.set_sent = False

    async def run(self):
        delay = FIRST_RECONNECT_DELAY_S
        while True:
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(self.host, self.port), CONNECT_TIMEOUT_S
                )
            except (OSError, asyncio.TimeoutError) as error:
                log.warning("%s: cannot connect (%s), retrying in %.0f s", self.name, error or "timed out", delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, MAX_RECONNECT_DELAY_S)
                continue

            delay = FIRST_RECONNECT_DELAY_S
            set_nodelay(writer)
            self.writer = writer
            log.info("%s: connected", self.name)
            await self.serve(reader)
            self.writer = None
            writer.close()
            log.warning("%s: connection lost, reconnecting", self.name)
            await asyncio.sleep(delay)

    async def serve(self, reader):
        parser = PduParser(self.name)
        self.bitrate_confirmed = None
        self.set_sent = False
        self.send(create_pdu(COMMAND_GET_BITRATE))
        bitrate_deadline = time.monotonic() + BITRATE_REPLY_TIMEOUT_S

        while self.connected:
            timeout = None
            if self.bitrate_confirmed is None:
                timeout = max(0.0, bitrate_deadline - time.monotonic())
            try:
                data = await asyncio.wait_for(reader.read(4096), timeout)
            except asyncio.TimeoutError:
                if not self.set_sent:
                    log.warning("%s: no reply to the bitrate request, setting %d kbit/s", self.name, self.hub.bitrate_kbit)
                    self.set_bitrate()
                    bitrate_deadline = time.monotonic() + BITRATE_REPLY_TIMEOUT_S
                else:
                    log.warning("%s: did not confirm the bitrate, forwarding its frames anyway", self.name)
                    self.bitrate_confirmed = False
                continue
            except OSError as error:
                log.warning("%s: %s", self.name, error)
                return
            if not data:
                return
            for pdu in parser.feed(data):
                self.handle_pdu(pdu)

    def set_bitrate(self):
        self.set_sent = True
        self.send(create_pdu(COMMAND_SET_BITRATE, bytes((self.hub.bitrate_key,))))

    def handle_pdu(self, pdu):
        command = pdu[2]
        if command in CAN_FRAME_COMMANDS:
            self.handle_frame(pdu)
        elif command in (COMMAND_GET_BITRATE, COMMAND_SET_BITRATE) and pdu[1] >= 2:
            key = pdu[3]
            if key == self.hub.bitrate_key:
                if self.bitrate_confirmed is not True:
                    log.info("%s: bitrate is %d kbit/s", self.name, self.hub.bitrate_kbit)
                self.bitrate_confirmed = True
            elif not self.set_sent:
                log.info("%s: bitrate key is 0x%02X, changing it to %d kbit/s", self.name, key, self.hub.bitrate_kbit)
                self.set_bitrate()
            else:
                log.error("%s: reports bitrate key 0x%02X after being set to %d kbit/s", self.name, key, self.hub.bitrate_kbit)
                self.bitrate_confirmed = False
        else:
            log.info("%s: ignoring command 0x%02X: %s", self.name, command, pdu.hex(" ").upper())


def get_local_addresses():
    """The IPv4 addresses other computers can reach this one on, the one with the default route first."""
    addresses = []
    # Connecting a UDP socket sends nothing, but picks the address of the interface with the default route
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))
        addresses.append(probe.getsockname()[0])
    except OSError:
        pass
    finally:
        probe.close()
    # Windows lists every adapter for the host name. Linux often lists only 127.0.1.1, which is filtered out below.
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addresses.append(info[4][0])
    except OSError:
        pass
    result = []
    for address in addresses:
        # 169.254.x.x is what an adapter gives itself when it has no network
        unreachable = address.startswith(("127.", "169.254.")) or address == "0.0.0.0"
        if not unreachable and address not in result:
            result.append(address)
    return result


def set_nodelay(writer):
    sock = writer.get_extra_info("socket")
    if sock is not None:
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass


class Hub:
    def __init__(self, bitrate_kbit):
        self.bitrate_kbit = bitrate_kbit
        self.bitrate_key = BITRATE_KEYS[bitrate_kbit]
        self.nodes = []
        self.next_client_number = 1
        self.isoaglib_bus = 0

    def publish(self, pdu, source):
        for node in self.nodes:
            if node is not source:
                node.send_frame(pdu)

    async def handle_client(self, reader, writer):
        peer = writer.get_extra_info("peername")
        node = ClientNode(self, "client %d (%s:%d)" % (self.next_client_number, peer[0], peer[1]))
        self.next_client_number += 1
        set_nodelay(writer)
        node.writer = writer
        self.nodes.append(node)
        log.info("%s: connected, %d nodes on the bus", node.name, len(self.nodes))

        parser = PduParser(node.name)
        try:
            while node.connected:
                data = await reader.read(4096)
                if not data:
                    break
                for pdu in parser.feed(data):
                    node.handle_pdu(pdu)
        except OSError as error:
            log.info("%s: %s", node.name, error)
        finally:
            self.nodes.remove(node)
            writer.close()
            log.info(
                "%s: disconnected after %d frames in and %d out, %d nodes on the bus",
                node.name,
                node.frames_in,
                node.frames_out,
                len(self.nodes),
            )

    async def handle_isoaglib_command(self, reader, writer):
        """Acknowledges an ISOAgLib program's commands. The hub has one bus with no filters, so it only logs them."""
        peer = writer.get_extra_info("peername")
        try:
            while True:
                buffer = await reader.readexactly(ISOAGLIB_TRANSFER_SIZE)
                command = struct.unpack_from("<H", buffer)[0]
                if command == ISOAGLIB_DEREGISTER:
                    # ISOAgLib's CAN server closes the connection instead of acknowledging this
                    break
                if command == ISOAGLIB_INIT:
                    bus, bitrate = struct.unpack_from("<B", buffer, 4)[0], struct.unpack_from("<H", buffer, 16)[0]
                    log.info("ISOAgLib program (%s:%d): opened bus %d at %d kbit/s", peer[0], peer[1], bus, bitrate)
                content = ISOAGLIB_ACKNOWLEDGE_CONTENT.get(command, 0)
                writer.write(struct.pack("<H2xii20x", ISOAGLIB_ACKNOWLEDGE, content, 0))
                await writer.drain()
        except (asyncio.IncompleteReadError, OSError):
            pass
        finally:
            writer.close()

    async def handle_isoaglib_data(self, reader, writer):
        peer = writer.get_extra_info("peername")
        name = "ISOAgLib client %d (%s:%d)" % (self.next_client_number, peer[0], peer[1])
        node = IsoAgLibNode(self, name, self.isoaglib_bus)
        self.next_client_number += 1
        set_nodelay(writer)
        node.writer = writer
        self.nodes.append(node)
        log.info("%s: connected, %d nodes on the bus", node.name, len(self.nodes))
        try:
            while node.connected:
                node.handle_transfer(await reader.readexactly(ISOAGLIB_TRANSFER_SIZE))
        except (asyncio.IncompleteReadError, OSError):
            pass
        finally:
            self.nodes.remove(node)
            writer.close()
            log.info(
                "%s: disconnected after %d frames in and %d out, %d nodes on the bus",
                node.name,
                node.frames_in,
                node.frames_out,
                len(self.nodes),
            )

    async def report_statistics(self, interval):
        last = {}
        while True:
            await asyncio.sleep(interval)
            for node in self.nodes:
                counts = (node.frames_in, node.frames_out)
                if last.get(node) != counts:
                    log.info("%s: %d frames in, %d out", node.name, *counts)
                    last[node] = counts


def parse_address(text, default_host):
    host, separator, port = text.rpartition(":")
    if not separator:
        return text, DEFAULT_PORT
    return (host or default_host), int(port)


async def main(arguments):
    hub = Hub(arguments.bitrate)

    listen_host, first_port = parse_address(arguments.listen, "0.0.0.0")
    ports = range(first_port, first_port + arguments.ports)
    servers = []
    for port in ports:
        try:
            servers.append(await asyncio.start_server(hub.handle_client, listen_host, port))
        except OSError as error:
            log.error("Cannot listen on port %d: %s", port, error)
    if not servers:
        return
    listening = [server.sockets[0].getsockname()[1] for server in servers]
    port_text = ", ".join(str(port) for port in listening)
    log.info("Listening on %s port %s at %d kbit/s, all on one bus", listen_host or "0.0.0.0", port_text, hub.bitrate_kbit)
    if listen_host in ("0.0.0.0", "::", ""):
        log.info("Clients can connect to any of (any of the ports above works):")
        for address in [socket.gethostname()] + get_local_addresses():
            log.info("    --interface %s:%d", address, listening[0])

    if not arguments.no_isoaglib:
        hub.isoaglib_bus = arguments.isoaglib_bus
        try:
            # The programs connect to 127.0.0.1 only
            servers.append(await asyncio.start_server(hub.handle_isoaglib_command, "127.0.0.1", ISOAGLIB_COMMAND_PORT))
            servers.append(await asyncio.start_server(hub.handle_isoaglib_data, "127.0.0.1", ISOAGLIB_DATA_PORT))
            log.info(
                "ISOAgLib programs on this computer join as bus %d, on 127.0.0.1 ports %d and %d",
                hub.isoaglib_bus,
                ISOAGLIB_COMMAND_PORT,
                ISOAGLIB_DATA_PORT,
            )
        except OSError as error:
            log.warning(
                "Cannot take ISOAgLib's CAN server ports %d and %d (%s), is a CAN server running?",
                ISOAGLIB_COMMAND_PORT,
                ISOAGLIB_DATA_PORT,
                error,
            )

    tasks = []
    upstream_hosts = [parse_address(upstream, "")[0] for upstream in arguments.upstream]
    for host in sorted(set(upstream_hosts)):
        if upstream_hosts.count(host) > 1:
            # A CANlink passes the frames from each port to its other ports, so they would come straight back
            log.warning("%s is upstream on more than one port: frames will go round in a loop", host)
    for upstream in arguments.upstream:
        host, port = parse_address(upstream, "")
        node = UpstreamNode(hub, host, port)
        hub.nodes.append(node)
        tasks.append(asyncio.ensure_future(node.run()))
    if arguments.stats > 0:
        tasks.append(asyncio.ensure_future(hub.report_statistics(arguments.stats)))

    await asyncio.gather(*(server.serve_forever() for server in servers))


def parse_arguments(argv):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--listen",
        default="0.0.0.0:%d" % DEFAULT_PORT,
        help="address and first port to accept clients on (default: %(default)s)",
    )
    parser.add_argument(
        "--ports",
        type=int,
        default=5,
        metavar="COUNT",
        help="how many consecutive ports to accept clients on, like a CANlink that gives each client its own "
        "port; all of them are the same bus (default: %(default)s)",
    )
    parser.add_argument(
        "--upstream",
        action="append",
        default=[],
        metavar="HOST[:PORT]",
        help="a CANlink device or another hub to join to the bus, can be given more than once (default port %d)"
        % DEFAULT_PORT,
    )
    parser.add_argument(
        "--bitrate",
        type=int,
        default=250,
        choices=sorted(BITRATE_KEYS),
        help="bitrate in kbit/s, set on upstream devices and reported to clients (default: %(default)s)",
    )
    parser.add_argument(
        "--stats",
        type=float,
        default=30,
        metavar="SECONDS",
        help="log frame counts this often, 0 to turn off (default: %(default)s)",
    )
    parser.add_argument(
        "--no-isoaglib",
        action="store_true",
        help="do not take the place of ISOAgLib's CAN server for programs on this computer",
    )
    parser.add_argument(
        "--isoaglib-bus",
        type=int,
        default=0,
        metavar="BUS",
        help="the bus number the ISOAgLib programs use for the hub's bus (default: %(default)s)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="log every frame")
    return parser.parse_args(argv)


if __name__ == "__main__":
    args = parse_arguments(sys.argv[1:])
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        asyncio.run(main(args))
    except KeyboardInterrupt:
        pass
