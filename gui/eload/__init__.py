"""Control of the ITECH IT8514B electronic load: transport, and its two panels.

A package of its own rather than another dialect inside
:mod:`gui.serial_protocol`, because that package speaks the converter's own
KLV/CRC framing, which the load does not share. The two do share the wire --
the load reaches this machine over USB-over-IP exactly as the FPGA does, so it
turns up in the same port list and is opened the same way.

``framing`` and ``protocol`` are the wire, ``commands`` and ``presets`` are
the tables, ``controller`` holds the link and the timers, and ``panel`` draws
the two cards. :mod:`gui.main_window` only knows where to put the cards.
"""
