"""Shared layout of the calibration code strip (drawn by calib_app, read by analyze_calibration).

Strip: [green marker][gap][ 32 cells x 2 rows ][gap][green marker]
  row 0: frame counter (32 bits, MSB first)
  row 1: input counter (16 bits) | checksum (16 bits)
White cell = 1, black cell = 0. Positions are relative to the markers, so the
strip can be found anywhere in the captured image and at any scale.
"""
CELL = 20
N_BITS = 32
MARKER_W = 20
GAP = 10
ORIGIN = (20, 20)  # top-left of the left marker inside the app window
STRIP_H = 2 * CELL
CHECK_XOR = 0xA5A5


def checksum(frame_idx: int, input_count: int) -> int:
    return ((frame_idx & 0xFFFF) ^ ((frame_idx >> 16) & 0xFFFF) ^ (input_count & 0xFFFF) ^ CHECK_XOR) & 0xFFFF


def encode(frame_idx: int, input_count: int):
    row0 = [(frame_idx >> (N_BITS - 1 - i)) & 1 for i in range(N_BITS)]
    word1 = ((input_count & 0xFFFF) << 16) | checksum(frame_idx, input_count)
    row1 = [(word1 >> (N_BITS - 1 - i)) & 1 for i in range(N_BITS)]
    return row0, row1


def decode(row0, row1):
    frame_idx = 0
    for b in row0:
        frame_idx = (frame_idx << 1) | int(b)
    word1 = 0
    for b in row1:
        word1 = (word1 << 1) | int(b)
    input_count = (word1 >> 16) & 0xFFFF
    ok = (word1 & 0xFFFF) == checksum(frame_idx, input_count)
    return frame_idx, input_count, ok
