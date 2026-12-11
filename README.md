# nRF5340 BLE time sync

Master thesis project: clock synchronization between nRF5340 boards over a BLE ACL connection, and its use for synchronized IMU data collection.

The work has two phases:

1. **Sync accuracy measurement** (branch `main`): a central and N peripherals toggle a GPIO at a time chosen by the central. A Saleae logic analyzer captures the edges, and the error between boards is computed as a function of the connection interval.
2. **IMU data collection** (branch `dataset_collection`, in progress): up to four synced Sensei boards (one central, three peripherals) record floor vibrations from footsteps with the on-board LSM6DSV16BX accelerometer. The recordings are used to measure the waveform and the propagation delay between boards, and from it the wave speed per frequency band.

## Repository layout

| Path | Content |
|---|---|
| `conn_time_sync/` | Zephyr / nRF Connect SDK firmware, derived from Nordic's `samples/bluetooth/conn_time_sync` (see `conn_time_sync/README.rst` for the original sample's theory) |
| `ble_sync_measurements/` | Python tools for the Saleae capture (`capture.py`) and the sync-error analysis (`analyze.py`, `std_vs_n.py`) |
| `imu_dataset/` | Python tools for the IMU recordings: download over SWD (`download.py`) or BLE (`ble_download.py`), plots (`plots.py`), multi-resolution STFT (`stft.py`), wave-speed estimation (`calc_vel.py`, `calc_vel_onset.py`, `calc_vel_threshold.py`) and extraction of single steps as `.wav` for the simulator (`generate_wav.py`), and 4-sensor recordings merged into a measured dataset for the localization network (`generate_test_set.py`) |
| `acquire_data.sh` | Automated sweep of the connection interval: build, flash, capture, analyze |

## Requirements

- nRF Connect SDK **v3.4.1** and its toolchain
- `nrfjprog` (nRF Command Line Tools) and a SEGGER J-Link
- Saleae Logic 2 (started with `--automation`) for the sync measurements
- Python 3 with the packages listed in each tool folder's `requirements.txt`

## Firmware

### How synchronization works

Both roles enable the SoftDevice Controller vendor-specific event *connection anchor point report*. The connection anchor points and their event counters form a time base shared by central and peripheral.

1. The central sends each peripheral a target time expressed in its own controller clock, together with the latest anchor point.
2. The peripheral converts the target time to its own clock using the anchor-point difference.
3. Each board then fires a hardware trigger (RTC + TIMER → PPI → GPIOTE) at that time, without CPU involvement.

### Build and flash

```bash
cd conn_time_sync

# nRF5340 DK (sync measurements)
CONN_INTERVAL_UNITS=8 west build -b nrf5340dk/nrf5340/cpuapp -p

# Sensei board (IMU data collection, branch dataset_collection)
west build -b nrf5340dk/nrf5340/cpuapp -p -- -DEXTRA_DTC_OVERLAY_FILE=boards/sensei_nrf5340_cpuapp.overlay

west flash -r nrfjprog --snr <SERIAL>    # list serials with: nrfjprog --ids
```

`CONN_INTERVAL_UNITS` is the connection interval in units of 1.25 ms (6 to 3200, default 8). It is read when the build is configured, so rebuild with `-p` (pristine) whenever you change it.

### Choosing the role

The same firmware runs on every board. After boot, send one character on the console:

- `p`: peripheral. Start the peripherals first.
- `c`: central.

On `main` the console is the UART at 115200 baud. On `dataset_collection` it is SEGGER RTT, which you open with J-Link RTT Viewer.

## Sync accuracy measurements

```bash
cd ble_sync_measurements/experiments
python3 ../capture.py --duration 600                      # writes output-<timestamp>/
python3 ../analyze.py output-YYYY-MM-DD_HH-MM-SS/ <N>     # N = CONN_INTERVAL_UNITS used for the run
cd .. && python3 std_vs_n.py                              # standard deviation vs connection interval
```

`ble_sync_measurements/conf.py` defines the analyzer channels and the sampling rate. `acquire_data.sh` automates the full sweep over N.

## IMU data collection (in progress)

**Hardware:** Sensei board (nRF5340 + GAP9). The LSM6DSV16BX is on I2C at 1 MHz, and its INT1 pin is wired to P0.23.

**Firmware** (`conn_time_sync/src/imu.c`): the IMU is configured with direct register access over I2C (no Zephyr sensor driver).

- Accelerometer settings: ±2 g, 7.68 kHz output data rate, gyroscope off.
- Samples are buffered in the IMU FIFO. Every 128 samples the IMU pulses INT1, and the nRF reads the FIFO in one I2C burst.
- Raw `int16` values are stored in a RAM buffer, `rec_buf`. `RECORD_XY` in `include/conn_time_sync.h` selects what is saved: 1 = X, Y and Z interleaved, 8 s (`REC_DURATION_3AX_S`); 0 = Z only, 24 s in the same ~369 KB.
- A recording starts when the PC sends a command to the central (branch `ble_download`; on `dataset_collection` it starts a fixed time after the BLE connection). The central sends the start time over BLE and each peripheral converts it to its own clock. The start is scheduled in software with millisecond resolution. A new start time replaces a pending one, and a delay longer than 10 min is refused as a calculation error.
- **Hardware timestamps:** each INT1 pulse is captured through DPPI by RTC0 and TIMER0, without CPU involvement. The capture is converted to ns and then to the central's clock, and stored in `rec_ts`. Timestamp k belongs to sample (k+1)·128 − 1. About 1.3 % of the timestamps are one RTC tick (+30.5 µs) late and are corrected in post-processing. The real output data rate differs between IMU chips (measured 7382 Hz and 7570 Hz), so the time axis must come from the timestamps, not from index / 7680.

**Download:** `imu_dataset/download.py` reads `rec_buf`, `saved_samples`, `rec_ts` and `saved_ts` from RAM over SWD with `nrfjprog --memrd`, which does not reset the board. The addresses are taken from `build/conn_time_sync/zephyr/zephyr.elf` and change with every build. Each recording is saved to `imu_dataset/data/raw/` as `<date>_<J-Link serial>.npz` plus a `.yaml` with its metadata.

**Download over BLE (branch `ble_download`, verified with 4 boards):** `imu_dataset/ble_download.py` connects the PC to the 4 boards (bleak) and keeps the links open for the whole session, reconnecting a board if it drops. It asks the quadrant (1-4) of each board once, then for every recording the delay before the start (`q` quits) and the source position. It sends the delay to the central, which starts the recording on all boards. Every board sends its data by itself at the end of the recording; the script prints the progress every 50 kB and asks whether to save. Each recording is saved to `imu_dataset/data/raw/hammer/<date>/` as one `.npz` + `.yaml` per board (same format as `download.py`, `board_id` = BLE address, printed on RTT at boot) and appended to the test set `nn_test_hammer` with `generate_test_set.py`. Before saving, it plots the Z axis of the 4 boards and prints the peak of each. The older recordings made with footsteps (over SWD) are in `data/raw/steps/` and in the test set `nn_test_steps`. With 4 boards the transfer takes about 40 s per recording (~35 kB/s in total). The PC needs the `bluetooth` service running (`sudo systemctl enable --now bluetooth.service`).

Firmware side (`src/pc_link.c`): every board is peripheral towards the PC and advertises as `sensei_node` (a peripheral only after it is connected to the central, so the central scanner never picks up the PC advertising). GATT: a data characteristic (notify, all boards) and a command characteristic (write `delay_ms` as uint32 LE, central only, registered at runtime). At the end of a recording a dedicated thread sends a 9-byte header (`rec_axes` uint8, `saved_samples` uint32, `saved_ts` uint32), then `rec_buf` and `rec_ts` as notifications of MTU − 3 = 244 bytes. Settings this needs: `CONFIG_BT_MAX_CONN=5` (3 central + 2 peripheral links), `CONFIG_BT_SCAN_WITH_IDENTITY=y` (otherwise the central cannot advertise while it scans), net core `CONFIG_BT_CTLR_SDC_MAX_CONN_EVENT_LEN_DEFAULT=1500` (otherwise the central's PC link gets no radio time) and a preferred connection interval of 7.5-15 ms for the PC link. While a board sends, the central's `timed_action` writes can fail ("Failed writing to characteristic"); this does not affect the recording.

**Analysis:** `plots.py <run_dir>` plots all the recordings of one run together (acceleration, spectrogram, PSD of the steps, cross-correlation of every pair); `<run_dir>` is a path or the name of a subfolder of `data/raw/` (e.g. `steps/source01`). `stft.py --if1 <file.npz> [--axis Z]` takes 1 s around the strongest step of one recording and plots its spectrogram (PSD, Hann window) for window lengths from 4096 to 128 samples, to compare time and frequency resolution. `calc_vel_onset.py` detects the steps, splits each one into frequency bands with a continuous wavelet transform, and cross-correlates the envelopes of the two boards in each band. The delay gives the group speed per band (results in `imu_dataset/data/speed/`). `calc_vel_threshold.py` estimates one speed for a whole band (default 300-700 Hz, where most of the Z energy is): band-pass, Hilbert envelope, delay between the crossings of a threshold set as a fraction of the first-arrival envelope peak of each board. `generate_wav.py` cuts single steps (Z axis) into `imu_dataset/data/wav/steps/` for the localization simulator. `generate_test_set.py <name>` takes the last 4 recordings in `data/raw/` (error if they were downloaded more than 10 minutes apart; `board_id` is not checked, because it is the J-Link serial and is the same when all the boards are downloaded with one J-Link), puts the Z axis of each board in the channel given by its `sensor_pos` (it must be one of the training positions of `sq4x4_10db`: (0,0), (4,0), (4,4), (0,4) m), resamples them at 7680 Hz on the common time interval and appends one multichannel WAV to `../localization_algorithms/data/measured/<name>/` (`dataset.json` with `"origin": "measured"` and `source_pos` from the YAML).

> Do **not** open J-Link RTT Viewer between a recording and its download. Connecting the viewer resets the board, and the reset clears `rec_buf`.

**Converting to physical units:** 0.061 mg/LSB at ±2 g, so 1 g ≈ 16393 LSB.

**Status**

- [x] IMU configuration, FIFO, INT1 interrupt, RAM recording, verified on hardware
- [x] X, Y and Z axes
- [x] Automatic download script (`imu_dataset/download.py`), including timestamps
- [x] Hardware timestamp of each INT1 pulse on the central's time base, verified with two boards
- [x] Firmware support for up to four boards
- [x] Recording start and download over BLE from the PC (`imu_dataset/ble_download.py`), verified with 4 boards
- [ ] Sync error re-measured with the logic analyzer after the BLE download changes (data length and event length of the sync links changed)
- [ ] Wave-speed estimation per frequency band (`calc_vel_onset.py`, in progress)
- [ ] Validation of the IMU timestamps with the logic analyzer
