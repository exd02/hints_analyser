import logging
import matplotlib.pyplot as plt
import pickle
import sys
from collections import defaultdict
from pathlib import Path

# =========================
# Logging
# =========================
LOG_FILE = "hint_analysis.log"

logging.basicConfig(
    filename=LOG_FILE,
    filemode="w",  # clear log every exec
    level=logging.DEBUG,
    format="[%(levelname)s] %(message)s",
)

log = logging.getLogger(__name__)
plt.set_loglevel("warning") # suppress matplotlib debug logs

# =========================
# Consts
# =========================
FILE_MAGIC = b"UTXO"
FILE_VERSION = 0
FILE_HEADER_SIZE = 9 # 4 bytes magic + 1 byte version + 4 bytes stop_height
BLOCK_HEADER_SIZE = 12 # 4 bytes height + 8 bytes offset

# =========================
# Util
# =========================
# Formatted string with dots as thousands separators (e.g., "1.234.567")
def fmt(n: int) -> str:
    return f"{n:,}".replace(",", ".")

# =========================
# Parser hintfile
# =========================
def read_hintfile(path: str):
    """
    Read and parse a hint file containing UTXO spend information.
    
    The file format consists of:
    - File header: magic (4 bytes) + version (1 byte) + stop_height (4 bytes)
    - Block header table: height (4 bytes), offset (8 bytes)
    - Block data: num_hints (4 bytes) + hints bits
    
    Args:
        path: Path to the hint file
        
    Returns:
        tuple: (file_data as bytes, dict mapping block_height -> data_offset)
        
    Raises:
        ValueError: If file is invalid (too small, wrong magic, or wrong version)
    """
    path = Path(path)
    log.debug(f'Reading hint file "{path}"')

    with path.open("rb") as f:
        data = f.read()

    if len(data) < FILE_HEADER_SIZE:
        log.error("File too small to be a valid hint file")
        raise ValueError("Invalid hint file")

    # ---- File header ----
    magic = data[0:4]
    version = data[4]
    stop_height = int.from_bytes(data[5:9], "little")

    if magic != FILE_MAGIC or version != FILE_VERSION:
        log.error("file magic/version incompatible")
        raise ValueError("Invalid magic/version")

    log.debug(f"this hintfile stops at height {stop_height}")

    # ---- Block header table ----
    offsets = {}

    cursor = FILE_HEADER_SIZE
    for _ in range(stop_height):
        height = int.from_bytes(data[cursor:cursor+4], "little")
        offset = int.from_bytes(data[cursor+4:cursor+12], "little")
        offsets[height] = offset
        cursor += BLOCK_HEADER_SIZE

    return data, offsets

# =========================
# Bits statistics
# =========================
def analyze_block_bits(bit_bytes: bytes, bit_count: int, threshold: int,
                       runs_0, runs_1, packing_blocks):
    """
    Analyze bit patterns in a block to collect run-length statistics.
    
    This function processes a bit array and identifies runs of consecutive
    identical bits (0s or 1s). It categorizes runs as either:
    - Large runs (>= threshold): suitable for RLE compression
    - Small runs (< threshold): accumulated into literal packing blocks
    
    Args:
        bit_bytes: Raw bytes representing the bit array of the block
        bit_count: Number of valid bits to process (may be < len(bit_bytes)*8)
        threshold: Minimum run length to be considered for RLE encoding
        runs_0: Dictionary to accumulate run-length histogram for 0-bits
        runs_1: Dictionary to accumulate run-length histogram for 1-bits
        packing_blocks: Dictionary to accumulate literal block size histogram
        
    Side effects:
        Updates the three dictionary arguments with observed statistics
    """
    # Save the previous bit so we can count runs (how many times the same bit repeats)
    prev_bit = (bit_bytes[0] >> 7) & 1
    
    # Run-length is how many times the same bit has repeated so far
    run_len = 0

    # Literal length counts how many bits have been read that are not part of runs
    literal_len = 0
    bits_read = 0

    for byte in bit_bytes:
        for i in range(7, -1, -1):
            if bit_count == bits_read:
                break

            curr_bit = (byte >> i) & 1
            bits_read += 1

            if curr_bit == prev_bit:
                run_len += 1
                continue

            # Run ended - record it
            if prev_bit == 0:
                runs_0[run_len] += 1
            else:
                runs_1[run_len] += 1

            # Decide if this run should be RLE-encoded or added to literals
            if run_len < threshold:
                literal_len += run_len
            else:
                # Large run - if we have accumulated literals, flush them
                if literal_len:
                    packing_blocks[literal_len] += 1
                    literal_len = 0

            prev_bit = curr_bit
            run_len = 1

    # Final flush - record the last run that was being counted
    if prev_bit == 0:
        runs_0[run_len] += 1
    else:
        runs_1[run_len] += 1

    if run_len < threshold:
        literal_len += run_len

    if literal_len:
        packing_blocks[literal_len] += 1

# =========================
# Driver
# =========================
def analyze_hintfile(path: str, threshold=9):
    """
    Analyze an entire hint file and collect compression statistics.
    
    Processes all blocks in the hint file to build histograms of:
    - Run lengths for 0-bits (spent UTXOs)
    - Run lengths for 1-bits (unspent UTXOs)
    - Literal block sizes (accumulated sequences of runs < threshold)
    
    Note: Literal blocks represent "messy" regions where multiple small runs
    occur consecutively. These blocks can be any size and are better suited
    for bit-packing than RLE encoding.
    
    Args:
        path: Path to the hint file
        threshold: Minimum run length to consider for RLE encoding (default: 9)
        
    Returns:
        tuple: (runs_0, runs_1, packing_blocks) - three defaultdict(int) 
               containing histograms of observed patterns
    """
    data, offsets = read_hintfile(path)

    runs_0 = defaultdict(int)
    runs_1 = defaultdict(int)
    packing_blocks = defaultdict(int)

    for height, offset in offsets.items():
        num_hints = int.from_bytes(data[offset:offset+4], "little")
        log.debug(f"reading block {height} (data starts at offset {offset}, with {num_hints} hints)")

        bit_count = num_hints
        byte_count = (bit_count + 7) // 8

        bit_start = offset + 4
        bit_end = bit_start + byte_count
        bit_bytes = data[bit_start:bit_end]

        analyze_block_bits(
            bit_bytes,
            bit_count,
            threshold,
            runs_0,
            runs_1,
            packing_blocks,
        )

        log.debug("stored hints data")

    return runs_0, runs_1, packing_blocks

# =========================
# Reports
# =========================
def print_total_bits(runs, label):
    """
    Print the total number of bits (spent or unspent) from the run histogram.
    Args:
        runs: Histogram of run lengths for bits (0 or 1)
        label: String label to describe the bit type (e.g., "spent (0)", "unspent (1)")
    """
    total = sum(run_len * count for run_len, count in runs.items())
    print(f"total {label}: {fmt(total)}")

def print_run_stats(runs_0, runs_1, threshold):
    """
    Print statistics about runs that are candidates for RLE compression.
    
    Counts and displays how many runs of length >= threshold were observed
    across both 0-bits and 1-bits.
    
    Args:
        runs_0: Histogram of run lengths for 0-bits
        runs_1: Histogram of run lengths for 1-bits
        threshold: Minimum run length to count as RLE candidate
    """
    large = 0
    for runs in (runs_0, runs_1):
        for run_len, count in runs.items():
            if run_len >= threshold:
                large += count

    print(f"runs >= {threshold} (RLE candidates): {fmt(large)}x")

def print_bit_packing_stats(packing_blocks):
    """
    Print statistics about literal packing block sizes.
    
    Shows how often small (<64 bits) vs large (>=64 bits) literal blocks
    occur. This helps determine if 64-bit packing is sufficient.
    
    Args:
        packing_blocks: Histogram of literal block sizes
    """
    less_64 = more_64 = 0
    for size, count in packing_blocks.items():
        if size < 64:
            less_64 += count
        else:
            more_64 += count

    print(f"bit packing with less than 64 bits happens: {fmt(less_64)}x")
    print(f"bit packing with more than 64 bits happens: {fmt(more_64)}x")

# =========================
# Plot Graphics
# =========================
def plot_run_distribution(runs_0, runs_1, save_path=None):
    """
    Create a log-log scatter plot of run-length distributions.
    
    Visualizes the frequency of different run lengths for both spent (0)
    and unspent (1) UTXOs. The log-log scale reveals power-law behavior and
    helps identify optimal compression strategies (you can toggle log-log
    visualization by pressing 'k' in the graph view).
    
    Args:
        runs_0: Histogram of run lengths for 0-bits (spents)
        runs_1: Histogram of run lengths for 1-bits (unspents)
        save_path: Optional path to save the figure as a pickle file
                   for later reloading without re-running analysis
    """
    x0 = list(runs_0.keys())
    y0 = list(runs_0.values())

    x1 = list(runs_1.keys())
    y1 = list(runs_1.values())

    fig, ax = plt.subplots()
    ax.scatter(x0, y0, label="Spents (0)", color="red")
    ax.scatter(x1, y1, label="Unspents (1)", color="green")

    ax.set_xscale("log")
    ax.set_yscale("log")
    ax.set_xlabel("Run length (bits)")
    ax.set_ylabel("Occurrences")
    ax.set_title("Bit run-length distribution by value (log–log)")
    ax.legend()

    # Save plot as Figure object so it can be reloaded later without
    # running analysis again as it can be time-consuming
    if save_path:
        with open(save_path, "wb") as f:
            pickle.dump(fig, f)
        print(f"Plot saved as Figure in {save_path}")

    plt.show()


# =========================
# Main
# =========================
if __name__ == "__main__":
    # Get hintfile name from command-line argument, default to 'main.hints'
    hintfile = sys.argv[1] if len(sys.argv) > 1 else "main.hints"
    runs_0, runs_1, packing_blocks = analyze_hintfile(hintfile, threshold=9)

    print_run_stats(runs_0, runs_1, threshold=9)
    print_bit_packing_stats(packing_blocks)
    print_total_bits(runs_0, "spent (0)")
    print_total_bits(runs_1, "unspent (1)")

    plot_run_distribution(runs_0, runs_1, save_path="run_distribution.pkl")