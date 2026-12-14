#!/usr/bin/env python3
"""Joins a Linux CAN interface (vcan0 by default) to a proemion_hub.py hub.

Every frame on the CAN interface is sent to the hub, and every frame the hub sends is
written to the CAN interface, so the programs on this computer and the hub's other
nodes are on one bus. The interface can be a virtual vcan or a real adapter.

Linux only, standard library only. Python 3.8 or newer.

Example:
    python3 proemion_client.py 192.168.1.145
    python3 proemion_client.py tractor-pc:30000 --can can0

Do not join a bus to the hub twice, for example with this client and with the hub's
--upstream pointing at a CANlink on the same wires: frames would go round in a loop.
"""

import argparse
import asyncio
import errno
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

BITRATE_NAMES = {
    0x00: "10 kbit/s",
    0x01: "20 kbit/s",
    0x02: "50 kbit/s",
    0xFE: "100 kbit/s",
    0x03: "125 kbit/s",
    0x04: "250 kbit/s",
    0x05: "500 kbit/s",
    0x06: "800 kbit/s",
    0x07: "1 Mbit/s",
}

# struct can_frame from <linux/can.h>: 32-bit ID with flags, length, 3 padding bytes, 8 data bytes
CAN_FRAME = struct.Struct("=IB3x8s")
CAN_EFF_FLAG = 0x80000000
CAN_RTR_FLAG = 0x40000000
CAN_ERR_FLAG = 0x20000000
CAN_EFF_MASK = 0x1FFFFFFF
CAN_SFF_MASK = 0x000007FF

# A real adapter refuses frames while its transmit queue is full, so a frame is retried for this long
CAN_SEND_RETRY_S = 0.1

FIRST_RECONNECT_DELAY_S = 1.0
MAX_RECONNECT_DELAY_S = 3.0
CONNECT_TIMEOUT_S = 3.0

log = logging.getLogger("proemion_client")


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

    def __init__(self):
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
                log.warning("Invalid message checksum from the hub")
                del self.buffer[0]
                continue
            pdus.append(bytes(self.buffer[:total_length]))
            del self.buffer[:total_length]
        return pdus


def pdu_to_can_frame(pdu):
    """Converts a CAN frame message from the hub to a SocketCAN frame, or None if it is not one."""
    command = pdu[2]
    if command in (COMMAND_CAN_11_BIT, COMMAND_CAN_11_BIT_TIMESTAMP):
        id_length, extended = 2, False
    elif command in (COMMAND_CAN_29_BIT, COMMAND_CAN_29_BIT_TIMESTAMP):
        id_length, extended = 4, True
    else:
        return None
    timestamp_length = 4 if command in (COMMAND_CAN_11_BIT_TIMESTAMP, COMMAND_CAN_29_BIT_TIMESTAMP) else 0
    data_length = pdu[1] - 1 - id_length - timestamp_length
    if not 0 <= data_length <= 8:
        return None
    identifier = int.from_bytes(pdu[3 : 3 + id_length], "big")
    data = pdu[3 + id_length : 3 + id_length + data_length]
    if extended:
        can_id = (identifier & CAN_EFF_MASK) | CAN_EFF_FLAG
    else:
        can_id = identifier & CAN_SFF_MASK
    return CAN_FRAME.pack(can_id, data_length, data.ljust(8, b"\x00"))


def can_frame_to_pdu(frame):
    """Converts a SocketCAN frame to a CAN frame message for the hub, or None if it cannot be sent."""
    can_id, length, data = CAN_FRAME.unpack(frame[: CAN_FRAME.size])
    if can_id & (CAN_RTR_FLAG | CAN_ERR_FLAG):
        # The CANlink protocol has no remote frames, and error frames are not bus traffic
        return None
    length = min(length, 8)
    if can_id & CAN_EFF_FLAG:
        return create_pdu(COMMAND_CAN_29_BIT, (can_id & CAN_EFF_MASK).to_bytes(4, "big") + data[:length])
    return create_pdu(COMMAND_CAN_11_BIT, (can_id & CAN_SFF_MASK).to_bytes(2, "big") + data[:length])


def describe_can_frame(frame):
    """A candump-like text of a SocketCAN frame, for verbose logging."""
    can_id, length, data = CAN_FRAME.unpack(frame[: CAN_FRAME.size])
    if can_id & CAN_EFF_FLAG:
        id_text = "%08X" % (can_id & CAN_EFF_MASK)
    else:
        id_text = "%03X" % (can_id & CAN_SFF_MASK)
    return "%s [%d] %s" % (id_text, length, data[: min(length, 8)].hex(" ").upper())


def open_can_socket(interface):
    """Opens a raw CAN socket on the interface. It does not receive the frames it sends itself."""
    can_socket = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
    try:
        can_socket.bind((interface,))
    except OSError:
        can_socket.close()
        raise
    can_socket.setblocking(False)
    return can_socket


class Client:
    def __init__(self, can_socket, can_name, host, port):
        self.can_socket = can_socket
        self.can_name = can_name
        self.host = host
        self.port = port
        self.writer = None
        self.to_hub = 0
        self.from_hub = 0
        self.dropped = 0
        self.not_sendable = 0

    @property
    def connected(self):
        return self.writer is not None and not self.writer.is_closing()

    async def run(self):
        loop = asyncio.get_running_loop()
        can_task = asyncio.ensure_future(self.read_can())
        delay = FIRST_RECONNECT_DELAY_S
        try:
            while True:
                try:
                    reader, writer = await asyncio.wait_for(
                        asyncio.open_connection(self.host, self.port), CONNECT_TIMEOUT_S
                    )
                except (OSError, asyncio.TimeoutError) as error:
                    log.warning(
                        "Cannot connect to the hub at %s:%d (%s), retrying in %.0f s",
                        self.host,
                        self.port,
                        error or "timed out",
                        delay,
                    )
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, MAX_RECONNECT_DELAY_S)
                    continue

                delay = FIRST_RECONNECT_DELAY_S
                sock = writer.get_extra_info("socket")
                if sock is not None:
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.writer = writer
                log.info("Connected to the hub at %s:%d, joining it to %s", self.host, self.port, self.can_name)
                writer.write(create_pdu(COMMAND_GET_BITRATE))
                await self.read_hub(reader, loop)
                self.writer = None
                writer.close()
                log.warning("Connection to the hub lost, reconnecting")
                await asyncio.sleep(delay)
        finally:
            can_task.cancel()

    async def read_can(self):
        """Sends every frame from the CAN interface to the hub. Frames are dropped while there is no hub."""
        loop = asyncio.get_running_loop()
        while True:
            frame = await loop.sock_recv(self.can_socket, 72)
            if len(frame) < CAN_FRAME.size:
                continue
            pdu = can_frame_to_pdu(frame)
            if pdu is None:
                self.not_sendable += 1
                continue
            if self.connected:
                if log.isEnabledFor(logging.DEBUG):
                    log.debug("%s -> hub: %s", self.can_name, describe_can_frame(frame))
                self.writer.write(pdu)
                self.to_hub += 1

    async def read_hub(self, reader, loop):
        parser = PduParser()
        while self.connected:
            try:
                data = await reader.read(4096)
            except OSError as error:
                log.warning("%s", error)
                return
            if not data:
                return
            for pdu in parser.feed(data):
                command = pdu[2]
                if command in (COMMAND_GET_BITRATE, COMMAND_SET_BITRATE):
                    if pdu[1] >= 2:
                        log.info("The hub runs at %s", BITRATE_NAMES.get(pdu[3], "bitrate key 0x%02X" % pdu[3]))
                    continue
                frame = pdu_to_can_frame(pdu)
                if frame is None:
                    log.info("Ignoring command 0x%02X from the hub", command)
                    continue
                if log.isEnabledFor(logging.DEBUG):
                    log.debug("hub -> %s: %s", self.can_name, describe_can_frame(frame))
                await self.write_can(frame, loop)

    async def write_can(self, frame, loop):
        deadline = time.monotonic() + CAN_SEND_RETRY_S
        while True:
            try:
                await loop.sock_sendall(self.can_socket, frame)
                self.from_hub += 1
                return
            except OSError as error:
                if error.errno not in (errno.ENOBUFS, errno.EAGAIN) or time.monotonic() >= deadline:
                    self.dropped += 1
                    if self.dropped == 1 or self.dropped % 100 == 0:
                        log.warning("%s refused a frame (%s), %d dropped so far", self.can_name, error, self.dropped)
                    return
                await asyncio.sleep(0.002)

    async def report_statistics(self, interval):
        last = None
        while True:
            await asyncio.sleep(interval)
            counts = (self.to_hub, self.from_hub, self.dropped, self.not_sendable)
            if counts != last:
                log.info(
                    "%d frames to the hub, %d from it, %d dropped by %s, %d remote or error frames not sent",
                    self.to_hub,
                    self.from_hub,
                    self.dropped,
                    self.can_name,
                    self.not_sendable,
                )
                last = counts


def parse_address(text):
    host, separator, port = text.rpartition(":")
    if not separator:
        return text, DEFAULT_PORT
    return host, int(port)


async def main(arguments, can_socket):
    host, port = parse_address(arguments.hub)
    client = Client(can_socket, arguments.can, host, port)
    if arguments.stats > 0:
        asyncio.ensure_future(client.report_statistics(arguments.stats))
    await client.run()


def parse_arguments(argv):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("hub", metavar="HUB[:PORT]", help="the hub's computer name or IP address (default port %d)" % DEFAULT_PORT)
    parser.add_argument("--can", default="vcan0", help="the CAN interface to join (default: %(default)s)")
    parser.add_argument(
        "--stats",
        type=float,
        default=30,
        metavar="SECONDS",
        help="log frame counts this often, 0 to turn off (default: %(default)s)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="log every frame")
    return parser.parse_args(argv)


def run(argv, open_can=open_can_socket):
    arguments = parse_arguments(argv)
    logging.basicConfig(
        level=logging.DEBUG if arguments.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    if not hasattr(socket, "AF_CAN") and open_can is open_can_socket:
        log.error("SocketCAN is only available on Linux")
        return 1
    try:
        can_socket = open_can(arguments.can)
    except OSError as error:
        log.error("Cannot open %s: %s", arguments.can, error)
        if arguments.can.startswith("vcan"):
            log.error(
                "To create it: sudo modprobe vcan && sudo ip link add dev %s type vcan && sudo ip link set up %s",
                arguments.can,
                arguments.can,
            )
        return 1
    try:
        asyncio.run(main(arguments, can_socket))
    except KeyboardInterrupt:
        pass
    finally:
        can_socket.close()
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
