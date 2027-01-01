"""Error hierarchy and documented exit codes for wavcues."""

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_MALFORMED = 3
EXIT_REFUSED = 4


class WavCuesError(Exception):
    """Base error mapped to a stable CLI exit code."""

    exit_code: int = EXIT_ERROR


class UsageError(WavCuesError):
    """Invalid CLI arguments or missing required flag."""

    exit_code = EXIT_USAGE


class MalformedFileError(WavCuesError):
    """Truncated, invalid, or unsupported WAV/RF64/marker input file."""

    exit_code = EXIT_MALFORMED


class SafetyRefusalError(WavCuesError):
    """Refused destructive overwrite or out-of-bounds marker shift."""

    exit_code = EXIT_REFUSED
