"""Single-input CPU inference for the pinned super-apple/spam-classifier-ru."""
import hashlib
import json
import socket
import sys
from pathlib import Path

import numpy as np
from safetensors import safe_open
from scipy.special import ndtr, softmax
from tokenizers import Tokenizer


FILES = {
    "model.safetensors": "6c8479afbc1130695e5f64406ad00c11322d8dac16b653460718195cbfcbde74",
    "tokenizer.json": "3add8ed814a1f5b74b15dfc38e5b1917d4a2f0afcf8f1c14ec407dbed4d401ec",
}


class RuBert:
    def __init__(self, path: Path):
        for name, digest in FILES.items():
            with (path / name).open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                    raise ValueError(f"Bad digest for {name}")
        self.tokenizer = Tokenizer.from_file(str(path / "tokenizer.json"))
        self.tokenizer.no_padding()
        self.tokenizer.enable_truncation(max_length=128)
        with safe_open(str(path / "model.safetensors"), framework="np") as model:
            self.w = {key: model.get_tensor(key) for key in model.keys()}

    def linear(self, x, name):
        return x @ self.w[name + ".weight"].T + self.w[name + ".bias"]

    def norm(self, x, name):
        centered = x - x.mean(axis=-1, keepdims=True)
        std = np.sqrt((centered ** 2).mean(axis=-1, keepdims=True) + 1e-12)
        return centered / std * self.w[name + ".weight"] + self.w[name + ".bias"]

    def score(self, text: str) -> float:
        # A single unpadded sequence needs no attention mask. The dimensions
        # and exact GELU below are specific to this revision of RuBERT-tiny2.
        ids = self.tokenizer.encode(text).ids
        x = self.norm(
            self.w["bert.embeddings.word_embeddings.weight"][ids]
            + self.w["bert.embeddings.token_type_embeddings.weight"][0]
            + self.w["bert.embeddings.position_embeddings.weight"][:len(ids)],
            "bert.embeddings.LayerNorm",
        )
        for layer in range(3):
            p = f"bert.encoder.layer.{layer}."
            q, k, v = (
                self.linear(x, p + "attention.self." + name).reshape(-1, 12, 26).transpose(1, 0, 2)
                for name in ("query", "key", "value")
            )
            weights = softmax((q @ k.transpose(0, 2, 1)) / (26 ** 0.5), axis=-1)
            context = (weights @ v).transpose(1, 0, 2).reshape(-1, 312)
            x = self.norm(x + self.linear(context, p + "attention.output.dense"),
                          p + "attention.output.LayerNorm")
            h = self.linear(x, p + "intermediate.dense")
            x = self.norm(x + self.linear(h * ndtr(h), p + "output.dense"), p + "output.LayerNorm")
        pooled = np.tanh(self.linear(x[0], "bert.pooler.dense"))
        return float(softmax(self.linear(pooled, "classifier"))[1])


def serve(model: RuBert, path: Path) -> None:
    path.unlink(missing_ok=True)
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(path))
        server.listen(12)
        while True:
            conn, _ = server.accept()
            with conn:
                conn.settimeout(2)
                try:
                    with conn.makefile("rb") as stream:
                        line = stream.readline(32768)
                    if not line.endswith(b"\n"):
                        continue
                    text = json.loads(line)
                    if isinstance(text, str) and 0 < len(text) <= 4096:
                        conn.sendall((json.dumps(model.score(text), allow_nan=False) + "\n").encode())
                except (OSError, ValueError, RecursionError):
                    continue


if __name__ == "__main__":
    serve(RuBert(Path(sys.argv[1])), Path(sys.argv[2]))
