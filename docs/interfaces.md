# Board Interface Development

BioGUI is designed to be easily extensible. Add a new interface\_<name>.py under biogui/platforms/<name>/ (one subfolder per device family, or colocate with an existing platform package such as WULPUS).

## Interface File Structure

An interface file is a Python module that must define specific variables and functions.

### Required Variables

- `packetSize`: `int`
  - The size in bytes of a single data packet received from the board.
- `startSeq`: `list[bytes | float]`
  - A sequence of bytes to send to the board to start acquisition. Floats are interpreted as delays in seconds between commands.
- `stopSeq`: `list[bytes | float]`
  - A sequence of bytes to send to stop acquisition.
- `sigInfo`: `dict`
  - A dictionary defining the signals. Keys are signal names, and values are dictionaries with `fs` (sampling rate) and `nCh` (number of channels).
  - Example: `{"emg": {"fs": 1000, "nCh": 8}, "acc": {"fs": 50, "nCh": 3}}`

### Required Functions

- `decodeFn(data: bytes) -> dict[str, np.ndarray]`
  - Takes a raw packet of bytes and returns a dictionary where keys match `sigInfo` and values are NumPy arrays of shape `(nSamples, nChannels)`.
  - It must return **every** key of `sigInfo` on **every** call. Use a zero-row array (`np.empty((0, nCh), dtype=...)`) for a signal that this particular packet carries nothing for. Give those placeholders the same dtype as the filled arrays: the recording writer locks each signal's dtype to the first array it sees.

## Signal Types

Each entry of `sigInfo` may carry an `extras` dictionary whose `type` key selects how the signal is filtered and plotted. It defaults to `"time-series"`.

| `type` | Preprocessing | Visualization |
| --- | --- | --- |
| `"time-series"` | Butterworth / notch filters, configurable per signal | Scrolling line plot, one trace per channel |
| `"ultrasound"` | None (filtering happens in the plot mode) | A-mode trace or M-mode depth-time heatmap |
| `"radar"` | None (range processing happens in the plot mode) | Range-time heatmap of FMCW radar frames |

`"ultrasound"` and `"radar"` signals also read their geometry from `extras`; see `MModePlotMode` and `RadarPlotMode` in [`biogui/views/plot_modes`](https://github.com/pulp-bio/biogui/blob/main/biogui/views/plot_modes) for the keys each one expects. A radar signal carries one flat stream of frames, so its `fs` is the sample rate of that stream (`frame_rate * samples_per_frame`), not the frame rate.

## Example: Dummy Interface

Here is a simplified example of an interface:

```python
import numpy as np

# Requirements
packetSize = 150
startSeq = [b'18']
stopSeq = [b'25']
sigInfo = {"test": {"fs": 100, "nCh": 1}}

def decodeFn(data):
    # Process 'data' and return signals
    val = np.frombuffer(data, dtype=np.int16)
    return {"test": val.reshape(-1, 1)}
```

## Tips for Development

- Look at existing files (e.g. biogui/platforms/dummy/interface_dummy.py) for reference.
- Ensure the sampling rates (`fs`) in `sigInfo` accurately reflect the board's output for correct visualization.
