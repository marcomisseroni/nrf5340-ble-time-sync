import numpy as np
import argparse
import matplotlib.pyplot as plt

from scipy import signal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "imu_dataset" / "data"
RAW_DIR = DATA_DIR / "raw"          # recordings downloaded by download.py (.npz + .yaml)

N_LIST = [4096, 2048, 1024, 512, 256, 128]  # window lengths in samples, from long (fine frequency) to short (fine time)
HOP = 32                                    # shift between windows in samples, same for every N so the time grid is the same
SEGMENT_S = 0.5                             # seconds kept before and after the strongest peak
MAX_FREQ = 3000                             # upper limit of the frequency axis in the plot [Hz]

def init() -> argparse.Namespace:
    """
    Parses the arguments.
    """
    parser = argparse.ArgumentParser(description="STFT of a recording with windows of different length.")
    parser.add_argument("--if1", required=True, type=Path, help=f"Input .npz file (recordings are in the subfolders of {RAW_DIR})")
    parser.add_argument("--axis", default="Z", choices=["X", "Y", "Z"], help="Axis to analyse (X and Y only in recordings with RECORD_XY 1)")
    args = parser.parse_args()
    return args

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

def find_segment(acc: np.ndarray, fs: float) -> tuple[np.ndarray, int]:
    """
    Keeps SEGMENT_S seconds before and after the strongest peak (a step), clamped to the recording.
    Returns (segment, index of its first sample in acc).
    """
    half = int(SEGMENT_S * fs)
    max_idx = np.argmax(np.abs(acc))
    start = max(max_idx - half, 0)
    end = min(max_idx + half, len(acc))
    return acc[start:end], start

def compute_stft(x: np.ndarray, fs: float, N: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Spectrogram of x with a Hann window of N samples.
    scale_to="psd" divides by the window energy and fs, so the values are in g^2/Hz and do not grow with N:
    without it the same signal gives bigger numbers with longer windows and the colours of the panels are not comparable.
    Returns (f [Hz], t [s from the start of x, centre of each window], S [g^2/Hz], shape (len(f), len(t))).
    """
    win = signal.windows.hann(N, sym=False)
    SFT = signal.ShortTimeFFT(win, hop=HOP, fs=fs, scale_to="psd")
    S = SFT.spectrogram(x)
    return SFT.f, SFT.t(len(x)), S

def plot_stft(results: list[tuple[np.ndarray, np.ndarray, np.ndarray]], x: np.ndarray, fs: float, axis: str, title: str) -> None:
    """
    Top: the segment in time. Below: one spectrogram per window length, same colour scale (5th to 99.9th
    percentile of all values in the plotted band), so the panels can be compared directly.
    """
    t_x = np.arange(len(x)) / fs
    dbs = [10 * np.log10(S + 1e-20) for _, _, S in results]    # S is a power: 10*log10. + 1e-20 avoids log10(0)
    in_band = [db[f <= MAX_FREQ] for db, (f, _, _) in zip(dbs, results)]
    all_db = np.concatenate([db.ravel() for db in in_band])
    vmin, vmax = np.percentile(all_db, 5), np.percentile(all_db, 99.9)

    fig, axs = plt.subplots(len(results) + 1, 1, figsize=(12, 2.2 * (len(results) + 1)), sharex=True)
    axs[0].plot(t_x * 1e3, x * 1e3, lw=0.6)
    axs[0].set_ylabel(f"acc {axis} [mg]")
    axs[0].grid(True)

    for ax, db, N, (f, t, _) in zip(axs[1:], dbs, N_LIST, results):
        mesh = ax.pcolormesh(t * 1e3, f, db, shading="nearest", vmin=vmin, vmax=vmax, cmap="viridis")
        ax.set_ylim(0, MAX_FREQ)
        ax.set_ylabel("f [Hz]")
        ax.set_title(f"N = {N}:  T = {N / fs * 1e3:.1f} ms,  Δf = {fs / N:.1f} Hz", fontsize=9)
    axs[-1].set_xlim(0, t_x[-1] * 1e3)    # hide the windows that are partly outside the segment (zero padded)
    axs[-1].set_xlabel("time from segment start [ms]")
    fig.colorbar(mesh, ax=axs, label="PSD [dB re 1 g²/Hz]")
    fig.suptitle(title, fontsize=10)
    plt.show()

def main() -> None:
    args = init()
    data1 = np.load(args.if1)
    acc1 = data1["acc"] # shape is (samples, 3) or (samples, 1) with only Z
    ts1 = timestamp_interp(np.float64(data1["timestamp"]), acc1)
    acc = acc1[:, axis_col(acc1, "XYZ".index(args.axis))]  # error if the axis was not recorded
    acc = (acc - np.mean(acc)) * 0.061 * 1e-3  # Subtract mean and convert in g
    T = np.mean(np.diff(ts1))
    fs = 1e9 / T

    x, start = find_segment(acc, fs)
    results = [compute_stft(x, fs, N) for N in N_LIST]
    plot_stft(results, x, fs, args.axis,
              f"{args.if1.name}, {args.axis} axis, segment from {start / fs:.2f} s, fs = {fs:.1f} Hz, hop = {HOP}")


if __name__ == "__main__":
    main()
