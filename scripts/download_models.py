#!/usr/bin/env python3
"""Download the 384-dim multilingual embedding model into ./models idempotently."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

MODEL_ID = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
LOCAL_SUBDIR = "paraphrase-multilingual-MiniLM-L12-v2"


def is_downloaded(target_dir: Path) -> bool:
    has_config = (target_dir / "config.json").is_file()
    has_weights = (target_dir / "model.safetensors").is_file() or (
        target_dir / "pytorch_model.bin"
    ).is_file()
    return has_config and has_weights


def download_via_local_hf(target_dir: Path) -> bool:
    try:
        from huggingface_hub import snapshot_download  # type: ignore
    except ImportError:
        return False

    snapshot_download(
        repo_id=MODEL_ID,
        local_dir=str(target_dir),
        local_dir_use_symlinks=False,
    )
    return True


def download_via_docker(models_root: Path) -> None:
    abs_root = str(models_root.resolve())
    py_snippet = (
        "from huggingface_hub import snapshot_download; "
        f"snapshot_download(repo_id='{MODEL_ID}', local_dir='/models/{LOCAL_SUBDIR}', "
        "local_dir_use_symlinks=False)"
    )
    cmd = [
        "docker",
        "run",
        "--rm",
        "-v",
        f"{abs_root}:/models",
        "python:3.12-slim",
        "bash",
        "-c",
        f"pip install --no-cache-dir -q huggingface_hub && python -c \"{py_snippet}\"",
    ]
    proc = subprocess.run(cmd, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"Model download container failed with code {proc.returncode}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Download offline embedding model into ./models.")
    parser.add_argument("--models-dir", type=Path, default=Path("models"))
    args = parser.parse_args()

    target_dir = args.models_dir / LOCAL_SUBDIR
    target_dir.mkdir(parents=True, exist_ok=True)

    if is_downloaded(target_dir):
        print(f"Embedding model already present at {target_dir}")
        return

    print(f"Downloading {MODEL_ID} into {target_dir}...")
    if not download_via_local_hf(target_dir):
        download_via_docker(args.models_dir)

    if not is_downloaded(target_dir):
        print("ERROR: Model files incomplete after download.", file=sys.stderr)
        sys.exit(1)
    print(f"Model ready at {target_dir}")


if __name__ == "__main__":
    main()
