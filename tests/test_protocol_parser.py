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
    first = data_packet(0, 0x0123)
    second = data_packet(0, 0x0456)

    port.feed(first[:3])
    assert port.read_packets({0}, block=False) == []

    port.feed(first[3:] + second)
    assert port.read_packets({0}, block=False) == [(0, b"\x01\x23")]

    port.release_trailing_packet()
    assert port.read_packets({0}, block=False) == [(0, b"\x04\x56")]
    assert port.frames_dropped == 0


def test_ack_is_demultiplexed_from_normal_telemetry():
    port = MemoryPort()
    ack = response_packet(Op.WRITE, Status.OK, Register.CONFIG, 0x82)
    sample = data_packet(0, 0x0456)
    port.feed(ack + sample)

    assert port.read_packets({0}, block=False) == []
    assert port.take_responses()[0].value == 0x82

    port.release_trailing_packet()
    assert port.read_packets({0}, block=False) == [(0, b"\x04\x56")]


def test_parser_recovers_after_an_invalid_length():
    port = MemoryPort()
    invalid_length = b"\xff\x31\x00"       # odd payload: not whole 16-bit words
    valid = data_packet(0, 0x0555)
    trailing = data_packet(0, 0x0666)
    port.feed(invalid_length + valid + trailing)

    assert port.read_packets({0}, block=False) == [(0, b"\x05\x55")]
    assert port.frames_dropped >= 1
    assert port.rejects["longitud invalida"] >= 1


def test_the_parser_no_longer_judges_a_packet_by_its_contents():
    """The 12-bit range check moved to RowAssembler, which has the mask.

    A chunk carries whatever the active selection put in it -- 12-bit ADC
    counts beside 32-bit surfaces and gains -- so a word larger than 0x0FFF is
    perfectly normal here, and only means something once you know which signal
    it belongs to. Framing keeps sync, length and continuity; the range check
    now lives with the knowledge it needs. See test_row_assembler.
    """
    port = MemoryPort()
    wide = data_packet(0, 0xDEAD, 0xBEEF)
    port.feed(wide + data_packet(0, 0x0001, 0x0002))

    assert port.read_packets({0}, block=False) == [(0, b"\xde\xad\xbe\xef")]
    assert port.frames_dropped == 0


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
