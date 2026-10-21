"""Control of the UNI-T UDP5080-60 programmable power supply.

A package of its own, beside :mod:`gui.eload`, because nothing about the wire is
shared: the supply has no serial port, and is reached through USBTMC (the USB
class for test instruments) instead of the port list the board and the load
pick from.

``protocol`` is the wire and the instrument, ``virtual_supply`` stands in for
it without hardware, and ``controller`` holds the link and its poll.
"""
