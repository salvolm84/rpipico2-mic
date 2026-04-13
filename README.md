# MicChiara

MicChiara is a Raspberry Pi Pico 2 firmware project plus a Python desktop app for streaming mono audio from an ST `MP23DB02MM` PDM microphone over USB CDC.

The firmware captures the microphone with a custom PIO-based PDM interface, decimates it to PCM, and sends packetized `int16` samples to the desktop app. The app can:

- connect to the Pico serial stream
- show a live waveform
- show a live FFT
- record up to `60 s`
- play saved recordings
- export recordings to WAV
- export the raw received stream to WAV for debugging

## 5-Minute Quick Start

If you want the shortest path to first audio:

1. Build the Pico firmware:

```bash
cmake -S . -B build -DPICO_SDK_FETCH_FROM_GIT=1
cmake --build build
```

2. Put the Pico 2 in `BOOTSEL` mode and copy `build/MicChiara.uf2` to it.
3. Install the Python app dependencies:

On macOS or Linux:

```bash
python3 -m pip install -r requirements.txt
```

On Windows:

```powershell
py -m pip install -r requirements.txt
```

4. Run the desktop app:

On macOS or Linux:

```bash
python3 desktop_app.py
```

On Windows:

```powershell
py desktop_app.py
```

5. In the app, click `Refresh`, select the Pico serial port, and click `Connect`.

## Current Audio Configuration

The project is currently configured for:

- PCM sample rate: `44.1 kHz`
- PCM format: `16-bit signed`, mono
- PDM decimation: `64x`
- PDM clock: `2.8224 MHz`

These values are defined in [MicChiara.cpp](/Users/salvolm/MicChiara/MicChiara.cpp:25).

## Repository Layout

- [MicChiara.cpp](/Users/salvolm/MicChiara/MicChiara.cpp): Pico 2 firmware
- [pdm_microphone.pio](/Users/salvolm/MicChiara/pdm_microphone.pio): PIO program used to clock and sample the PDM microphone
- [desktop_app.py](/Users/salvolm/MicChiara/desktop_app.py): Python desktop application
- [CMakeLists.txt](/Users/salvolm/MicChiara/CMakeLists.txt): firmware build definition
- [requirements.txt](/Users/salvolm/MicChiara/requirements.txt): Python dependencies

## Hardware

This repository is currently set up for the `STEVAL-MIC005V1` evaluation board with one microphone coupon connected to a Raspberry Pi Pico 2.

Default wiring:

- `STEVAL DATA1` -> Pico `GPIO2`
- `STEVAL CLK1` -> Pico `GPIO3`
- `STEVAL VDD1` -> Pico `3V3`
- `STEVAL GND1` -> Pico `GND`
- `STEVAL L/R1` -> `GND`

With that wiring, the firmware expects low-phase data:

- `SAMPLE_ON_HIGH_PHASE = false` in [MicChiara.cpp](/Users/salvolm/MicChiara/MicChiara.cpp:21)

If you rewire the microphone and the signal looks inverted, clipped, or unusable, check the `L/R` strap and `SAMPLE_ON_HIGH_PHASE` first.

## How The System Works

1. The Pico PIO state machine generates the microphone clock and samples the PDM output bitstream.
2. Core 1 converts PDM to PCM using a CIC plus FIR decimation path.
3. The firmware groups PCM samples into packets and sends them over USB CDC.
4. The desktop app receives the packets, tracks packet gaps, plots the signal, and optionally records or saves it.

## Firmware Build Requirements

To build the Pico firmware you need:

- CMake `3.13` or newer
- a working Pico 2 toolchain
- the Raspberry Pi Pico SDK
- Python 3 available to the Pico SDK build tools

This project expects:

- board: `pico2`
- SDK version used by the generated project metadata: `2.2.0`

You can provide the SDK in either of these ways:

- set `PICO_SDK_PATH` to a local Pico SDK checkout
- let CMake fetch it by setting `PICO_SDK_FETCH_FROM_GIT=1`

The SDK lookup logic is in [pico_sdk_import.cmake](/Users/salvolm/MicChiara/pico_sdk_import.cmake:28).

## Build Firmware On macOS Or Linux

From the repository root:

```bash
cmake -S . -B build -DPICO_SDK_FETCH_FROM_GIT=1
cmake --build build
```

If you already have the SDK locally:

```bash
cmake -S . -B build -DPICO_SDK_PATH=/path/to/pico-sdk
cmake --build build
```

Expected outputs:

- `build/MicChiara.uf2`
- `build/MicChiara.elf`
- `build/MicChiara.bin`

## Build Firmware On Windows

There are two reasonable ways to build on Windows:

- use the Raspberry Pi Pico VS Code extension
- use a command-line CMake build with a working Pico 2 toolchain

### Option 1: Windows With VS Code And The Pico Extension

This is usually the easiest route.

1. Install VS Code.
2. Install the Raspberry Pi Pico extension.
3. Install the toolchain and SDK components prompted by the extension.
4. Open this repository in VS Code.
5. Let the extension configure the project for board `pico2`.
6. Build the project from the extension UI.

The project already contains the Pico extension support block in [CMakeLists.txt](/Users/salvolm/MicChiara/CMakeLists.txt:12), including Windows home-directory handling.

### Option 2: Windows Command Line

Install:

- Python 3
- CMake
- Ninja
- a Pico-compatible ARM/RISC-V embedded toolchain for Pico 2
- the Raspberry Pi Pico SDK

Then open a normal terminal from the repository root and run either:

```powershell
cmake -S . -B build -G Ninja -DPICO_SDK_FETCH_FROM_GIT=1
cmake --build build
```

or, if the SDK is already installed:

```powershell
cmake -S . -B build -G Ninja -DPICO_SDK_PATH=C:\path\to\pico-sdk
cmake --build build
```

Important notes for Windows:

- do not reuse the `build/` folder from another OS; generate a fresh one on Windows
- make sure the Pico toolchain binaries are on `PATH`, or configured by your VS Code Pico extension environment
- if CMake cannot find the SDK, set `PICO_SDK_PATH` explicitly

## Flash The Pico

After a successful firmware build, flash the board with the generated UF2.

1. Hold the Pico `BOOTSEL` button.
2. Plug the Pico into USB.
3. Release `BOOTSEL`.
4. The Pico should mount as a removable drive.
5. Copy `build/MicChiara.uf2` onto that drive.

After the copy finishes, the Pico should reboot and expose a USB serial device.

On Windows, this will typically appear as a `COM` port.
On macOS or Linux, it will typically appear as a `/dev/...` serial device.

## Desktop App Requirements

The desktop app needs Python 3 and these packages:

- `numpy`
- `pyserial`
- `sounddevice`

The dependency list is in [requirements.txt](/Users/salvolm/MicChiara/requirements.txt).

The app also uses `tkinter`, which is part of many Python installs but is not always included by default.

## Install Desktop App Dependencies

On macOS or Linux:

```bash
python3 -m pip install -r requirements.txt
```

On Windows:

```powershell
py -m pip install -r requirements.txt
```

If `py` is not available:

```powershell
python -m pip install -r requirements.txt
```

## Run The Desktop App

On macOS or Linux:

```bash
python3 desktop_app.py
```

On Windows:

```powershell
py desktop_app.py
```

If `py` is not available:

```powershell
python desktop_app.py
```

## Typical Usage

1. Connect the Pico over USB.
2. Start the desktop app.
3. Click `Refresh` if needed.
4. Select the Pico serial port.
5. Click `Connect`.
6. Watch the live waveform and FFT.
7. Click `Record` to capture audio.
8. Select a saved recording from the list.
9. Click `Play`, `Save WAV`, or `Save Raw WAV`.

## Windows Notes

The Python app is written to be cross-platform and should work on Windows as-is, but these are the usual friction points:

- `sounddevice` depends on your Windows audio device and PortAudio backend working correctly
- `tkinter` must be present in your Python install
- the Pico must enumerate correctly as a USB serial device
- local firewall or antivirus software can sometimes interfere with first-run Python behavior, though this app does not use network access

If the app opens but no port appears:

- unplug and reconnect the Pico
- click `Refresh`
- check Windows Device Manager for a new `COM` device
- confirm the firmware was flashed successfully

If playback fails on Windows:

- make sure a valid output audio device is enabled
- close other apps that may be exclusively using the audio device
- retry after reconnecting audio hardware

## Stream Quality And Packet Loss

The desktop app tracks packet sequence gaps and shows them in the UI. This is useful for spotting dropped packets during live capture.

For best confidence in stream integrity:

- connect directly to a main USB port instead of a poor hub
- watch the `packet_gaps` counter while streaming
- use `Save Raw WAV` to inspect exactly what the app received

`Save Raw WAV` is the most useful debugging output because it saves the live packet stream exactly as received by the application.

## Troubleshooting

### The firmware does not build

Check:

- CMake is installed
- the Pico toolchain is installed
- `PICO_SDK_PATH` is set correctly, or `PICO_SDK_FETCH_FROM_GIT=1` is enabled
- you are using a fresh `build/` directory for the current OS

### The Pico does not appear in the app

Check:

- the Pico has been flashed with `MicChiara.uf2`
- the USB cable supports data, not just power
- the board enumerates as a serial device in the OS
- the app is refreshed after the device is connected

### The app starts but playback does not work

Check:

- your default audio output device
- whether `sounddevice` can access the output device
- whether another app is holding the audio device

### The waveform or FFT looks wrong

Check:

- microphone wiring
- `L/R1`
- `SAMPLE_ON_HIGH_PHASE`
- power and ground integrity

### The stream shows packet gaps

Check:

- USB cable quality
- USB hub quality
- host-side load
- whether the device is being disconnected and re-enumerated

## Development Notes

- The firmware uses USB CDC, not USB Audio Class.
- Audio packets carry a small header plus PCM payload.
- The current desktop app sample rate is defined in [desktop_app.py](/Users/salvolm/MicChiara/desktop_app.py:19).
- The firmware sample rate and decimation settings are defined in [MicChiara.cpp](/Users/salvolm/MicChiara/MicChiara.cpp:25).
