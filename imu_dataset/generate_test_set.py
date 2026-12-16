import argparse
import json
import numpy as np
import yaml

from datetime import datetime
from pathlib import Path
from scipy.interpolate import CubicSpline
from scipy.io import wavfile

import calc_vel as cv

# Output: dataset in the format of localization_algorithms (dataset.json + recXXXX.wav), read by its evaluate.py
OUT_DIR = cv.ROOT.parent / "localization_algorithms" / "data" / "measured"

N_SENSORS = 4
MAX_SPAN_S = 600           # s, the last N_SENSORS downloads must all be within this time (one acquisition)
COUNTER_BDR = 128           # samples between two timestamps, must match COUNTER_BDR_REG2 in conn_time_sync/src/imu.c
SENSITIVITY_G_PER_LSB = 0.061e-3    # LSM6DSV16BX at +-2 g
INT16_LIMIT = 32767         # |raw| >= this value means that the sample is saturated
FS_OUT = 7680               # Hz, sample rate of the WAV, must match FS of localization_algorithms/executables/generate_dataset.py

# Must match the training configuration (localization_algorithms/executables/generate_dataset.py, "sq4x4_10db"):
# the CNN checkpoint is chosen by comparing these positions (tolerance 1e-6 m), and channel i = sensor i.
TRAIN_SENSOR_POS = np.array([[0.0, 0.0, 1.0], [4.0, 0.0, 1.0], [4.0, 4.0, 1.0], [0.0, 4.0, 1.0]])
Z = 1.0                     # m, height of sensors and sources in the simulation (the localization is 2D)
ROOM_DIM = [4, 4, 3]        # m, room of the training: localizer estimates are kept inside it
C = 1200.0                  # m/s, speed used by the localizers that need one (bf_gcc_ls)


def init() -> argparse.Namespace:
    """
    Parses the arguments.
    """
    parser = argparse.ArgumentParser(description="Merge the last 4 recordings (one per sensor) into one multichannel WAV "
                                                 "(Z axis) and add it to a dataset of measured data in localization_algorithms.")
    parser.add_argument("name", help="Dataset name: folder created (or extended) in OUT_DIR")
    parser.add_argument("--raw-dir", default=cv.RAW_DIR, type=Path, help="Folder of the .npz + .yaml of download.py")
    parser.add_argument("--odir", default=OUT_DIR, type=Path, help="Parent folder of the datasets of measured data")
    return parser.parse_args()


def last_recordings(raw_dir: Path) -> list[Path]:
    """
    The last N_SENSORS .npz files (the name starts with the download date, so the name order is the time order).
    Error if they were downloaded more than MAX_SPAN_S apart, or if two of them come from the same board.
    """
    files = sorted(raw_dir.glob("*.npz"))
    if(len(files) < N_SENSORS):
        raise RuntimeError(f"Only {len(files)} recordings in {raw_dir}, {N_SENSORS} needed")
    files = files[-N_SENSORS:]

    times = [datetime.strptime(f.stem[:19], "%Y-%m-%d_%H-%M-%S") for f in files]
    span = (max(times) - min(times)).total_seconds()
    if(span > MAX_SPAN_S):
        raise RuntimeError(f"The last {N_SENSORS} recordings were downloaded {span:.0f} s apart (max {MAX_SPAN_S} s): "
                           f"they are not the same acquisition\n  " + "\n  ".join(f.name for f in files))
    return files


def parse_pos(value: str | list | None, key: str, path: Path) -> np.ndarray:
    """
    Position written in the YAML as [x, y] or [x, y, z] (or the string "x, y"), in m.
    Returns (x, y, Z): the height is always Z, as in the simulation.
    """
    if(isinstance(value, str)):
        value = [v for v in value.replace("[", "").replace("]", "").split(",") if v.strip() != ""]
    if(not isinstance(value, list) or len(value) not in (2, 3)):
        raise ValueError(f"{path.name}: '{key}' must be [x, y] in m, got {value!r}")
    return np.array([float(value[0]), float(value[1]), Z])


def read_meta(npz_path: Path) -> tuple[str, np.ndarray, np.ndarray]:
    """
    Reads the YAML of one recording. Returns (board_id, sensor_pos (3,), source_pos (3,)).
    """
    yaml_path = npz_path.with_suffix(".yaml")
    with open(yaml_path, "r") as f:
        meta = yaml.safe_load(f)
    sensor_pos = parse_pos(meta.get("sensor_pos"), "sensor_pos", yaml_path)
    source_pos = parse_pos(meta.get("source_pos"), "source_pos", yaml_path)
    return str(meta["board_id"]), sensor_pos, source_pos


def channel_of(sensor_pos: np.ndarray, path: Path) -> int:
    """
    Index of the training sensor with this position (channel of the WAV). Error if no training sensor is there.
    """
    match = np.where(np.all(np.abs(TRAIN_SENSOR_POS - sensor_pos) < 1e-6, axis=1))[0]
    if(len(match) == 0):
        raise ValueError(f"{path.name}: sensor_pos {sensor_pos[:2].tolist()} is not a training position "
                         f"{TRAIN_SENSOR_POS[:, :2].tolist()}")
    return int(match[0])


def sample_times(ts: np.ndarray, n: int) -> np.ndarray:
    """
    Time in s (central clock) of every one of the n samples. Timestamp k belongs to sample (k + 1) * COUNTER_BDR - 1:
    between two timestamps the time is interpolated linearly, before the first and after the last one it is
    extrapolated with the slope of a linear fit of all the timestamps (real ODR of this IMU), starting from the
    first / last timestamp. The fit line itself is not used there: the timestamps wander up to ~150 us around it,
    more than one sample period (~135 us), and the time would then go backwards at the first timestamp.
    """
    idx = (np.arange(len(ts)) + 1) * COUNTER_BDR - 1
    ts_rel = (ts - ts[0]).astype(np.float64)                 # relative to ts[0], small values for the fit
    slope = np.polyfit(idx, ts_rel, 1)[0]                    # ns per sample
    all_idx = np.arange(n).astype(np.float64)
    t = np.interp(all_idx, idx, ts_rel)                      # inside the timestamps
    before = all_idx < idx[0]
    after = all_idx > idx[-1]
    t[before] = ts_rel[0] + (all_idx[before] - idx[0]) * slope
    t[after] = ts_rel[-1] + (all_idx[after] - idx[-1]) * slope
    return (t + float(ts[0])) * 1e-9


def load_z(path: Path) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Loads the Z axis of one recording. Returns (raw int16 (N,), acc in g without its mean (N,), time in s (N,)).
    """
    data = np.load(path)
    raw = data["acc"][:, -1]                                 # Z is always the last column
    acc = raw.astype(float) * SENSITIVITY_G_PER_LSB
    acc -= acc.mean()                                        # remove gravity (1 g): the simulated signals have mean 0
    t = sample_times(np.asarray(data["timestamp"]), len(raw))
    return raw, acc, t


def load_dataset(ds_dir: Path) -> dict:
    """
    dataset.json of ds_dir if it exists (checked against the training configuration), otherwise a new one.
    """
    json_path = ds_dir / "dataset.json"
    if(not json_path.exists()):
        return {"format_version": 3, "origin": "measured", "fs": FS_OUT, "sensor_pos": TRAIN_SENSOR_POS.tolist(),
                "simulation": {"c": C, "room": ROOM_DIM}, "recordings": []}
    with open(json_path, "r") as f:
        data = json.load(f)
    if(data["fs"] != FS_OUT or not np.allclose(data["sensor_pos"], TRAIN_SENSOR_POS, atol=1e-6)):
        raise ValueError(f"{json_path}: fs or sensor_pos differ from this script ({FS_OUT} Hz, {TRAIN_SENSOR_POS.tolist()})")
    return data


def main() -> None:
    args = init()
    files = last_recordings(args.raw_dir)

    ds_dir = args.odir / args.name
    ds_dir.mkdir(parents=True, exist_ok=True)
    data = load_dataset(ds_dir)
    names = [f.name for f in files]
    for rec in data["recordings"]:
        if(set(rec["raw_files"]) & set(names)):
            raise RuntimeError(f"These recordings are already in {ds_dir} as {rec['file']}")

    # One channel per board, ordered as the training sensors
    channels = [None] * N_SENSORS
    sources = []
    boards = []
    for f in files:
        board_id, sensor_pos, source_pos = read_meta(f)
        ch = channel_of(sensor_pos, f)
        if(channels[ch] is not None):
            raise ValueError(f"{f.name} and {channels[ch]['file'].name} have the same sensor_pos {sensor_pos[:2].tolist()}")
        raw, acc, t = load_z(f)
        channels[ch] = {"file": f, "board": board_id, "raw": raw, "acc": acc, "t": t}
        sources.append(source_pos)
        boards.append(board_id)

    # No check on board_id: with download.py it is the J-Link serial, the same for all the boards if they are
    # downloaded with one J-Link (with ble_download.py it is the BLE address).
    # Two recordings of the same sensor are caught by the sensor_pos check above.
    if(not all(np.allclose(s, sources[0]) for s in sources)):
        raise ValueError(f"source_pos differs between the YAML files: {[s[:2].tolist() for s in sources]}")

    # Common time interval of the 4 boards, uniform grid at FS_OUT (central clock)
    t_start = max(c["t"][0] for c in channels)
    t_end = min(c["t"][-1] for c in channels)
    if(t_end <= t_start):
        raise RuntimeError("The recordings do not overlap in time")
    t_out = t_start + np.arange(int((t_end - t_start) * FS_OUT) + 1) / FS_OUT

    out = np.zeros((len(t_out), N_SENSORS), dtype=np.float32)   # (T, N): wavfile wants one column per channel
    print(f"{'ch':>2} | {'board':>10} | {'sensor [m]':>10} | {'ODR [Hz]':>8} | {'saturated':>9} | file")
    for ch, c in enumerate(channels):
        keep = (c["t"] >= t_start) & (c["t"] <= t_end)
        n_sat = int(np.sum(np.abs(c["raw"][keep].astype(int)) >= INT16_LIMIT))
        out[:, ch] = CubicSpline(c["t"], c["acc"])(t_out)
        odr = (len(c["t"]) - 1) / (c["t"][-1] - c["t"][0])
        print(f"{ch:>2} | {c['board']:>10} | {str(TRAIN_SENSOR_POS[ch, :2].tolist()):>10} | {odr:>8.1f} | {n_sat:>9} | "
              f"{c['file'].name}")
        if(n_sat > 0):
            print(f"   warning: channel {ch} has {n_sat} saturated samples (+-2 g)")

    rec_name = f"rec{len(data['recordings']):04d}.wav"
    wavfile.write(ds_dir / rec_name, FS_OUT, out)
    data["recordings"].append({"file": rec_name, "source_pos": sources[0].tolist(), "n_samples": len(t_out),
                               "raw_files": [c["file"].name for c in channels]})
    with open(ds_dir / "dataset.json", "w") as f:         # written last, as in the simulator
        json.dump(data, f, indent=2)

    print(f"\n{ds_dir / rec_name}: {len(t_out)} samples ({len(t_out) / FS_OUT:.2f} s), source {sources[0][:2].tolist()} m, "
          f"{len(data['recordings'])} recordings in the dataset")


if __name__ == "__main__":
    main()
