import time

from serial import Serial

from interfaz.serial_protocol.framing import Op, Register, Status, response_packet
from interfaz.serial_protocol.protocol import HessSerialPort, IDLE_FLUSH_S


def data_packet(key, *words):
    payload = b"".join(int(word).to_bytes(2, "big") for word in words)
    return bytes([0xFF, (key << 4) | len(payload)]) + payload


class MemoryPort(HessSerialPort):
    """A byte-at-a-time transport used to exercise the real stream parser."""

    def __init__(self):
        Serial.__init__(self)
        self._init_framing()
        self.source = bytearray()
        self.written = []
        self.is_open = True

    @property
    def in_waiting(self):
        return len(self.source)

    def read(self, size=1):
        out = bytes(self.source[:size])
        del self.source[:size]
        return out

    def write(self, data):
        self.written.append(bytes(data))
        return len(data)

    def reset_input_buffer(self):
        self.source.clear()

    def feed(self, data):
        self.source.extend(data)

    def release_trailing_packet(self):
        self._last_growth = time.monotonic() - IDLE_FLUSH_S - 0.001


def test_normal_fragmented_packets_are_reassembled_without_loss():
    port = MemoryPort()
    first = data_packet(3, 0x0123)
    second = data_packet(3, 0x0456)

    port.feed(first[:3])
    assert port.read_packets({3}, block=False) == []

    port.feed(first[3:] + second)
    assert port.read_packets({3}, block=False) == [(3, b"\x01\x23")]

    port.release_trailing_packet()
    assert port.read_packets({3}, block=False) == [(3, b"\x04\x56")]
    assert port.frames_dropped == 0


def test_ack_is_demultiplexed_from_normal_telemetry():
    port = MemoryPort()
    ack = response_packet(Op.WRITE, Status.OK, Register.CONFIG, 0x82)
    sample = data_packet(3, 0x0456)
    port.feed(ack + sample)

    assert port.read_packets({3}, block=False) == []
    assert port.take_responses()[0].value == 0x82

    port.release_trailing_packet()
    assert port.read_packets({3}, block=False) == [(3, b"\x04\x56")]


def test_parser_recovers_after_invalid_length_and_out_of_range_word():
    port = MemoryPort()
    invalid_length = b"\xff\x31\x00"
    invalid_word = data_packet(3, 0x1000)
    valid = data_packet(3, 0x0555)
    trailing = data_packet(3, 0x0666)
    port.feed(invalid_length + invalid_word + valid + trailing)

    assert port.read_packets({3}, block=False) == [(3, b"\x05\x55")]
    assert port.frames_dropped >= 2
    assert port.rejects["longitud invalida"] >= 1
    assert port.rejects["palabra fuera del rango de 12 bits"] >= 1


def test_bad_response_crc_is_counted_and_never_delivered():
    port = MemoryPort()
    bad_ack = bytearray(response_packet(Op.READ, Status.OK, Register.CONFIG, 0))
    bad_ack[-1] ^= 1
    port.feed(bad_ack)
    port.read_packets(block=False)
    port.release_trailing_packet()
    port.read_packets(block=False)

    assert port.take_responses() == []
    assert port.responses_bad_crc == 1


def test_transaction_times_out_when_device_is_silent():
    port = MemoryPort()

    assert port.read_register(Register.CONFIG, timeout=0.005) is None
    assert len(port.written) == 1
