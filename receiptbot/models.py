"""Fetch only versioned public model weights, never send document data."""
from hashlib import file_digest
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

import requests


WEIGHTS = {
    "det": ("PaddlePaddle/PP-OCRv5_mobile_det_onnx", "e6f4fa85f00e168c862bc462aebca69eef9b3d3d",
            "a431985659dc921974177a95adcfbb90fd9e51989a5e04d70d0b75f597b6e61d"),
    "rec": ("metrika-labs/PP-OCRv6_medium_rec_cyrillic_onnx", "ec1ce04049f2ef20125e9d0b2f38177b2a87d79e",
            "7783d40db0a9a09a6c8bdd35bc707132b1308d6ad03e03e5ec174b8c14ca0920"),
}


def checksum(path: Path) -> str:
    with path.open("rb") as f:
        return file_digest(f, "sha256").hexdigest()


def weights() -> dict[str, str]:
    directory = Path(os.getenv("MODEL_DIR", "models"))
    directory.mkdir(parents=True, exist_ok=True)
    files = {}
    for key, (repo, revision, digest) in WEIGHTS.items():
        path = directory / f"{key}.onnx"
        if not path.is_file() or checksum(path) != digest:
            url = f"https://huggingface.co/{repo}/resolve/{revision}/inference.onnx"
            with requests.get(url, stream=True, timeout=(15, 120)) as response:
                response.raise_for_status()
                with NamedTemporaryFile(dir=directory, delete=False) as out:
                    temp = Path(out.name)
                    try:
                        for chunk in response.iter_content(256 * 1024):
                            out.write(chunk)
                        out.close()
                        if checksum(temp) != digest:
                            raise ValueError(f"Ошибка проверки SHA-256 для {repo}")
                        temp.replace(path)
                    finally:
                        temp.unlink(missing_ok=True)
        files[key] = str(path.resolve())
    return files


if __name__ == "__main__":
    print(weights())
