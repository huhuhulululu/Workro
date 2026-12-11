from pathlib import Path
import tempfile


def config_test_dir():
    """Create an operator fixture beneath a symlink-free temporary root."""
    return tempfile.TemporaryDirectory(dir=str(Path(tempfile.gettempdir()).resolve()))
