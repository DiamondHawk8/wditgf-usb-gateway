# STM32 heading alignment

The USB gateway can add a signed alignment offset to valid magnetic headings
before it publishes them. The default is zero. The setting lives per device under
`%LOCALAPPDATA%\WDITGF\heading-alignment` on Windows. Restart the gateway after a
change so every viewer receives the same bearing for the next publisher session.

From the gateway folder in PowerShell, inspect and reset the stored offset with
these commands. The commands do not start MQTT or open the COM port.

```powershell
.\.venv\Scripts\python.exe .\usb_gateway.py --device-id demo-001 --show-heading-offset
.\.venv\Scripts\python.exe .\usb_gateway.py --device-id demo-001 --reset-heading-offset
```

Set an offset after measuring it on the bench. Use the signed difference
between the reference heading and the board reading, in degrees from −180 to +180.

```powershell
$alignment = Read-Host 'Measured signed alignment in degrees'
.\.venv\Scripts\python.exe .\usb_gateway.py --device-id demo-001 --set-heading-offset $alignment
.\.venv\Scripts\python.exe .\usb_gateway.py --device-id demo-001 --show-heading-offset
```

## Bench check

1. Mark the board's forward edge. Keep the board level and move the phone, laptop,
   and metal objects away from the sensor. Use a separate magnetic reference.
2. Reset the offset and use `--dry-run --serial-port COM6 --seconds 30` to see
   raw USB headings. Substitute the STM32's COM port.
3. Point the marked edge north, east, south, and west. At each bearing let the
   reading settle. Record the signed shortest difference from the board reading
   to the magnetic reference. For a reference of 0° and a reading of 354°, record
   +6°.
4. Use a common offset only if the differences are reasonably consistent.
   Recheck all four positions after applying it. If the differences vary, keep
   zero alignment and present the reading as an approximate magnetic heading.
   A full sensor calibration belongs in a separate bench session.

This offset leaves the fitted magnetometer coefficients, timestamps, sequence
numbers, and sensor status intact. The gateway wraps aligned angles into
`[0°, 360°)`. Sensor errors and uncalibrated readings continue to have a null heading.
