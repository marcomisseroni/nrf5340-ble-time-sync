import numpy as np
import argparse
import warnings
import yaml
import matplotlib.pyplot as plt
import matplotlib.ticker as ticker

from scipy import signal

import calc_vel as cv

AXIS = 2                # 0 = X, 1 = Y, 2 = Z (Z: the only axis whose speed does not depend on the source direction)
V_MIN = 210             # m/s, max lag = distance / V_MIN (about 12 ms at 2.5 m)
R_MIN = 0.5            # minimum normalized envelope cross-correlation to accept a delay
SEG_S = 0.3             # CWT computed on [peak - 300 ms, peak + 300 ms], so its edge effects stay outside the window
PRE_S = 0.02            # cross-correlation window: [peak - 20 ms, peak + 40 ms]
POST_S = 0.04
HP_CUTOFF = 80          # Hz, high-pass used only for step detection
K_DET = 12              # a step is a peak above K_DET * noise sigma
STEP_DIST_S = 0.3       # minimum distance between two steps
V_PLOT_MAX = 3000       # m/s, upper limit of the y axis of the plot
FREQ_TICKS = [150, 200, 300, 400, 500, 700, 1000, 1500, 2000, 3000]     # Hz, labels of the x axis
BANDS = [(150, 250), (250, 400), (400, 600), (600, 1000), (1000, 2000), (2000, 3001)]    # Hz, bands of the summary table (3001 so that 3000 Hz is included)


def init() -> argparse.Namespace:
    """
    Parses the arguments. Same defaults as calc_vel.py.
    """
    files = sorted(cv.RAW_DIR.glob("*.npz"))
    if(len(files) < 2):
        raise RuntimeError("Not enough files, at least 2 files are required")
    parser = argparse.ArgumentParser(description="Wave speed vs frequency from the envelope delay between 2 sensors, median over all steps.")
    parser.add_argument("--if1", default=files[10], type=cv.Path, help="Input file 1 (sensor closer to the source)")
    parser.add_argument("--if2", default=files[11], type=cv.Path, help="Input file 2")
    parser.add_argument("--odir", default=cv.SPEED_DIR, type=cv.Path, help="Output directory for the plot")
    args = parser.parse_args()
    args.odir.mkdir(parents=True, exist_ok=True)
    return args


def load(args: argparse.Namespace) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Loads both files and brings sensor 2 on the timestamps of sensor 1 (cv.acc_interp, one axis at a time).
    Only the axes present in both files are kept (cv.common_axes): X, Y, Z, or only Z if one file has only Z.
    Returns (acc1, acc2, ts1): acc in g with shape (samples, 3) or (samples, 1), ts1 in ns.
    Use cv.axis_col to find the column of an axis.
    """
    data1 = np.load(args.if1)
    data2 = np.load(args.if2)
    raw1, raw2, names = cv.common_axes(data1["acc"], data2["acc"])
    ts1 = cv.timestamp_interp(np.float64(data1["timestamp"]), raw1)
    ts2 = cv.timestamp_interp(np.float64(data2["timestamp"]), raw2)
    cols1, cols2 = [], []
    for k in range(len(names)):
        a1, a2, ts = cv.acc_interp(raw1[:, k].astype(float), raw2[:, k].astype(float), ts1, ts2)
        cols1.append(a1)
        cols2.append(a2)
    return np.stack(cols1, axis=1), np.stack(cols2, axis=1), ts


def find_steps(acc1: np.ndarray, acc2: np.ndarray, fs: float) -> np.ndarray:
    """
    Step detection on both sensors and all the recorded axes.
    - high-pass at HP_CUTOFF, to remove offset and slow movements
    - noise sigma of every axis = median(|a|) / 0.6745 (for Gaussian noise median(|a|) = 0.6745 sigma;
      the steps are short, so they do not change the median)
    - a step is a peak where at least one axis of one sensor is above K_DET * sigma, at least STEP_DIST_S apart
    Peaks closer than SEG_S to the start or to the end are dropped, because the CWT segment would not fit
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


def envelope_delay(c1: np.ndarray, c2: np.ndarray, fs: float, max_lag: float) -> tuple[float, float]:
    """
    Delay between the envelopes (|CWT coefficient|) of one scale of the two sensors.
    - mean removed from each envelope (otherwise the CC of two positive signals peaks near lag 0)
    - CC divided by the norms, so the peak r is in [-1, 1]
    - lag searched in |lag| < max_lag [s]
    - peak refined with a parabola through the 3 points around it (sub-sample delay)
    With correlate(e1, e2) a NEGATIVE lag means that sensor 2 is later than sensor 1.
    Returns (lag [s], r). The lag is nan if the peak is at the edge of the search range.
    """
    e1 = np.abs(c1) - np.mean(np.abs(c1))
    e2 = np.abs(c2) - np.mean(np.abs(c2))
    cc = signal.correlate(e1, e2, mode="full") / (np.linalg.norm(e1) * np.linalg.norm(e2))
    lags = signal.correlation_lags(len(e1), len(e2), mode="full")
    mask = np.abs(lags) / fs < max_lag
    cc = cc[mask]
    lags = lags[mask]
    i = np.argmax(cc)
    if(i == 0 or i == len(cc) - 1):
        return np.nan, cc[i]
    y0, y1, y2 = cc[i - 1], cc[i], cc[i + 1]
    den = y0 - 2 * y1 + y2
    frac = 0.5 * (y0 - y2) / den if den != 0 else 0.0
    return (lags[i] + frac) / fs, cc[i]


def step_delays(y1: np.ndarray, y2: np.ndarray, peaks: np.ndarray, fs: float,
                max_lag: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    For every step:
    - CWT (cv.compute_wavelet_t) of both sensors on [peak - SEG_S, peak + SEG_S]
    - from the coefficients keep only [peak - PRE_S, peak + POST_S] and compute the delay of every scale
    A delay is kept only if r >= R_MIN, the peak is not at the edge of the search range
    and it has the physical sign (sensor 2 later than sensor 1). Otherwise it is nan.
    Returns (delays [steps x scales] in s, positive; r [steps x scales]; freq [Hz]).
    """
    seg = int(SEG_S * fs)
    w = slice(seg - int(PRE_S * fs), seg + int(POST_S * fs) + 1)     # the step peak is at index seg of the segment
    delays = np.full((len(peaks), cv.N_SCALES), np.nan)
    rs = np.full((len(peaks), cv.N_SCALES), np.nan)
    freq = None
    for s, p in enumerate(peaks):
        c1, freq = cv.compute_wavelet_t(fs, y1[p - seg : p + seg + 1])
        c2, _ = cv.compute_wavelet_t(fs, y2[p - seg : p + seg + 1])
        for i in range(cv.N_SCALES):
            lag, r = envelope_delay(c1[i, w], c2[i, w], fs, max_lag)
            rs[s, i] = r
            if(r >= R_MIN and lag < 0):         # nan < 0 is False, so edge peaks are rejected too
                delays[s, i] = -lag
    return delays, rs, freq


def print_steps(ts: np.ndarray, peaks: np.ndarray, y1: np.ndarray, y2: np.ndarray, delays: np.ndarray, fs: float) -> None:
    """
    One line per step: time, peak of the used axis on both sensors, number of accepted scales.
    """
    half = int(0.03 * fs)
    print(f"{'step':>4} | {'t [s]':>7} | {'|S1| max [mg]':>13} | {'|S2| max [mg]':>13} | accepted scales")
    for s, p in enumerate(peaks):
        m1 = np.abs(y1[p - half : p + half]).max() * 1e3
        m2 = np.abs(y2[p - half : p + half]).max() * 1e3
        print(f"{s:>4} | {ts[p] * 1e-9:>7.3f} | {m1:>13.0f} | {m2:>13.0f} | {np.sum(~np.isnan(delays[s])):>3} / {delays.shape[1]}")


def vel_table(freq: np.ndarray, med: np.ndarray, q25: np.ndarray, q75: np.ndarray, n_ok: np.ndarray,
              n_steps: int, vel: np.ndarray, distance: float) -> str:
    """
    Table per scale: median delay over the accepted steps, its IQR, how many steps were accepted, speed from the
    median delay and its 25th / 75th percentile over the steps (v p25 = distance / delay p75, v p75 = distance / delay p25).
    Returned as a string, so it can be printed and saved to file.
    """
    lines = [f"distance = {distance} m, axis {'XYZ'[AXIS]}, {n_steps} steps",
             f"{'freq [Hz]':>10} | {'delay [ms]':>10} | {'IQR [ms]':>8} | {'steps':>5} | {'speed [m/s]':>11} | {'v p25':>7} | {'v p75':>7}",
             f"{'-' * 10}-+-{'-' * 10}-+-{'-' * 8}-+-{'-' * 5}-+-{'-' * 11}-+-{'-' * 7}-+-{'-' * 7}"]
    for f, d, a, b, n, v in zip(freq, med, q25, q75, n_ok, vel):
        lines.append(f"{f:>10.1f} | {d * 1e3:>10.3f} | {(b - a) * 1e3:>8.3f} | {n:>2}/{n_steps:<2} | {v:>11.1f}"
                     f" | {distance / b:>7.1f} | {distance / a:>7.1f}")
    return "\n".join(lines)


def band_table(freq: np.ndarray, vel: np.ndarray, n_ok: np.ndarray, n_steps: int) -> str:
    """
    Summary per frequency band: median, min and max speed over the scales of the band.
    Only the scales where at least half of the steps were accepted are used (same rule as the plot).
    Returned as a string, so it can be printed and saved to file.
    """
    good = n_ok >= np.ceil(n_steps / 2)
    lines = [f"speed per band (only scales with >= {int(np.ceil(n_steps / 2))}/{n_steps} steps accepted: {good.sum()}/{len(freq)} scales)",
             f"{'band [Hz]':>11} | {'median [m/s]':>12} | {'min [m/s]':>9} | {'max [m/s]':>9} | {'scales':>6}",
             f"{'-' * 11}-+-{'-' * 12}-+-{'-' * 9}-+-{'-' * 9}-+-{'-' * 6}"]
    for lo, hi in BANDS:
        m = (freq >= lo) & (freq < hi) & good
        if(m.any()):
            v = vel[m]
            lines.append(f"{lo:>5}-{hi:<5} | {np.median(v):>12.0f} | {v.min():>9.0f} | {v.max():>9.0f} | {m.sum():>6}")
        else:
            lines.append(f"{lo:>5}-{hi:<5} | {'-':>12} | {'-':>9} | {'-':>9} | {0:>6}")
    return "\n".join(lines)


def plot_vel(freq: np.ndarray, delays: np.ndarray, med: np.ndarray, q25: np.ndarray, q75: np.ndarray,
             n_ok: np.ndarray, distance: float, title: str, opath: cv.Path) -> None:
    """
    Speed vs frequency. Grey dots = single steps, line = median over the steps,
    shaded area = speed range between the 25th and 75th percentile of the delay.
    The median is drawn only where at least half of the steps were accepted (the other scales
    are a median of 1-2 values and give spikes). The y axis is limited to V_PLOT_MAX.
    """
    n_steps = delays.shape[0]
    good = n_ok >= np.ceil(n_steps / 2)
    fig, ax_vel = plt.subplots(figsize=(12, 6))

    with np.errstate(divide="ignore", invalid="ignore"):
        for s in range(n_steps):
            ax_vel.semilogx(freq, distance / delays[s], ".", color="grey", ms=3, alpha=0.6)
        ax_vel.fill_between(freq, np.where(good, distance / q75, np.nan), np.where(good, distance / q25, np.nan),
                            color="C0", alpha=0.2, lw=0)
        ax_vel.semilogx(freq, np.where(good, distance / med, np.nan), "o-", color="C0", ms=3,
                        label=f"median over steps (only where >= {int(np.ceil(n_steps / 2))}/{n_steps} steps accepted)")
    ax_vel.set_ylim(0, V_PLOT_MAX)
    ax_vel.set_xticks(FREQ_TICKS)
    ax_vel.xaxis.set_major_formatter(ticker.ScalarFormatter())      # plain numbers instead of 2 x 10^2
    ax_vel.xaxis.set_minor_formatter(ticker.NullFormatter())        # no labels on the minor ticks of the log axis
    ax_vel.set_xlabel("frequency [Hz]")
    ax_vel.set_ylabel("speed [m/s]")
    ax_vel.legend()
    ax_vel.grid(True, which="both")

    fig.suptitle(f"{title}\nenvelope CC on |CWT| ({cv.N_SCALES} scales), r >= {R_MIN}, distance {distance} m", fontsize=9)
    fig.tight_layout()
    fig.savefig(opath, dpi=120)
    print(f"\nplot saved to {opath}")
    plt.show()


def save_vel_yaml(path: cv.Path, args: argparse.Namespace, freq: np.ndarray, med: np.ndarray, q25: np.ndarray,
                  q75: np.ndarray, n_ok: np.ndarray, n_steps: int, distance: float) -> None:
    """
    Speed per scale in a YAML file readable by code (e.g. by the simulator), one list per quantity, same order as freq_hz:
    - v_med: speed from the median delay over the accepted steps
    - v_p25, v_p75: 25th and 75th percentile of the speed over the steps (v = distance / delay, so v_p25 comes from
      the 75th percentile of the delay and v_p75 from the 25th): range of the speed grid of the simulator
    - n_ok: number of steps accepted on that scale; valid: n_ok >= half of the steps (same rule as the plot)
    Scales with no accepted step are .nan (read back as float nan by yaml.safe_load).
    """
    def to_list(x: np.ndarray) -> list[float]:
        return [round(float(v), 1) for v in x]

    data = {
        "s1": args.if1.name,
        "s2": args.if2.name,
        "axis": "XYZ"[AXIS],
        "distance_m": distance,
        "n_steps": n_steps,
        "r_min": R_MIN,
        "freq_hz": to_list(freq),
        "v_med": to_list(distance / med),
        "v_p25": to_list(distance / q75),
        "v_p75": to_list(distance / q25),
        "n_ok": [int(n) for n in n_ok],
        "valid": [bool(n >= np.ceil(n_steps / 2)) for n in n_ok],
    }
    with open(path, "w") as f:
        yaml.safe_dump(data, f, sort_keys=False, default_flow_style=None, width=1000)


def main() -> None:
    args = init()
    distance = float(cv.read_distance(args))
    acc1, acc2, ts = load(args)
    fs = 1e9 / np.mean(np.diff(ts))
    max_lag = distance / V_MIN

    peaks = find_steps(acc1, acc2, fs)
    if(len(peaks) == 0):
        print("No steps found")
        return
    y1 = acc1[:, cv.axis_col(acc1, AXIS)]
    y2 = acc2[:, cv.axis_col(acc2, AXIS)]
    delays, rs, freq = step_delays(y1, y2, peaks, fs, max_lag)
    print(f"{args.if1.name} (S1) / {args.if2.name} (S2)")
    print_steps(ts, peaks, y1, y2, delays, fs)

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)          # scales with no accepted step give nan, that is expected
        med = np.nanmedian(delays, axis=0)
        q25 = np.nanpercentile(delays, 25, axis=0)
        q75 = np.nanpercentile(delays, 75, axis=0)
    n_ok = np.sum(~np.isnan(delays), axis=0)
    vel = distance / med
    header = f"{args.if1.name} (S1) / {args.if2.name} (S2)"
    t_band = band_table(freq, vel, n_ok, len(peaks))
    t_vel = vel_table(freq, med, q25, q75, n_ok, len(peaks), vel, distance)
    print(f"\n{t_band}\n\n{t_vel}")

    tpath = args.odir / f"{args.if1.stem}_vel_{'xyz'[AXIS]}.txt"
    with open(tpath, "w") as f:
        f.write(f"{header}\n\n{t_band}\n\n{t_vel}\n")
    print(f"\ntable saved to {tpath}")

    ypath = args.odir / f"{args.if1.stem}_vel_{'xyz'[AXIS]}.yaml"
    save_vel_yaml(ypath, args, freq, med, q25, q75, n_ok, len(peaks), distance)
    print(f"speed per scale saved to {ypath}")

    opath = args.odir / f"{args.if1.stem}_vel_{'xyz'[AXIS]}.png"
    plot_vel(freq, delays, med, q25, q75, n_ok, distance,
             f"{args.if1.name} / {args.if2.name}", opath)
    cv.mirror([tpath, ypath, opath], cv.SIM_SPEED_DIR)


if __name__ == "__main__":
    main()
