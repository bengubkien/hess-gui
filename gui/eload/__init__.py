"""Control of the ITECH IT8514B electronic load.

A package of its own rather than another dialect inside
:mod:`gui.serial_protocol`, because that package speaks the converter's own
KLV/CRC framing, which the load does not share. The two do share the port
list: nothing in a USB descriptor says which instrument is on the other end.

``framing`` and ``protocol`` are the wire, ``commands`` and ``presets`` are the
tables, and ``controller`` holds the link and the timers.
"""
