"""@brief ITECH IT8514B electronic load driver, controller, presets, and virtual load.
@ingroup eload

Separate from `gui.serial_protocol` because the load speaks SCPI or ITECH's
26-byte binary protocol rather than the FPGA's KLV/CRC framing (though both
share the serial port list). `framing` and `protocol` implement the wire layer,
`commands` and `presets` hold mode/rating tables, and `controller` owns the
link and timers.
"""
