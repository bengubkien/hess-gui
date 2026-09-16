"""Control of the ITECH IT8514B electronic load: transport, and its two panels.

Deliberately a package of its own rather than another dialect inside
:mod:`gui.serial_protocol`. That package speaks to the converter -- KLV
telemetry, CRC-checked register frames, a board that streams -- and the load
shares none of it. What the two do share is the wire: the load reaches this
machine over USB-over-IP exactly as the FPGA does, so it turns up in the same
port list and is opened the same way.

The layout follows that split. ``framing`` and ``protocol`` are the wire,
``commands`` and ``presets`` are the tables, ``controller`` holds the link and
the timers, and ``panel`` draws the two cards. Nothing in :mod:`gui.main_window`
knows more about the load than where to put its cards.
"""
