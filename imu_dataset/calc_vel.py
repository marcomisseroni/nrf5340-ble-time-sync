import numpy as np
import argparse
import yaml
import pywt
import shutil
import matplotlib.pyplot as plt

from scipy.interpolate import CubicSpline
from scipy import signal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "imu_dataset" / "data"
RAW_DIR = DATA_DIR / "raw"          # recordings downloaded by download.py (.npz + .yaml)
WAV_DIR = DATA_DIR / "wav" / "steps"  # single steps for the simulator, written by generate_wav.py
SPEED_DIR = DATA_DIR / "speed"
SIM_DIR = ROOT.parent / "localization_algorithms" / "sim"       # simulator repo, next to this repo
SIM_SPEED_DIR = SIM_DIR / "speed"                               # copy of the speed files, read by the simulator
SIM_WAV_DIR = SIM_DIR / "test_signals" / "real_steps"           # copy of the WAVs, read by the simulator

LOW_CUTOFF = 150    # Low cutoff must account for the relative dim of wavelt and window, if the wavelet * scale is too big respect to the window the estimate is bad
HIGH_CUTOFF = 3000
N_SCALES = 100
V_MIN = 100

def init() -> argparse.Namespace:
    """
    Parses the arguments.
    """
    files = sorted(RAW_DIR.glob("*.npz"))

    if(len(files) < 2):
        raise RuntimeError("Not enough files, at least 2 files are required")

    if1 = files[0]
    if2 = files[1]
    parser = argparse.ArgumentParser(description="Compute the speed of the vibration waves in the ground.")
    parser.add_argument("--if1", default=if1, type=Path, help="Input file 1")
    parser.add_argument("--if2", default=if2, type=Path, help="Input file 2")
    parser.add_argument("--odir", default=SPEED_DIR, type=Path, help="Output directory")
    args = parser.parse_args()
    args.odir.mkdir(parents=True, exist_ok=True)
    return args

def mirror(files: list[Path], dst: Path) -> None:
    """
    Copies the given files into dst (folder of the simulator repo), so they can be committed there.
    If the simulator repo is not next to this repo, it only prints a warning.
    """
    if(not dst.parent.is_dir()):
        print(f"warning: {dst.parent} not found, files not copied to the simulator repo")
        return
    dst.mkdir(exist_ok=True)
    for f in files:
        shutil.copy2(f, dst / f.name)
    print(f"{len(files)} files copied to {dst}")

def read_distance(args: argparse.Namespace) -> float:
    """
    Distance between the two sensors in m, from the "distance" field of the .yaml of if1 or, if empty there, of if2.
    """
    if1 = args.if1
    if2 = args.if2
    yaml1 = if1.with_suffix(".yaml")
    yaml2 = if2.with_suffix(".yaml")
    with open(yaml1, "r") as f:
        yaml_dict1 = yaml.safe_load(f)
    with open(yaml2, "r") as f:
        yaml_dict2 = yaml.safe_load(f)
    if((yaml_dict1["distance"] == "" or yaml_dict1["distance"] is None) and (yaml_dict2["distance"] == "" or yaml_dict2["distance"] is None)):
        raise RuntimeError("Distance between sensors not found in yaml files")
    if(yaml_dict1["distance"] != "" and yaml_dict1["distance"] is not None):
        distance = yaml_dict1["distance"]
    else:
        distance = yaml_dict2["distance"]
    return float(distance)

def axis_names(acc: np.ndarray) -> str:
    """
    Axes stored in the columns of acc (from the .npz of download.py): "XYZ" with 3 columns (firmware with RECORD_XY 1),
    "Z" with 1 column (RECORD_XY 0). Z is always the last column.
    """
    if(acc.ndim != 2 or acc.shape[1] not in (1, 3)):
        raise ValueError(f"unexpected acc shape {acc.shape}, expected (samples, 3) or (samples, 1)")
    return "XYZ" if acc.shape[1] == 3 else "Z"

def axis_col(acc: np.ndarray, axis: int) -> int:
    """
    Column of acc that holds axis (0 = X, 1 = Y, 2 = Z). Error if that axis was not recorded.
    """
    names = axis_names(acc)
    if("XYZ"[axis] not in names):
        raise ValueError(f"axis {'XYZ'[axis]} not recorded: this file has only {names} (firmware with RECORD_XY 0)")
    return names.index("XYZ"[axis])

def common_axes(acc1: np.ndarray, acc2: np.ndarray) -> tuple[np.ndarray, np.ndarray, str]:
    """
    Keeps only the axes present in both recordings: all 3 if both have X, Y, Z, otherwise only Z (last column).
    Returns (acc1, acc2, names).
    """
    n1 = axis_names(acc1)
    n2 = axis_names(acc2)
    if(n1 == n2):
        return acc1, acc2, n1
    return acc1[:, -1:], acc2[:, -1:], "Z"

def timestamp_interp(timestamp_vec: np.ndarray, sample_vec: np.ndarray) -> np.ndarray:
    """
    The board collects just 1 timestamp every 128 samples so to find the complete timestamp vector
    we can use interpolation.
    """
    idx_vec = np.zeros(len(timestamp_vec))
    for i in range(len(idx_vec)):
        idx_vec[i] = 128 * (i + 1) - 1

    idx_complete = np.arange(0, len(sample_vec), 1)
    
    # Correction for timestamps before the first timestamp recorded
    T = (timestamp_vec[1] - timestamp_vec[0]) / 128
    idx_before = np.arange(0, 127, 1)                                   # samples 0..126, before the first timestamp (sample 127)
    corr_timestamps = timestamp_vec[0] - (127 - idx_before) * T         # go back from ts[0] one period per sample
    ts = np.interp(idx_complete, idx_vec, timestamp_vec)
    ts[:len(corr_timestamps)] = corr_timestamps
    return ts

def compute_wavelet_t(fs: float, data: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """
    Calculation of the wavelet transform.
    """
    freq = np.geomspace(LOW_CUTOFF, HIGH_CUTOFF, N_SCALES)
    scales = pywt.central_frequency('cmor1.5-1.0') * fs / freq
    coefs, f = pywt.cwt(data, scales, 'cmor1.5-1.0', sampling_period=1/fs, method='fft', axis=-1)
    return coefs, f

def acc_interp(acc_y1: np.ndarray, acc_y2: np.ndarray, ts1: np.ndarray, ts2: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    To compute the cross-correlation the 2 signals must have the same sampling frequency so we extract 
    from acc_y1 all the common samples with acc_y2 and then we interpolate the samples of acc_y2 using as
    timestamps vector the timestamps of acc_y1. Since we need it for the cross-correlation we can interpolate
    acc_y2 before computing the wavelet transform so we have just 1 vector of scales.
    """
    acc_y1 = (acc_y1 - np.mean(acc_y1)) * 0.061 * 1e-3  # Subtract mean and convert in g
    acc_y2 = (acc_y2 - np.mean(acc_y2)) * 0.061 * 1e-3    
    start = max(ts1[0], ts2[0])
    end = min(ts1[-1], ts2[-1])
    start_idx = [i for i, x in enumerate(ts1) if x >= start][0]
    end_idx = [i for i, x in enumerate(ts1) if x <= end][-1]
    acc_y1 = acc_y1[start_idx:end_idx + 1]
    ts1 = ts1[start_idx:end_idx + 1]
    acc_y2_curve = CubicSpline(ts2, acc_y2)
    acc_y2 = acc_y2_curve(ts1)
    return acc_y1, acc_y2, ts1

def find_step(acc_y1: np.ndarray, acc_y2: np.ndarray, ts1: np.ndarray, fs: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Find the strongest peak of acc_y1 (ignoring the first and last 0.1 s) and cut the window
    [peak - 20 ms, peak + 40 ms] from both signals (same indices: acc_y2 is already on the time grid of acc_y1),
    to compute the wavelet transform only on that window. Returns (window1, window2, ts_step).
    """
    margin = int(0.1 * fs)
    max_idx = np.argmax(abs(acc_y1[margin:-margin])) + margin
    pre_margin = int(0.02 * fs)
    post_margin = int(0.04 * fs)
    window1 = acc_y1[max_idx - pre_margin : max_idx + post_margin + 1]
    window2 = acc_y2[max_idx - pre_margin : max_idx + post_margin + 1]
    ts_step = ts1[max_idx - pre_margin : max_idx + post_margin + 1]
    return window1, window2, ts_step

def plot_wavelet(coefs1: np.ndarray, coefs2: np.ndarray, ts_step: np.ndarray, freq: np.ndarray) -> None:
    """
    Scalograms of the two step windows, in the same style as the spectrogram in plots.py:
    rows = sensor 1, sensor 2 (shared time axis, so the delay between them is visible), colour = |CWT coefficient| in dB (20 * log10), viridis.
    Same colour scale in both panels (5th to 99.9th percentile of all values), so they can be compared directly.
    The figure is shown by the plt.show() in plot_vel.
    """
    t_ms = (ts_step - ts_step[0]) * 1e-6
    dbs = [20 * np.log10(np.abs(c) + 1e-20) for c in (coefs1, coefs2)]   # + 1e-20 avoids log10(0)
    all_db = np.concatenate([db.ravel() for db in dbs])
    vmin, vmax = np.percentile(all_db, 5), np.percentile(all_db, 99.9)

    fig, axs = plt.subplots(2, 1, figsize=(14, 8), sharex=True, sharey=True)
    for ax, db, name in zip(axs, dbs, ("sensor 1 (if1)", "sensor 2 (if2, interpolated)")):
        mesh = ax.pcolormesh(t_ms, freq, db, shading="nearest", vmin=vmin, vmax=vmax, cmap="viridis")
        ax.set_title(name, fontsize=9)
        ax.set_ylabel("frequency [Hz]")
    axs[-1].set_xlabel("time from window start [ms]")
    fig.colorbar(mesh, ax=axs, label="|CWT coefficient| [dB]")
    fig.suptitle(f"Wavelet transform (cmor1.5-1.0, {N_SCALES} scales, {LOW_CUTOFF}-{HIGH_CUTOFF} Hz)")

def plot_vel(window1: np.ndarray, window2: np.ndarray, ts_step: np.ndarray,
             freq: np.ndarray, vel_vec: np.ndarray) -> None:
    """
    Top: the two signals in the step window. Bottom: wave speed vs frequency.
    """
    t_ms = (ts_step - ts_step[0]) * 1e-6
    fig, (ax_sig, ax_vel) = plt.subplots(2, 1, figsize=(12, 8))

    ax_sig.plot(t_ms, window1 * 1e3, label="sensor 1 (if1)")
    ax_sig.plot(t_ms, window2 * 1e3, label="sensor 2 (if2, interpolated)")
    ax_sig.set_xlabel("time from window start [ms]")
    ax_sig.set_ylabel("acceleration Y [mg]")
    ax_sig.set_title("Step window")
    ax_sig.legend()
    ax_sig.grid(True)

    ax_vel.semilogx(freq, vel_vec, "o-")
    ax_vel.set_xlabel("frequency [Hz]")
    ax_vel.set_ylabel("speed [m/s]")
    ax_vel.set_title("Wave speed vs frequency")
    ax_vel.grid(True, which="both")

    plt.tight_layout()
    plt.show()

def print_vel(freq: np.ndarray, time_lags: np.ndarray, vel_vec: np.ndarray, distance: float) -> None:
    """
    Prints the wave speed found for every frequency as a table.
    """
    print(f"distance = {distance} m")
    print(f"{'freq [Hz]':>10} | {'delay [ms]':>10} | {'speed [m/s]':>11}")
    print(f"{'-' * 10}-+-{'-' * 10}-+-{'-' * 11}")
    for f, dt, v in zip(freq, time_lags, vel_vec):
        print(f"{f:>10.1f} | {dt * 1e3:>10.3f} | {v:>11.1f}")

def main() -> None:
    args = init()
    data1 = np.load(args.if1)
    data2 = np.load(args.if2)
    acc1 = data1["acc"] # shape is (samples, 3) or (samples, 1) with only Z
    ts1 = timestamp_interp(np.float64(data1["timestamp"]), acc1)
    acc2 = data2["acc"]
    ts2 = timestamp_interp(np.float64(data2["timestamp"]), acc2)
    acc_y1 = acc1[:, axis_col(acc1, 1)]     # Y: error on a Z-only recording
    acc_y2 = acc2[:, axis_col(acc2, 1)]
    acc_y1, acc_y2, ts1 = acc_interp(acc_y1, acc_y2, ts1, ts2)
    T = np.mean(np.diff(ts1))
    fs = 1e9 / T
    window1, window2, ts_step = find_step(acc_y1, acc_y2, ts1, fs)
    coefs_wv_w1, f1 = compute_wavelet_t(fs, window1)
    coefs_wv_w2, _ = compute_wavelet_t(fs, window2)
    plot_wavelet(coefs_wv_w1, coefs_wv_w2, ts_step, f1)

    time_lags = np.zeros(N_SCALES)
    distance = read_distance(args)
    max_lag = distance / V_MIN

    for i in range(N_SCALES):
        w1 = abs(coefs_wv_w1[i, :]) - np.mean(abs(coefs_wv_w1[i, :]), axis=-1)
        w2 = abs(coefs_wv_w2[i, :]) - np.mean(abs(coefs_wv_w2[i, :]), axis=-1)
        cc = signal.correlate(w1, w2, mode="full")         
        corr_lags = signal.correlation_lags(len(coefs_wv_w1[i, :]), len(coefs_wv_w2[i, :]), mode="full")
        mask = abs(corr_lags) / fs < max_lag    # corr_lags in samples, max_lag in seconds
        cc = cc[mask]
        corr_lags = corr_lags[mask]
        if(np.argmax(cc) != 0 and np.argmax(cc) != len(cc) - 1):
            time_lags[i] = corr_lags[np.argmax(cc)] / fs
        else:
            time_lags[i] = np.nan

    time_lags[time_lags >= 0] = np.nan     # correlate(w1, w2): S2 later than S1 gives a negative lag

    vel_vec = distance / abs(time_lags)
    print_vel(f1, time_lags, vel_vec, distance)
    plot_vel(window1, window2, ts_step, f1, vel_vec)


if __name__ == "__main__":
    main()