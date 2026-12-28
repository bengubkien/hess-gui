"""@brief FPGA UART protocol, KLV telemetry table, and virtual board.
@ingroup serial_protocol

`framing` defines 9-byte CRC-16/MODBUS commands and key-4 replies, `commands`
defines register bitmasks and validated gain sets, `telemetry` defines the
13-signal canonical wire order and greedy chunk planner, `protocol` implements
continuous KLV framing and reply demultiplexing, and `virtual_port` provides a
protocol-accurate synthetic board.
"""
