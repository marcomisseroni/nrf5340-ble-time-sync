import asyncio
import numpy as np
import yaml
import struct
import subprocess
import sys

from bleak import BleakScanner, BleakClient
from datetime import datetime
from pathlib import Path
from functools import partial
from bleak.exc import BleakError
from download import correct_tick_err

N_BOARDS = 4
CONN_COUNT = 0
BOARD_NAME = "sensei_node"
CLOSING = False

CMD_UUID = "aaa"    # to be updated
DATA_UUID = "AAA"

ROOT = Path(__file__).parent
OUTPUT_DIR = ROOT / "data" / "raw"
TEST_SET_NAME = "nn_test"   # every recording is appended to localization_algorithms/data/measured/<TEST_SET_NAME>/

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
    Class that hold important info about each board
    """

    def __init__(self, is_central: bool, client: BleakClient, address: str) -> None:
        self.quadrant = None
        self.address = address
        self.client = client
        self.is_central = is_central
        self.rx = bytearray()
        self.expected_len = None
        self.done = asyncio.Event()
        self.reconnect_task = None

async def reconnect(board: Board) -> None:
    """
    Function called by disconnect_callback to reconnect the board.
    """
    if(not CLOSING):
        res = None
        print("Starting reconnect procedure")
        while(True):
            try:
                while(res is None):
                    res = await BleakScanner.find_device_by_address(board.address, timeout=10.0)
                await board.client.connect()
                await board.client.start_notify(DATA_UUID, partial(notify_callback, board))
            except (BleakError, TimeoutError):
                await asyncio.sleep(2)
                continue
            break
        print("Reconnection completed")

def disconnect_callback(boards: dict, client_obj: BleakClient) -> None:
    """
    Callback called on disconnection.
    """
    board = boards[client_obj.address]
    board.reconnect_task = asyncio.create_task(reconnect(board))
    print(client_obj)

def notify_callback(board: Board,char: str, data: bytearray) -> None:
    """
    Callback for each packet received.
    """
    board.rx.extend(data)
    if(board.expected_len is None):
        if(len(board.rx) < 9):  # 9: 0 -> uint8 rec_axes, 1-4 -> uint32 saved_samples (little endian), 5-8 -> uint32 saved_ts (little endian)
            return
        rec_axes, saved_samples, saved_ts = struct.unpack_from('<BII', board.rx, 0)
        board.expected_len = 9 + saved_samples * rec_axes * 2 + saved_ts * 8
    if(len(board.rx) >= board.expected_len):
            board.done.set()

async def init() -> dict:
    """
    Connect the computer to the boards. It waits untill all boards are connected.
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
        await client.connect()
        cmd_char = client.services.get_characteristic(CMD_UUID)
        is_central = False
        if(cmd_char is not None):
            is_central = True
        boards[d.address] = Board(is_central, client, d.address)
        await client.start_notify(DATA_UUID, partial(notify_callback, boards[d.address]))
    return boards

async def schedule_rec(start_time: int, boards: dict) -> None:
    """
    Send details for the next recording to the central.
    """
    for b in boards.values():
        if(b.is_central): central_addr = b.address

    payload = struct.pack('<I', start_time * 1000)
    await boards[central_addr].client.write_gatt_char(CMD_UUID, payload, response=True)

def collect_measurements(board) -> tuple[np.ndarray, np.ndarray]:
    """
    Given a connection download the recorded data.
    """
    rec_axes, saved_samples, saved_ts = struct.unpack_from('<BII', board.rx, 0)
    rec_buf = np.frombuffer(board.rx, dtype='<i2', count=saved_samples*rec_axes, offset=9)
    rec_ts = np.frombuffer(board.rx, dtype='<u8', count=saved_ts, offset=9+saved_samples*rec_axes*2)
    rec_buf = rec_buf.reshape(saved_samples, rec_axes)

    if(saved_samples * rec_axes != 184320):
        print(f"Warning: the board: {board.address} sent an unexpected number of samples")

    return rec_buf, rec_ts

def parse_xy(text: str) -> list | None:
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

def save_recording(boards: dict, source_pos: list) -> Path:
    """
    Save one .npz + one .yaml per board in OUTPUT_DIR/<date>/, same format as download.py.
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

def central_check(boards: dict) -> int:
    """
    Check if we have exactly 1 central.
    """
    central_count = 0
    for b in boards.values():
        if(b.is_central): central_count += 1
    return central_count

async def main():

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
                qd = await asyncio.to_thread(input, "Quadrant of the board:")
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
            print("Enter how many second will pass before starting the next recording:")
            start_time = await asyncio.to_thread(input)
            try:
                start_time = int(start_time)
            except ValueError:
                if(start_time == 'q'): 
                    break
                print("The start time must be an integer")
                continue
            
            print(f"The next recording will start in {start_time} seconds")

            while(True):
                source_pos = parse_xy(await asyncio.to_thread(input, "Enter the source position x, y [m]: "))
                if(source_pos is not None):
                    break
                print("Error: the source position must be two numbers, e.g. 1.5, 2.5")

            for b in boards.values():
                b.rx = bytearray()
                b.expected_len = None
                b.done.clear()
                if(not b.client.is_connected):
                    print(f"The board {b.address} is not connected")
                    disconnected = True 

            if(disconnected):
                continue

            await schedule_rec(start_time, boards)

            missing = False
            for b in boards.values():
                try:
                    await asyncio.wait_for(b.done.wait(), timeout=start_time + 55)
                except TimeoutError:
                    print(f"Board {b.address} data not received")
                    missing = True

            if(missing):
                continue

            run_dir = save_recording(boards, source_pos)
            add_to_test_set(run_dir)

    finally:
        CLOSING = True
        for b in boards.values():
            await b.client.disconnect()

if __name__ == "__main__":
    asyncio.run(main())