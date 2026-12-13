import numpy as np
import argparse
import yaml
import matplotlib.pyplot as plt

from scipy import signal
from scipy.interpolate import CubicSpline
from scipy.io import wavfile
from pathlib import Path

import calc_vel as cv

DEFAULT_INPUT = cv.RAW_DIR / "2026-11-30_12-47-03_802005769.npz"     # sensor closer to the source, setup kept as reference
OUT_DIR = cv.WAV_DIR        # given to the simulator as signal_pool

AXIS = 2                    # Z (vertical): the only axis whose wave (flexural) and speed do not depend on the direction
                            # of the source; on X and Y longitudinal and shear waves mix depending on the angle
SENSITIVITY_G_PER_LSB = 0.061e-3    # LSM6DSV16BX at +-2 g
INT16_LIMIT = 32767         # |raw| >= this value means that the sample is saturated
FS_OUT = 7680               # Hz, sample rate of the WAVs: nominal ODR of the IMU, the same for every board
PRE_S = 0.03                # s of signal kept before the step peak (on Z a step starts 2-21 ms before its peak)
POST_MAX_S = 0.25           # s, longest part kept after the peak (on Z a step lasts 70-145 ms after its peak)
END_K = 3                   # end of a step: last sample after the peak with envelope above END_K * noise sigma
ENV_S = 0.005               # s, moving average of |signal| / sigma used as envelope for the end of the step
FADE_IN_S = 0.005           # s of half Hann fade-in at the start of the WAV
FADE_OUT_S = 0.03           # s of half Hann fade-out after the end of the step: after it the WAV ends, so the noise
                            # of the IMU after the step is not part of the source signal of the simulator

# Step detection, same rule as find_steps in plots.py but on one sensor only
HP_CUTOFF = 80              # Hz, high-pass used only for the detection
K_DET = 12                  # a step is a peak above K_DET * noise sigma
STEP_DIST_S = 0.3           # s, minimum distance between two steps


def init() -> argparse.Namespace:
    """
    Parses the arguments.
    """
    parser = argparse.ArgumentParser(description="Cut the steps of one recording and save one WAV per step (Z axis), "
                                                 "as source signals for the simulator.")
    parser.add_argument("--ifile", default=DEFAULT_INPUT, type=Path, help="Input .npz file")
    parser.add_argument("--odir", default=OUT_DIR, type=Path, help="Output directory of the WAVs")
    parser.add_argument("--plot", action="store_true", help="Plot every saved step")
    args = parser.parse_args()
    args.odir.mkdir(parents=True, exist_ok=True)
    return args


def load(path: Path) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Loads one recording. Returns (raw, acc, t):
    raw = int16 samples (N, 3) with X, Y, Z or (N, 1) with only Z, acc = samples in g with the mean of every axis removed
    (same shape as raw),
    t = time of every sample in s (central clock), interpolated from the timestamps (one every 128 samples).
    """
    data = np.load(path)
    raw = data["acc"]
    acc = raw.astype(float) * SENSITIVITY_G_PER_LSB
    acc -= np.mean(acc, axis=0)
    t = cv.timestamp_interp(np.float64(data["timestamp"]), raw) * 1e-9
    return raw, acc, t


def find_steps(acc: np.ndarray, fs: float) -> np.ndarray:
    """
    Step detection on the recorded axes of one sensor (3, or only Z):
    - high-pass at HP_CUTOFF, to remove offset and slow movements
    - noise sigma of every axis = median(|a|) / 0.6745 (for Gaussian noise median(|a|) = 0.6745 sigma)
    - a step is a peak where at least one axis is above K_DET * sigma, at least STEP_DIST_S apart
    Peaks closer than PRE_S to the start or POST_MAX_S + FADE_OUT_S to the end are dropped, because the window
    would not fit.
    Returns the sample indices of the peaks.
    """
    sos = signal.butter(4, HP_CUTOFF, "highpass", fs=fs, output="sos")
    h = np.abs(signal.sosfiltfilt(sos, acc, axis=0))      # (N, axes)
    sigma = np.median(h, axis=0) / 0.6745
    snr = (h / sigma).max(axis=1)                       # (N,)
    peaks, _ = signal.find_peaks(snr, height=K_DET, distance=int(STEP_DIST_S * fs))
    pre = int(np.ceil(PRE_S * fs))
    post = int(np.ceil((POST_MAX_S + FADE_OUT_S) * fs))
    return peaks[(peaks >= pre) & (peaks < len(acc) - post)]


def envelope(x: np.ndarray, fs: float) -> np.ndarray:
    """
    Envelope of one axis in units of noise sigma: |x high-passed at HP_CUTOFF| / sigma, moving average of ENV_S.
    sigma = median(|x|) / 0.6745 as in find_steps.
    """
    sos = signal.butter(4, HP_CUTOFF, "highpass", fs=fs, output="sos")
    h = np.abs(signal.sosfiltfilt(sos, x))
    w = max(int(round(ENV_S * fs)), 1)
    return np.convolve(h / (np.median(h) / 0.6745), np.ones(w) / w, "same")


def step_end(env: np.ndarray, p: int, fs: float) -> float:
    """
    End of the step of peak index p, in s after the peak: last sample within POST_MAX_S with env above END_K.
    """
    above = np.where(env[p : p + int(POST_MAX_S * fs)] > END_K)[0]
    return above[-1] / fs if len(above) > 0 else 0.0


def cut_step(spline: CubicSpline, t_peak: float, end: float) -> np.ndarray:
    """
    Window [t_peak - PRE_S, t_peak + end + FADE_OUT_S] resampled on a uniform grid at FS_OUT,
    so every WAV has the same sample rate whatever the real ODR of the IMU.
    Half Hann fade-in over the first FADE_IN_S and fade-out over the last FADE_OUT_S (after the end of the step):
    the WAV starts and ends at 0 (no jump) and does not carry the noise of the IMU after the step.
    """
    n = int(round((PRE_S + end + FADE_OUT_S) * FS_OUT))
    t_out = t_peak - PRE_S + np.arange(n) / FS_OUT
    x = spline(t_out)
    n_in = int(round(FADE_IN_S * FS_OUT))
    n_out = int(round(FADE_OUT_S * FS_OUT))
    x[:n_in] *= np.hanning(2 * n_in)[:n_in]
    x[-n_out:] *= np.hanning(2 * n_out)[n_out:]
    return x


def plot_steps(waves: list[np.ndarray], steps: list[dict], title: str) -> None:
    """
    One subplot per saved step, exactly the samples written in the WAV (in mg),
    time axis in ms from the step peak (0 = peak, -PRE_S * 1000 = start of the WAV), dashed line = end of the step.
    Same x and y scale in all the subplots, so durations and amplitudes can be compared.
    """
    n = len(waves)
    n_cols = int(np.ceil(np.sqrt(n)))
    n_rows = int(np.ceil(n / n_cols))
    fig, axs = plt.subplots(n_rows, n_cols, figsize=(4 * n_cols, 2.8 * n_rows), sharex=True, sharey=True, squeeze=False)
    for ax, x, s in zip(axs.ravel(), waves, steps):
        t_ms = (np.arange(len(x)) / FS_OUT - PRE_S) * 1e3
        ax.plot(t_ms, x * 1e3, linewidth=0.6)
        ax.axvline(s["end_ms"], color="grey", linestyle="--", linewidth=0.8)
        ax.set_title(f"{s['file'].rsplit('_', 1)[-1]}  t = {s['t_peak_s']:.3f} s  peak {s['peak_mg']:.0f} mg", fontsize=8)
        ax.grid(True)
    for ax in axs.ravel()[n:]:
        ax.set_visible(False)
    for ax in axs[-1]:
        ax.set_xlabel("time from peak [ms]")
    for ax in axs[:, 0]:
        ax.set_ylabel("acc [mg]")
    fig.suptitle(title, fontsize=9)
    fig.tight_layout()


def save_axis(raw: np.ndarray, acc: np.ndarray, t: np.ndarray, peaks: np.ndarray, fs: float, axis: int,
              ifile: Path, odir: Path) -> tuple[list[np.ndarray], list[dict]]:
    """
    Saves the steps of one axis in odir: one float32 WAV per step plus <stem>_steps.yaml.
    The steps are detected on all the recorded axes (find_steps), the WAVs contain only the given axis.
    Every WAV ends FADE_OUT_S after the end of its step (step_end), so the WAVs have different lengths.
    A step is skipped if this axis has saturated samples in the window.
    Returns (waves, steps) of the saved steps, for the plot.
    """
    col = cv.axis_col(raw, axis)        # column of this axis: axis with X, Y, Z, 0 with only Z
    spline = CubicSpline(t, acc[:, col])
    env = envelope(acc[:, col], fs)
    pre = int(np.ceil(PRE_S * fs))

    print(f"\naxis {'XYZ'[axis]} -> {odir}")
    print(f"{'step':>4} | {'t [s]':>7} | {'peak [mg]':>9} | {'end [ms]':>8} | file")
    steps = []
    waves = []
    for k, p in enumerate(peaks):
        end = step_end(env, p, fs)
        post = int(np.ceil((end + FADE_OUT_S) * fs))
        if(np.any(np.abs(raw[p - pre : p + post, col].astype(int)) >= INT16_LIMIT)):
            print(f"{k:>4} | {t[p]:>7.3f} | skipped, saturated samples in the window")
            continue
        x = cut_step(spline, t[p], end)
        name = f"{ifile.stem}_step{k:02d}.wav"
        wavfile.write(odir / name, FS_OUT, x.astype(np.float32))
        peak_mg = float(np.max(np.abs(x)) * 1e3)
        steps.append({"file": name, "t_peak_s": float(t[p]), "peak_mg": round(peak_mg, 1), "end_ms": round(float(end) * 1e3, 1)})
        waves.append(x)
        print(f"{k:>4} | {t[p]:>7.3f} | {peak_mg:>9.0f} | {end * 1e3:>8.1f} | {name}")

    meta = {
        "source": ifile.name,
        "axis": "XYZ"[axis],
        "unit": "g, mean removed",
        "fs_in_hz": round(float(fs), 2),
        "fs_out_hz": FS_OUT,
        "pre_s": PRE_S,
        "end_k": END_K,
        "fade_in_s": FADE_IN_S,
        "fade_out_s": FADE_OUT_S,
        "steps": steps,
    }
    with open(odir / f"{ifile.stem}_steps.yaml", "w") as f:
        yaml.safe_dump(meta, f, sort_keys=False)
    return waves, steps


def main() -> None:
    args = init()
    raw, acc, t = load(args.ifile)
    fs = 1 / np.mean(np.diff(t))
    peaks = find_steps(acc, fs)
    if(len(peaks) == 0):
        print("No steps found")
        return
    print(f"{args.ifile.name}: real ODR {fs:.1f} Hz, {len(peaks)} steps, WAVs at {FS_OUT} Hz")

    waves, steps = save_axis(raw, acc, t, peaks, fs, AXIS, args.ifile, args.odir)
    cv.mirror([args.odir / s["file"] for s in steps] + [args.odir / f"{args.ifile.stem}_steps.yaml"], cv.SIM_WAV_DIR)
    if(args.plot and len(waves) > 0):
        plot_steps(waves, steps, f"{args.ifile.name}, axis {'XYZ'[AXIS]}, {FS_OUT} Hz")
        plt.show()


if __name__ == "__main__":
    main()
