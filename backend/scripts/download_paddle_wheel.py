"""Download the GPU wheel completely and verify it before pip sees the file."""

import argparse
from email.parser import Parser
import os
from pathlib import Path
import time
from urllib.request import Request, urlopen
from zipfile import BadZipFile, ZipFile

WHEEL_NAME = "paddlepaddle_gpu-3.3.1-cp312-cp312-linux_x86_64.whl"
WHEEL_URL = (
    "https://paddle-whl.cdn.bcebos.com/stable/cu118/paddlepaddle-gpu/" + WHEEL_NAME
)


def validate_wheel(path):
    with ZipFile(path) as archive:
        bad = archive.testzip()
        if bad:
            raise BadZipFile(f"CRC check failed: {bad}")
        prefix = "paddlepaddle_gpu-3.3.1.dist-info/"
        metadata = Parser().parsestr(archive.read(prefix + "METADATA").decode())
        if metadata["Name"].replace("_", "-") != "paddlepaddle-gpu":
            raise ValueError("Unexpected wheel package name")
        if metadata["Version"] != "3.3.1":
            raise ValueError("Unexpected wheel package version")
        archive.read(prefix + "WHEEL")


def download_once(path):
    # A unique query avoids an intermediary reusing an incomplete cached response.
    request = Request(
        WHEEL_URL + f"?download=1&request={time.time_ns()}",
        headers={"Cache-Control": "no-cache", "Accept-Encoding": "identity"},
    )
    with urlopen(request, timeout=120) as response:
        if response.status != 200 or response.headers.get("Content-Range"):
            raise ValueError("Expected a full HTTP 200 response, not a partial file")
        length = response.headers.get("Content-Length")
        expected = int(length) if length else None
        received = 0
        next_progress = 256 * 1024 * 1024
        with path.open("wb") as output:
            while chunk := response.read(8 * 1024 * 1024):
                output.write(chunk)
                received += len(chunk)
                if received >= next_progress:
                    print(
                        f"Paddle wheel: {received // (1024 * 1024)} MiB downloaded",
                        flush=True,
                    )
                    next_progress += 256 * 1024 * 1024
        if expected is not None and received != expected:
            raise ValueError(
                f"Incomplete download: expected {expected}, received {received} bytes"
            )
    validate_wheel(path)


def prepare(directory, attempts=3):
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / WHEEL_NAME
    if target.exists():
        try:
            validate_wheel(target)
            print("Using verified cached Paddle wheel", flush=True)
            return target
        except (BadZipFile, KeyError, ValueError, UnicodeError):
            target.unlink()
    temporary = target.with_suffix(".whl.part")
    for attempt in range(1, attempts + 1):
        try:
            print(f"Downloading Paddle GPU wheel ({attempt}/{attempts})", flush=True)
            download_once(temporary)
            os.replace(temporary, target)
            print("Paddle wheel size, ZIP CRC and metadata verified", flush=True)
            return target
        except Exception as error:
            temporary.unlink(missing_ok=True)
            print(f"Paddle wheel download/validation failed: {error}", flush=True)
            if attempt == attempts or isinstance(error, OSError) and error.errno == 28:
                raise
            time.sleep(2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    prepare(args.directory)
