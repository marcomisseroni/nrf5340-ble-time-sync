import asyncio
import numpy as np
import yaml
import matplotlib.pyplot as plt
import struct
import subprocess
import sys
import time

from bleak import BleakScanner, BleakClient
from datetime import datetime
from pathlib import Path
from functools import partial
from bleak.exc import BleakError
from download import correct_tick_err
from bleak.backends.characteristic import BleakGATTCharacteristic

N_BOARDS = 4
BOARD_NAME = "sensei_node"
CLOSING = False
PROGRESS_STEP = 50_000      # print the received bytes of a board every PROGRESS_STEP bytes
SAT_LSB = 32760             # |raw| >= SAT_LSB counts as saturated (+-2 g full scale, max seen 32764)
DATA_TIMEOUT_S = 200       # max wait for the data of all boards, counted from the start of the recording
REC_DURATION_3_AX_S = 3    # must be equal to the same var in conn_time_sync.h
FS = 7680
EXP_SAMPLES = REC_DURATION_3_AX_S * FS * 3

CMD_UUID = "a88278d3-7009-4bee-a6f8-e1dc3ff02b92"
DATA_UUID = "a88278d4-7009-4bee-a6f8-e1dc3ff02b92"

ROOT = Path(__file__).parent
OUTPUT_DIR = ROOT / "data" / "raw" / "hammer"
TEST_SET_NAME = "nn_test_hammer"  # every recording is appended to localization_algorithms/data/measured/<TEST_SET_NAME>/

# Sensor position [x, y] in m of each quadrant (sensors on the corners of a 4 m x 4 m square)
QUADRANT_POS = {
    1: [4.0, 4.0],
    2: [0.0, 4.0],
    3: [0.0, 0.0],
    4: [4.0, 0.0],
}
ARRAY_CENTER_POS = [2.0, 2.0]

class Board:
    """
    State of one board: BLE client, role, quadrant and the bytes received in the last recording.
    """

    def __init__(self, is_central: bool, client: BleakClient, address: str) -> None:
        self.quadrant: int | None = None   # 1-4, asked to the user in main()
        self.address = address
        self.client = client
        self.is_central = is_central
        self.rx = bytearray()
        self.expected_len: int | None = None   # total bytes of the recording, known after the 9-byte header
        self.done = asyncio.Event()
        self.reconnect_task: asyncio.Task | None = None
        self.next_print = PROGRESS_STEP     # received bytes at which the next progress line is printed
        self.t0 = 0.0                       # time.monotonic() when the command was sent to the central

PENDING_PROMPT = None   # question the user is answering right now (None if the script is not waiting for input)

async def ask(prompt: str) -> str:
    """
    input() that does not block the event loop. While it waits, the prompt is stored in PENDING_PROMPT,
    so messages printed meanwhile (e.g. reconnections) can print the question again below them.
    """
    global PENDING_PROMPT
    PENDING_PROMPT = prompt
    try:
        return await asyncio.to_thread(input, prompt)
    finally:
        PENDING_PROMPT = None

def reprint_prompt() -> None:
    """
    Print again the question the user is answering, after a message printed while the script waits for input.
    """
    if(PENDING_PROMPT is not None):
        print(PENDING_PROMPT, end="", flush=True)

async def reconnect(boards: dict[str, Board], board: Board) -> None:
    """
    Function called by disconnect_callback to reconnect the board.
    It uses a NEW BleakClient: reusing the old one and calling start_notify() again keeps the old
    subscription too, and then every notification arrives twice (corrupted data).
    It connects only while the board advertises BOARD_NAME: a peripheral advertises it only when it is
    connected to the central, so the PC never takes the place of the central link.
    """
    if(CLOSING):
        return
    print(f"Board {board.address} disconnected, starting reconnect procedure")
    reprint_prompt()
    while(not CLOSING):
        device = await BleakScanner.find_device_by_filter(
            lambda d, adv: d.address == board.address and adv.local_name == BOARD_NAME, timeout=10.0)
        if(device is None):
            continue
        client = BleakClient(device, disconnected_callback=partial(disconnect_callback, boards))
        try:
            await client.connect()
            board.client = client
            await client.start_notify(DATA_UUID, partial(notify_callback, board))
        except (BleakError, TimeoutError):
            try:
                await client.disconnect()
            except (BleakError, TimeoutError):
                pass
            await asyncio.sleep(2)
            continue
        print(f"Board {board.address} reconnected")
        reprint_prompt()
        return

def disconnect_callback(boards: dict[str, Board], client_obj: BleakClient) -> None:
    """
    Callback called on disconnection.
    """
    board = boards.get(client_obj.address)
    if(board is None):
        print(f"Board {client_obj.address} disconnected before being registered")
        return
    # Ignore an old client (replaced by reconnect()) or a client that failed during reconnect():
    # only the disconnection of the current client starts a new reconnection.
    if(client_obj is not board.client):
        return
    if(board.reconnect_task is not None and not board.reconnect_task.done()):
        return

    board.reconnect_task = asyncio.create_task(reconnect(boards, board))

def notify_callback(board: Board, char: BleakGATTCharacteristic, data: bytearray) -> None:
    """
    Callback for each packet received.
    """
    board.rx.extend(data)
    if(len(board.rx) >= board.next_print):
        print(f"{board.address}: {len(board.rx)} bytes received, {time.monotonic() - board.t0:.1f} s after the command")
        board.next_print += PROGRESS_STEP
    if(board.expected_len is None):
        if(len(board.rx) < 9):  # 9: 0 -> uint8 rec_axes, 1-4 -> uint32 saved_samples (little endian), 5-8 -> uint32 saved_ts (little endian)
            return
        rec_axes, saved_samples, saved_ts = struct.unpack_from('<BII', board.rx, 0)
        board.expected_len = 9 + saved_samples * rec_axes * 2 + saved_ts * 8
    if(len(board.rx) >= board.expected_len and not board.done.is_set()):
        print(f"{board.address}: all {len(board.rx)} bytes received, {time.monotonic() - board.t0:.1f} s after the command")
        board.done.set()

async def init() -> dict[str, Board]:
    """
    Connect the computer to the boards. It waits until all boards are connected.
    Returns the boards, keyed by BLE address.
    """
    boards = {}
    devs = []

    while(len(devs) != N_BOARDS):
        print("Discovering boards...")
        discovered_dev = await BleakScanner.discover(timeout=5.0, return_adv=True)
        devs = [d for d, adv in discovered_dev.values() if adv.local_name == BOARD_NAME]
        print(f"Board discovered: {len(devs)} / {N_BOARDS}")

    for d in devs:
        client = BleakClient(d, disconnected_callback=partial(disconnect_callback, boards))
        while(True):
            try:
                await client.connect()
            except (BleakError, TimeoutError):
                print(f"Error connecting the board: {d.address}, retrying")
                await asyncio.sleep(2)
                continue
            if(client.is_connected): break
            print(f"Board {d.address} disconnected right after connecting, retrying")
        cmd_char = client.services.get_characteristic(CMD_UUID)
        is_central = False
        if(cmd_char is not None):
            is_central = True
        boards[d.address] = Board(is_central, client, d.address)
        await client.start_notify(DATA_UUID, partial(notify_callback, boards[d.address]))
    return boards

async def schedule_rec(start_time: int, boards: dict[str, Board]) -> None:
    """
    Send the delay of the next recording (start_time in s, sent in ms) to the central and reset the
    progress timer t0 of every board.
    """
    for b in boards.values():
        if(b.is_central): central_addr = b.address

    payload = struct.pack('<I', start_time * 1000)
    await boards[central_addr].client.write_gatt_char(CMD_UUID, payload, response=True)
    for b in boards.values():
        b.t0 = time.monotonic()

def collect_measurements(board: Board) -> tuple[np.ndarray, np.ndarray]:
    """
    Parse the bytes already received in board.rx (header + rec_buf + rec_ts), nothing is downloaded here.
    Returns (rec_buf, rec_ts): rec_buf int16 (saved_samples, rec_axes), rec_ts uint64 in ns (central clock).
    Both are views of board.rx, not copies.
    """
    rec_axes, saved_samples, saved_ts = struct.unpack_from('<BII', board.rx, 0)
    rec_buf = np.frombuffer(board.rx, dtype='<i2', count=saved_samples*rec_axes, offset=9)
    rec_ts = np.frombuffer(board.rx, dtype='<u8', count=saved_ts, offset=9+saved_samples*rec_axes*2)
    rec_buf = rec_buf.reshape(saved_samples, rec_axes)

    if(saved_samples * rec_axes != EXP_SAMPLES):
        print(f"Warning: the board: {board.address} sent an unexpected number of samples")

    return rec_buf, rec_ts

def parse_xy(text: str) -> list[float] | None:
    """
    Parse a position written as "x, y" (or "x y") in m. Returns [x, y] as floats, or None if the text is not valid.
    """
    values = text.replace(",", " ").split()
    if(len(values) != 2):
        return None
    try:
        return [float(values[0]), float(values[1])]
    except ValueError:
        return None

def save_recording(boards: dict[str, Board], source_pos: list[float]) -> Path:
    """
    Save one .npz + one .yaml per board in OUTPUT_DIR/<date>_<time>/, same format as download.py.
    Returns the folder of the recording.
    The board_id in the file name and in the YAML is the BLE address of the board.
    """
    dt = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    run_dir = OUTPUT_DIR / dt
    run_dir.mkdir(parents=True, exist_ok=True)

    for b in boards.values():
        rec_buf, rec_ts = collect_measurements(b)
        board_id = b.address.replace(":", "")
        npz_path = run_dir / f"{dt}_{board_id}.npz"
        yaml_path = run_dir / f"{dt}_{board_id}.yaml"

        yaml_dict = {
            "desc": "",
            "board_id": b.address,
            "saved_samples": int(rec_buf.shape[0]),
            "distance": "",
            "sensor_count": N_BOARDS,
            "array_center_pos": ARRAY_CENTER_POS,
            "sensor_pos": QUADRANT_POS[b.quadrant],
            "source_pos": source_pos,
        }
        with open(yaml_path, "w") as f:
            yaml.safe_dump(yaml_dict, f, sort_keys=False)

        # acc: (samples, rec_axes), X,Y,Z with 3 axes or only Z with 1 axis: Z is always the last column
        np.savez(npz_path, acc=rec_buf, timestamp=correct_tick_err(rec_ts))

    print(f"Recording saved in {run_dir}")
    return run_dir

def add_to_test_set(run_dir: Path) -> None:
    """
    Merge the 4 recordings of run_dir into one 4-channel WAV and append it to the test set TEST_SET_NAME
    (localization_algorithms/data/measured/<TEST_SET_NAME>/) with generate_test_set.py.
    It runs as a separate process: if it fails, the error is printed and the session goes on (the raw data is saved).
    """
    cmd = [sys.executable, str(ROOT / "generate_test_set.py"), TEST_SET_NAME, "--raw-dir", str(run_dir)]
    result = subprocess.run(cmd)
    if(result.returncode != 0):
        print(f"Warning: generate_test_set.py failed, {run_dir} is not in the test set {TEST_SET_NAME}")

def plot_recording(boards: dict[str, Board]) -> None:
    """
    Plot the Z axis (in g, mean removed) of every board, one subplot per board, time in s on the central clock.
    The time of each sample is interpolated from the INT1 timestamps (timestamp k <-> sample (k+1)*128 - 1).
    The window does not block: it stays open while the script asks whether to save the recording.
    """

    LSB_TO_G = 0.061e-3     # +-2 g full scale
    data = []
    for b in sorted(boards.values(), key=lambda b: b.quadrant):
        rec_buf, rec_ts = collect_measurements(b)
        z = (rec_buf[:, -1] - rec_buf[:, -1].mean()) * LSB_TO_G
        ts = correct_tick_err(rec_ts).astype(np.float64) * 1e-9
        idx = (np.arange(len(ts)) + 1) * 128 - 1
        n = np.arange(len(z))
        # linear time axis from the first to the last timestamp, also used before/after them
        slope = (ts[-1] - ts[0]) / (idx[-1] - idx[0])
        t = ts[0] + (n - idx[0]) * slope
        inside = (n >= idx[0]) & (n <= idx[-1])
        t[inside] = np.interp(n[inside], idx, ts)
        data.append((b, t, z))
        n_sat = int(np.sum(np.abs(rec_buf[:, -1].astype(int)) >= SAT_LSB))
        print(f"Q{b.quadrant} {b.address}: peak |Z| = {np.abs(z).max():.4f} g"
              f"{f', SATURATED ({n_sat} samples)' if n_sat else ''}")

    t0 = min(t[0] for _, t, _ in data)
    # own Y scale per board: the board next to the source is ~10x larger than the others
    fig, axs = plt.subplots(len(data), 1, sharex=True, figsize=(12, 8))
    for ax, (b, t, z) in zip(np.atleast_1d(axs), data):
        ax.plot(t - t0, z, linewidth=0.5)
        ax.set_ylabel(f"Q{b.quadrant} Z [g]")
        ax.set_title(f"{b.address}{' (central)' if b.is_central else ''}", fontsize=9)
        ax.grid(True)
    np.atleast_1d(axs)[-1].set_xlabel("Time [s]")
    fig.tight_layout()
    plt.show(block=False)

async def pump_gui() -> None:
    """
    Keep the plot window alive while the script waits for input(). The GUI (Tk) runs in the main thread
    together with the asyncio loop: without this task nobody processes its events and the window stays white.
    """
    while(plt.get_fignums()):
        for num in plt.get_fignums():
            plt.figure(num).canvas.flush_events()
        await asyncio.sleep(0.05)

def central_check(boards: dict[str, Board]) -> int:
    """
    Number of boards that expose the command characteristic (central). main() requires exactly 1.
    """
    central_count = 0
    for b in boards.values():
        if(b.is_central): central_count += 1
    return central_count

async def main() -> None:

    global CLOSING
    boards = await init()

    try:
        central_nodes = central_check(boards)
        if(central_nodes != 1):
            raise RuntimeError(f"Number of central nodes: {central_nodes}, expected: 1")

        used_qd = np.zeros(4)

        for b in boards.values():
            while(True):
                print(f"Board address: {b.address}")
                print(f"Central: {b.is_central}")
                qd = await ask("Quadrant of the board: ")
                try:
                    qd = int(qd)
                except ValueError:
                    print("Not a number")
                    continue
                if(qd >= 1 and qd <= 4):
                    if(used_qd[qd - 1] == 1):
                        print("Error: this quadrant has already been assigned")
                        continue
                    used_qd[qd - 1] = 1
                    b.quadrant = qd
                    break
                print("Error: the quadrant must be an integer in the range 1-4")

        start_time = None
        source_pos = None

        while(True):
            disconnected = False
            start_time = await ask("Seconds before the next recording starts (q to quit): ")
            try:
                start_time = int(start_time)
            except ValueError:
                if(start_time == 'q'): 
                    break
                print("The start time must be an integer")
                continue

            while(True):
                source_pos = parse_xy(await ask("Enter the source position x, y [m]: "))
                if(source_pos is not None):
                    break
                print("Error: the source position must be two numbers, e.g. 1.5, 2.5")

            for b in boards.values():
                b.rx = bytearray()
                b.expected_len = None
                b.done.clear()
                b.next_print = PROGRESS_STEP
                if(not b.client.is_connected):
                    print(f"The board {b.address} is not connected")
                    disconnected = True 

            if(disconnected):
                continue

            print(f"The next recording will start in {start_time} seconds")
            await schedule_rec(start_time, boards)

            # One deadline for all boards: the boards send in parallel, so every board gets the same total time
            deadline = time.monotonic() + start_time + DATA_TIMEOUT_S
            missing = False
            for b in boards.values():
                if(b.done.is_set()):    # already complete: wait_for with an expired deadline would fail even then
                    continue
                try:
                    await asyncio.wait_for(b.done.wait(), timeout=max(0.0, deadline - time.monotonic()))
                except TimeoutError:
                    print(f"Board {b.address} data not received: {len(b.rx)} / {b.expected_len} bytes")
                    missing = True

            if(missing):
                continue

            plot_recording(boards)
            gui_task = asyncio.create_task(pump_gui())

            while(True):
                answer = (await ask("Save this recording? [y/n]: ")).strip().lower()
                if(answer in ("y", "n")):
                    break
                print("Error: answer y or n")
            plt.close("all")
            gui_task.cancel()
            if(answer == "n"):
                print("Recording discarded")
                continue

            run_dir = save_recording(boards, source_pos)
            add_to_test_set(run_dir)

    finally:
        CLOSING = True
        for b in boards.values():
            await b.client.disconnect()

if __name__ == "__main__":
    asyncio.run(main())