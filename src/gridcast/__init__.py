"""GridCast: batch forecasting of Great Britain electricity demand."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("gridcast")
except PackageNotFoundError:  # running from a source tree without installation
    __version__ = "0.0.0+unknown"

__all__ = ["__version__"]
