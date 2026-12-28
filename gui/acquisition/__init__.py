"""@brief Telemetry row reassembly, capture worker, and CSV/metadata export.
@ingroup acquisition

`row_assembler` reconstructs time-slotted sample rows from KLV chunks; `capture`
runs the hardware start/stop sequence, live streaming, trigger detection, and
CSV + `.meta.json` export on a dedicated reader thread.
"""
