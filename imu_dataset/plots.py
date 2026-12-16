import argparse
import itertools
import matplotlib.pyplot as plt
import numpy as np
import yaml

from pathlib import Path
from scipy import signal

import calc_vel as cv               # axes of a recording (axis_names)

DATA_DIR = Path(__file__).resolve().parent / "data" / "raw"

COUNTER_BDR = 128                  # samples between two timestamps, must match COUNTER_BDR_REG2 in conn_time_sync/src/imu.c
SENSITIVITY_G_PER_LSB = 0.061e-3   # LSM6DSV16BX at +-2 g (datasheet: 0.061 mg/LSB)
SPEC_NPERSEG = 256                 # samples per spectrogram segment: ~34 ms long, ~29 Hz resolution
SPEC_STEP = 64                     # spectrogram hop: a new column every ~8.5 ms (75 % overlap)
PRE_S = 0.02                       # step window: [peak - 20 ms, peak + 40 ms]
POST_S = 0.04
SEG_S = 0.3                        # peaks closer than this to the start or the end of the recording are dropped
HP_CUTOFF = 80                     # Hz, high-pass used only for step detection
K_DET = 12                         # a step is a peak above K_DET * noise sigma
STEP_DIST_S = 0.3                  # minimum distance between two steps


def board_label(path: Path) -> str:
    """
    Short name of a recording for legends and titles: file name (download time) and, if the .yaml sidecar
    written by download.py / ble_download.py has it, the sensor position, e.g. "16-01-46 [0.0, 4.0]".
    """
    label = path.stem.split("_")[1]                         # <date>_<time>_<board_id>: keep the time
    meta_path = path.with_suffix(".yaml")
    if meta_path.exists():
        meta = yaml.safe_load(meta_path.read_text()) or {}
        if meta.get("sensor_pos"):
            label += f" {meta['sensor_pos']}"
    return label


def find_steps(acc1: np.ndarray, acc2: np.ndarray, fs: float) -> np.ndarray:
    """
    Step detection on two sensors (or one: pass the same array twice) and all the recorded axes.
    - high-pass at HP_CUTOFF, to remove offset and slow movements
    - noise sigma of every axis = median(|a|) / 0.6745 (for Gaussian noise median(|a|) = 0.6745 sigma;
      the steps are short, so they do not change the median)
    - a step is a peak where at least one axis of one sensor is above K_DET * sigma, at least STEP_DIST_S apart
    Peaks closer than SEG_S to the start or to the end are dropped, too close to the edges
    (this also drops the start-up spike in the first samples).
    Returns the sample indices of the steps.
    """
    sos = signal.butter(4, HP_CUTOFF, "highpass", fs=fs, output="sos")
    snr = np.zeros(len(acc1))
    for acc in (acc1, acc2):
        h = np.abs(signal.sosfiltfilt(sos, acc, axis=0))
        sigma = np.median(h, axis=0) / 0.6745
        snr = np.maximum(snr, (h / sigma).max(axis=1))
    peaks, _ = signal.find_peaks(snr, height=K_DET, distance=int(STEP_DIST_S * fs))
    seg = int(SEG_S * fs)
    return peaks[(peaks >= seg) & (peaks < len(acc1) - seg)]


def load(path: Path) -> tuple[np.ndarray, np.ndarray]:
    """
    Loads one recording. Returns (t, acc_g):
    t is the time of every sample in s (central clock), from a linear fit of the timestamps vs sample index,
    so it uses the real ODR of that IMU. Timestamp k belongs to sample index (k + 1) * COUNTER_BDR - 1.
    acc_g is an (N, 3) array in g with X, Y, Z, or (N, 1) with only Z.
    """
    d = np.load(path)
    acc_g = d["acc"].astype(np.float64) * SENSITIVITY_G_PER_LSB
    ts = d["timestamp"].astype(np.int64)    # ns, already corrected for the +1 RTC tick error by download.py

    ts_idx = (np.arange(len(ts)) + 1) * COUNTER_BDR - 1
    ts_rel = (ts - ts[0]).astype(np.float64)               # relative to ts[0]: small values, no float64 precision loss
    slope, intercept = np.polyfit(ts_idx, ts_rel, 1)        # slope = ns per sample

    t = (np.arange(len(acc_g)) * slope + intercept + ts[0]) / 1e9
    return t, acc_g


def spectrogram(x: np.ndarray, fs: float, nperseg: int, step: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Cuts x (mean removed) into segments of nperseg samples, one every step samples, applies a Hann window
    to each one and computes its one-sided power spectral density.
    Returns (centers, f, psd): centers = index of the central sample of each segment,
    f = frequencies in Hz, psd = 2D array (segments x frequencies) in unit of x ^2 / Hz.
    """
    x = x - x.mean()
    w = np.hanning(nperseg)
    starts = np.arange(0, len(x) - nperseg + 1, step)
    psd = np.array([np.abs(np.fft.rfft(w * x[s:s + nperseg])) ** 2 for s in starts])
    psd /= fs * np.sum(w ** 2)      # normalization to unit^2 / Hz
    psd[:, 1:-1] *= 2               # one-sided spectrum: fold the negative frequencies (not DC and Nyquist)
    f = np.fft.rfftfreq(nperseg, 1 / fs)
    return starts + nperseg // 2, f, psd


def cross_corr(a: np.ndarray, b: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """
    Normalized cross-correlation of two signals with the same length and the same sample times.
    Returns (lags, r): r[k] = sum_i a[i + k] * b[i] / (N * std_a * std_b), lags from -(N-1) to N-1 samples.
    A peak at a positive lag means a is delayed with respect to b.
    Done with the FFT (zero-padded to avoid the circular wrap), because np.correlate is O(N^2).
    """
    a = a - a.mean()
    b = b - b.mean()
    n = len(a)
    nfft = 1 << (2 * n - 1).bit_length()
    r = np.fft.irfft(np.fft.rfft(a, nfft) * np.conj(np.fft.rfft(b, nfft)), nfft)
    r = np.concatenate((r[-(n - 1):], r[:n])) / (n * a.std() * b.std())
    lags = np.arange(-(n - 1), n)
    return lags, r


def psd_acf(x: np.ndarray, fs: float, window: bool = False) -> tuple[np.ndarray, np.ndarray]:
    """
    One-sided PSD of x (mean removed) as the Fourier transform of its autocorrelation (Wiener-Khinchin).
    - optional Hann window on x (for short segments, so the sharp cut at the edges does not spread energy)
    - autocorrelation r[k] = sum_i xw[i + k] * xw[i], lags from -(N-1) to N-1 samples
    - S(f) = sum_k r[k] * exp(-j 2 pi f k dt) / (fs * sum(w^2)), real because r is symmetric
      (without window sum(w^2) = N, so r / N is the biased autocorrelation, which keeps the PSD >= 0)
    - one-sided: the negative frequencies are folded onto the positive ones (x 2, not DC and Nyquist)
    Returns (f, psd): f in Hz from 0 to fs / 2, psd in unit of x ^2 / Hz.
    Without window the integral of psd over f is the variance of x.
    """
    x = x - x.mean()
    n = len(x)
    w = np.hanning(n) if window else np.ones(n)
    nfft = 1 << (2 * n - 1).bit_length()                   # >= 2N - 1, so the FFT products do not wrap around
    X = np.fft.rfft(w * x, nfft)
    r = np.fft.irfft(X * np.conj(X), nfft)                 # r[k] for k >= 0 at index k, k < 0 at the end
    psd = np.fft.rfft(r).real / (fs * np.sum(w ** 2))      # r is symmetric, so its transform is real
    psd[1:-1] *= 2
    f = np.fft.rfftfreq(nfft, 1 / fs)
    return f, np.maximum(psd, 0)                           # rounding can give tiny negative values


def step_psd(x: np.ndarray, fs: float, peaks: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    PSD of every step: x cut on [peak - PRE_S, peak + POST_S] (short,
    so most of the reflections in the tail are left out), Hann window, psd_acf.
    Averaging the steps reduces the scatter of the estimate: the std of one bin goes down by sqrt(number of steps).
    Returns (f, psds, mean): psds = 2D array (steps x frequencies), mean = average over the steps.
    """
    pre = int(PRE_S * fs)
    post = int(POST_S * fs)
    psds = []
    for p in peaks:
        f, psd = psd_acf(x[p - pre : p + post + 1], fs, window=True)
        psds.append(psd)
    psds = np.array(psds)
    return f, psds, psds.mean(axis=0)


def main() -> None:
    parser = argparse.ArgumentParser(description="Plot all the recordings of one run together: acceleration, "
                                                 "spectrogram, PSD of the steps and cross-correlation of every pair.")
    parser.add_argument("run_dir", type=Path,
                        help=f"folder of the run with the .npz files: a path, or a subfolder name of {DATA_DIR} (e.g. source00)")
    args = parser.parse_args()

    run_dir = args.run_dir
    if not run_dir.is_dir() and (DATA_DIR / run_dir).is_dir():
        run_dir = DATA_DIR / run_dir
    if not run_dir.is_dir():
        raise SystemExit(f"Error: folder {args.run_dir} not found (also not in {DATA_DIR})")

    paths = sorted(run_dir.glob("*.npz"))                   # sorted by name = by download time
    if len(paths) < 2:
        raise SystemExit(f"Error: {run_dir} has {len(paths)} .npz files, at least 2 are needed")

    boards = []                                             # one (path, label, t, acc) per recording
    for p in paths:
        t, acc = load(p)
        boards.append((p, board_label(p), t, acc))
        print(f"{len(boards) - 1}: {p.name}  {boards[-1][1]}")

    # Keep only the axes present in all the recordings: all 3 if every file has X, Y, Z, otherwise only Z.
    axes = "XYZ" if all(cv.axis_names(b[3]) == "XYZ" for b in boards) else "Z"
    boards = [(p, lab, t, acc[:, -len(axes):]) for p, lab, t, acc in boards]
    n_ax = len(axes)
    n_b = len(boards)
    title = f"{run_dir.name} ({n_b} boards)"

    # Acceleration: one row per board, one column per axis, same time axis (central clock) and same y scale,
    # so the arrival of a step can be compared between the boards by looking down a column.
    # t0 = first sample of the earliest recording, so the x axis starts near 0.
    t0 = min(b[2][0] for b in boards)
    fig, axs = plt.subplots(n_b, n_ax, figsize=(12 + 2 * (n_ax - 1), 2.2 * n_b), sharex=True, sharey=True, squeeze=False)
    for k, (p, lab, t, acc) in enumerate(boards):
        for i in range(n_ax):
            ax = axs[k, i]
            ax.plot(t - t0, acc[:, i], linewidth=0.5, color=f"C{k}")
            ax.set_title(f"{k}: {lab}  acc {axes[i]}, start {(t[0] - t0) * 1e6:.1f} us", fontsize=9)
            ax.grid(True)
        axs[k, 0].set_ylabel("acc [g]")
    for ax in axs[-1]:
        ax.set_xlabel("time [s] (central clock, from the first sample)")
    fig.suptitle(f"{title}: acceleration")
    fig.tight_layout()

    # Spectrogram: one row per board, one column per axis. Colour = ASD in dB re 1 ug/sqrt(Hz).
    # Same colour scale in all panels, so the boards and the axes can be compared directly.
    # Each file uses its own real sample rate, so the frequency axes are correct even if the ODRs differ.
    specs = []
    for p, lab, t, acc in boards:
        for i in range(n_ax):
            centers, f, psd = spectrogram(acc[:, i], 1 / np.mean(np.diff(t)), SPEC_NPERSEG, SPEC_STEP)
            specs.append((t[centers] - t0, f, 10 * np.log10(psd / 1e-12)))   # 1e-12 g^2/Hz = (1 ug)^2/Hz
    all_db = np.concatenate([s[2].ravel() for s in specs])
    vmin, vmax = np.percentile(all_db, 5), np.percentile(all_db, 99.9)

    fig, axs = plt.subplots(n_b, n_ax, figsize=(14 + 3 * (n_ax - 1), 2.5 * n_b), sharex=True, sharey=True, squeeze=False)
    for j, (tc, f, db) in enumerate(specs):
        k, i = divmod(j, n_ax)
        ax = axs[k, i]
        mesh = ax.pcolormesh(tc, f, db.T, shading="nearest", vmin=vmin, vmax=vmax, cmap="viridis")
        ax.set_title(f"{k}: {boards[k][1]}  {axes[i]}", fontsize=9)
        if i == 0:
            ax.set_ylabel("frequency [Hz]")
    for ax in axs[-1]:
        ax.set_xlabel("time [s] (central clock, from the first sample)")
    fig.colorbar(mesh, ax=axs, label="ASD [dB re 1 ug/sqrt(Hz)]")
    fig.suptitle(f"{title}: spectrogram ({SPEC_NPERSEG} samples per segment, hop {SPEC_STEP}, Hann)")

    # PSD of the steps: every recording has its own steps (detected on its axes with find_steps),
    # one PSD per step (psd_acf on the step window), then the average over the steps.
    # Left axis: PSD normalized to the total energy, linear, thin lines = single steps, thick line = average.
    # Right axis: cumulative energy of the average in % (integral of the PSD from 0 to f divided by the total),
    # so the frequency below which e.g. 90 % of the energy of a step lies can be read directly.
    steps = []
    for p, lab, t, acc in boards:
        fs = 1 / np.mean(np.diff(t))
        steps.append((fs, find_steps(acc, acc, fs)))
    fig, axs = plt.subplots(n_ax, 1, figsize=(12, 3.5 * n_ax), sharex=True, squeeze=False)
    axs = axs[:, 0]
    for i, ax in enumerate(axs):
        ax_cum = ax.twinx()
        ymax = 0                    # y limit from the averages only: the single steps have higher, narrower peaks
        for k, ((p, lab, t, acc), (fs, peaks)) in enumerate(zip(boards, steps)):
            if(len(peaks) == 0):
                continue
            f, psds, mean = step_psd(acc[:, i], fs, peaks)
            df = f[1] - f[0]
            # linear scale, every curve divided by its own total energy: % of the energy in 100 Hz around f.
            # This shows how the energy is distributed over frequency (a dB scale makes it look flat) and
            # makes the boards comparable even if one is much weaker. Area under each curve = 100 % * (total / 100 Hz).
            dens = lambda x: 1e4 * x / (np.sum(x) * df)
            for psd in psds:
                ax.plot(f, dens(psd), color=f"C{k}", linewidth=0.3, alpha=0.2)
            ymax = max(ymax, dens(mean).max())
            ax.plot(f, dens(mean), color=f"C{k}", linewidth=1.5, label=f"{k}: {lab}, {len(peaks)} steps")
            cum = np.cumsum(mean)
            ax_cum.plot(f, 100 * cum / cum[-1], color=f"C{k}", linewidth=1.2, linestyle="--")
        ax.set_ylabel(f"{axes[i]}: energy [% per 100 Hz]")
        ax.set_ylim(0, 1.2 * ymax if ymax > 0 else 1)
        ax_cum.set_ylabel("cumulative energy [%]")
        ax_cum.set_ylim(0, 100)
        ax.grid(True)
        ax_cum.legend(*ax.get_legend_handles_labels(), loc="upper right")     # on ax_cum, so it is drawn above the dashed lines
    axs[-1].set_xlabel("frequency [Hz]")
    fig.suptitle(f"{title}: PSD of the steps (FFT of the autocorrelation, window "
                 f"[-{PRE_S * 1e3:.0f}, +{POST_S * 1e3:.0f}] ms around the peak, Hann), "
                 f"average over the steps (thick) and cumulative energy (dashed)", fontsize=10)
    fig.tight_layout()

    # Cross-correlation of every pair of boards: the IMUs have different ODRs, so all the signals are first
    # linearly interpolated onto one uniform time grid that covers only the time interval present in all recordings.
    t_start = max(b[2][0] for b in boards)
    t_end = min(b[2][-1] for b in boards)
    if t_end <= t_start:
        raise SystemExit("Error: the recordings do not overlap in time")
    dt = np.mean([np.mean(np.diff(b[2])) for b in boards])
    grid = np.arange(t_start, t_end, dt)

    pairs = list(itertools.combinations(range(n_b), 2))
    fig, axs = plt.subplots(len(pairs), n_ax, figsize=(12 + 2 * (n_ax - 1), 2.2 * len(pairs)),
                            sharex=True, sharey=True, squeeze=False)
    for row, (ka, kb) in enumerate(pairs):
        for i in range(n_ax):
            a = np.interp(grid, boards[ka][2], boards[ka][3][:, i])
            b = np.interp(grid, boards[kb][2], boards[kb][3][:, i])
            lags, r = cross_corr(a, b)
            lag_ms = lags * dt * 1e3
            j = np.argmax(np.abs(r))
            ax = axs[row, i]
            ax.plot(lag_ms, r, linewidth=0.7)
            ax.axvline(lag_ms[j], color="r", linestyle="--", linewidth=0.8)
            ax.set_title(f"{ka} vs {kb}, {axes[i]}: peak r = {r[j]:.3f} at lag {lag_ms[j]:.3f} ms", fontsize=9)
            ax.grid(True)
            print(f"{ka} vs {kb} {axes[i]}: peak r = {r[j]:.3f} at lag {lag_ms[j]:.3f} ms")
        axs[row, 0].set_ylabel("xcorr")
    for ax in axs[-1]:
        ax.set_xlabel("lag [ms] (positive = first board delayed with respect to the second)")
    fig.suptitle(f"{title}: cross-correlation of every pair, {len(grid)} samples, "
                 f"grid step {dt * 1e6:.2f} us, overlap {t_end - t_start:.3f} s")
    fig.tight_layout()

    plt.show()


if __name__ == "__main__":
    main()
