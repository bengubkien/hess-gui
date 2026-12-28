"""@brief UNI-T UDP5080-60 programmable power supply driver, controller, and virtual supply.
@ingroup psu

Separate from `gui.eload` because the supply uses Linux USBTMC (`/dev/usbtmcN`)
rather than a serial port. `protocol` implements the USBTMC link and SCPI
driver, `virtual_supply` emulates a UDP5080-60 without hardware, and
`controller` owns the link and 2 Hz status poll.
"""
