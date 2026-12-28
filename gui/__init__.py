"""@brief Operator web interface for the dual-boost HESS test bench."""

## @defgroup server Web Server
## @brief Password-protected HTTP front door, SSE live feed, and CLI entry point.

## @defgroup bench Bench & Flasher
## @brief Single-threaded instrument coordinator, safety interlocks, and FPGA flashing.

## @defgroup serial_protocol Board Protocol
## @brief FPGA UART command frames, CRC-16/MODBUS, KLV telemetry, calibration, and virtual board.

## @defgroup acquisition Acquisition
## @brief Telemetry row reassembly, streaming capture worker, and CSV/metadata export.

## @defgroup eload Electronic Load
## @brief ITECH IT8514B SCPI/binary dialects, presets, controller, and virtual load.

## @defgroup psu Power Supply
## @brief UNI-T UDP5080-60 USBTMC/SCPI driver, controller, and virtual supply.

## @defgroup tools Bench Tools
## @brief Standalone CLI diagnostics and throughput benchmarks run outside the server.
