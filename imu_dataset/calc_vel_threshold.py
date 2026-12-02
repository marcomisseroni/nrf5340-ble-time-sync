import numpy as np
import argparse
import matplotlib.pyplot as plt

from scipy import signal

import calc_vel as cv
import calc_vel_onset as co

AXIS = 2                    # 0 = X, 1 = Y, 2 = Z
BAND = (300, 700)           # Hz, band-pass applied before the envelope
FRACS = [0.2, 0.3, 0.5]     # thresholds as a fraction of the first-arrival envelope peak of each sensor
FRAC_MAIN = 0.2             # fraction used for the plot
K_NOISE = 3                 # a threshold below K_NOISE * noise sigma is flagged as unreliable
K_FIRST = 8                 # first arrival = first envelope peak with height and prominence >= K_FIRST * noise sigma
SEG_S = co.SEG_S            # filter + Hilbert on [peak - 300 ms, peak + 300 ms], edge effects stay outside the window
PRE_S = 0.02                # search window: [peak - 20 ms, peak + 40 ms]
POST_S = 0.04
NOISE_S = (0.1, 0.04)       # noise sigma measured on [peak - 100 ms, peak - 40 ms]


def init() -> argparse.Namespace:
    """
    Parses the arguments. Same defaults as calc_vel_onset.py.
    """
    files = sorted(cv.RAW_DIR.glob("*.npz"))
    if(len(files) < 2):
        raise RuntimeError("Not enough files, at least 2 files are required")
    parser = argparse.ArgumentParser(description="Wave speed in one band from the threshold crossing of the envelope, median over all steps.")
    parser.add_argument("--if1", default=files[10], type=cv.Path, help="Input file 1 (sensor closer to the source)")
    parser.add_argument("--if2", default=files[11], type=cv.Path, help="Input file 2")
    parser.add_argument("--odir", default=cv.SPEED_DIR, type=cv.Path, help="Output directory for the plot and the table")
    args = parser.parse_args()
    args.odir.mkdir(parents=True, exist_ok=True)
    return args


def envelope(y: np.ndarray, p: int, fs: float) -> tuple[np.ndarray, float]:
    """
    Band-pass (zero phase) on [p - SEG_S, p + SEG_S], then envelope = |analytic signal| (Hilbert).
    Returns (envelope of the segment, noise sigma of the filtered signal before the step).
    The step peak p is at index seg of the returned segment.
    """
    seg = int(SEG_S * fs)
    sos = signal.butter(4, BAND, "bandpass", fs=fs, output="sos")
    x = signal.sosfiltfilt(sos, y[p - seg : p + seg + 1])
    sigma = np.std(x[seg - int(NOISE_S[0] * fs) : seg - int(NOISE_S[1] * fs)])
    return np.abs(signal.hilbert(x)), sigma


def crossing(env: np.ndarray, frac: float, sigma: float, fs: float) -> tuple[float, float]:
    """
    Time of the threshold crossing on the rising edge of the FIRST arrival of the envelope.
    - search window [seg - PRE_S, seg + POST_S]
    - reference peak = first local max of the envelope with height and prominence >= K_FIRST * sigma.
      The global max is NOT used: in this band it is often a later burst (reflections), up to 40 ms after the arrival.
    - threshold = frac * reference peak
    - walk back from the reference peak to the last sample below the threshold, then linear interpolation between
      that sample and the next one (sub-sample time)
    Returns (crossing time [s] relative to the segment start, threshold). nan if no reference peak is found.
    """
    seg = (len(env) - 1) // 2
    i0 = seg - int(PRE_S * fs)
    w = env[i0 : seg + int(POST_S * fs) + 1]
    pk, _ = signal.find_peaks(w, height=K_FIRST * sigma, prominence=K_FIRST * sigma)
    if(len(pk) == 0):
        return np.nan, np.nan
    m = int(pk[0])
    thr = frac * w[m]
    below = np.where(w[:m] < thr)[0]
    if(len(below) == 0):
        return np.nan, thr
    k = below[-1]
    t = k + (thr - w[k]) / (w[k + 1] - w[k])
    return (i0 + t) / fs, thr


def step_delays(y1: np.ndarray, y2: np.ndarray, peaks: np.ndarray, fs: float,
                max_lag: float) -> tuple[np.ndarray, np.ndarray]:
    """
    For every step and every fraction in FRACS: delay = crossing time on S2 - crossing time on S1.
    A delay is nan if it is not in (0, max_lag) or if one of the two thresholds is below K_NOISE * sigma.
    Returns (delays [steps x fracs] in s, snr [steps x 2] = envelope peak / noise sigma of S1 and S2).
    """
    delays = np.full((len(peaks), len(FRACS)), np.nan)
    snr = np.zeros((len(peaks), 2))
    for s, p in enumerate(peaks):
        e1, sg1 = envelope(y1, p, fs)
        e2, sg2 = envelope(y2, p, fs)
        for j, frac in enumerate(FRACS):
            t1, thr1 = crossing(e1, frac, sg1, fs)
            t2, thr2 = crossing(e2, frac, sg2, fs)
            snr[s] = thr1 / frac / sg1, thr2 / frac / sg2         # first-arrival peak / noise sigma
            d = t2 - t1
            if(0 < d < max_lag and thr1 >= K_NOISE * sg1 and thr2 >= K_NOISE * sg2):
                delays[s, j] = d
    return delays, snr


def result_table(ts: np.ndarray, peaks: np.ndarray, delays: np.ndarray, snr: np.ndarray, distance: float) -> str:
    """
    One line per step (delay for every fraction), then median, IQR and speed per fraction.
    Returned as a string, so it can be printed and saved to file.
    """
    head = " | ".join(f"{f'{f:.0%}':>9}" for f in FRACS)
    lines = [f"distance = {distance} m, axis {'XYZ'[AXIS]}, band {BAND[0]}-{BAND[1]} Hz, {len(peaks)} steps",
             f"delay [ms] per threshold (fraction of the first-arrival envelope peak of each sensor)",
             f"{'step':>4} | {'t [s]':>7} | {'SNR S1':>6} | {'SNR S2':>6} | {head}",
             "-" * (34 + 12 * len(FRACS))]
    for s, p in enumerate(peaks):
        row = " | ".join(f"{d * 1e3:>9.3f}" for d in delays[s])
        lines.append(f"{s:>4} | {ts[p] * 1e-9:>7.3f} | {snr[s, 0]:>6.0f} | {snr[s, 1]:>6.0f} | {row}")
    lines.append("-" * (34 + 12 * len(FRACS)))
    n = np.sum(~np.isnan(delays), axis=0)
    med = np.nanmedian(delays, axis=0)
    q25 = np.nanpercentile(delays, 25, axis=0)
    q75 = np.nanpercentile(delays, 75, axis=0)
    def row(label: str, vals) -> str:
        return f"{label:>31} | " + " | ".join(vals)
    lines.append(row("steps accepted", [f"{k:>6}/{len(peaks):<2}" for k in n]))
    lines.append(row("median delay [ms]", [f"{v * 1e3:>9.3f}" for v in med]))
    lines.append(row("IQR delay [ms]", [f"{v * 1e3:>9.3f}" for v in q75 - q25]))
    lines.append(row("speed [m/s]", [f"{distance / v:>9.0f}" for v in med]))
    lines.append(row("speed p25-p75 [m/s]", [f"{distance / b:.0f}-{distance / a:.0f}".rjust(9) for a, b in zip(q25, q75)]))
    return "\n".join(lines)


def plot_steps(y1: np.ndarray, y2: np.ndarray, peaks: np.ndarray, fs: float, delays: np.ndarray, title: str, opath: cv.Path) -> None:
    """
    One subplot per step: envelopes of S1 and S2 normalized to their first-arrival peak (so later bursts can be > 1),
    threshold FRAC_MAIN and the two crossings.
    Time axis relative to the detected step peak.
    """
    j = FRACS.index(FRAC_MAIN)
    n = len(peaks)
    cols = 3
    rows = int(np.ceil(n / cols))
    fig, axs = plt.subplots(rows, cols, figsize=(14, 3 * rows), sharex=True, squeeze=False)
    seg = int(SEG_S * fs)
    sl = slice(seg - int(PRE_S * fs), seg + int(POST_S * fs) + 1)
    t = (np.arange(2 * seg + 1)[sl] - seg) / fs * 1e3
    for s, p in enumerate(peaks):
        ax = axs[s // cols, s % cols]
        for y, c, lab in ((y1, "C0", "S1"), (y2, "C1", "S2")):
            e, sg = envelope(y, p, fs)
            tc, thr = crossing(e, FRAC_MAIN, sg, fs)
            ax.plot(t, e[sl] / (thr / FRAC_MAIN), color=c, label=lab)
            if(not np.isnan(tc)):
                ax.axvline(tc * 1e3 - SEG_S * 1e3, color=c, ls="--", lw=1)
        ax.axhline(FRAC_MAIN, color="grey", lw=0.8)
        d = delays[s, j]
        ax.set_title(f"step {s}: delay {d * 1e3:.2f} ms" if not np.isnan(d) else f"step {s}: rejected", fontsize=9)
        ax.grid(True)
    for ax in axs[-1]:
        ax.set_xlabel("time from step peak [ms]")
    axs[0, 0].legend()
    for k in range(n, rows * cols):
        axs[k // cols, k % cols].axis("off")
    fig.suptitle(f"{title}\nenvelope of {BAND[0]}-{BAND[1]} Hz, normalized to its first-arrival peak, threshold {FRAC_MAIN:.0%}", fontsize=9)
    fig.tight_layout()
    fig.savefig(opath, dpi=120)
    print(f"\nplot saved to {opath}")
    plt.show()


def main() -> None:
    args = init()
    distance = float(cv.read_distance(args))
    acc1, acc2, ts = co.load(args)
    fs = 1e9 / np.mean(np.diff(ts))
    max_lag = distance / co.V_MIN

    peaks = co.find_steps(acc1, acc2, fs)
    if(len(peaks) == 0):
        print("No steps found")
        return
    y1 = acc1[:, cv.axis_col(acc1, AXIS)]
    y2 = acc2[:, cv.axis_col(acc2, AXIS)]
    delays, snr = step_delays(y1, y2, peaks, fs, max_lag)

    header = f"{args.if1.name} (S1) / {args.if2.name} (S2)"
    table = result_table(ts, peaks, delays, snr, distance)
    print(f"{header}\n\n{table}")

    stem = f"{args.if1.stem}_thr_{'xyz'[AXIS]}_{BAND[0]}-{BAND[1]}"
    tpath = args.odir / f"{stem}.txt"
    with open(tpath, "w") as f:
        f.write(f"{header}\n\n{table}\n")
    print(f"\ntable saved to {tpath}")
    plot_steps(y1, y2, peaks, fs, delays, header, args.odir / f"{stem}.png")


if __name__ == "__main__":
    main()
