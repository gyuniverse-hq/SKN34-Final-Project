"""Full-image preprocessing and reproducible augmentation over audited pixels."""

import hashlib
import io
import multiprocessing
from pathlib import Path

import numpy as np
import torch
from PIL import Image, ImageOps
from torch.utils.data import Dataset
from torchvision import transforms

from .common import PREPROCESSING


def transform(training=False):
    augment = [
        transforms.RandomAffine(degrees=5, translate=(0.02, 0.02)),
        transforms.ColorJitter(brightness=0.1, contrast=0.1, saturation=0.05),
    ]
    return transforms.Compose(
        [
            *(augment if training else []),
            transforms.ToTensor(),
            transforms.Normalize(PREPROCESSING["mean"], PREPROCESSING["std"]),
        ]
    )


def prepare_image(raw):
    with Image.open(io.BytesIO(raw)) as image:
        if image.format not in ("PNG", "JPEG") or image.width * image.height > 30_000_000:
            raise ValueError("Expected JPEG/PNG up to 30 megapixels")
        image.load()
        rgb = ImageOps.exif_transpose(image).convert("RGB")
        return transform()(rgb.resize((256, 256), Image.Resampling.BILINEAR))


class Acne04Dataset(Dataset):
    def __init__(self, manifest, audit_root, fold, split, seed=None):
        lookup = {row["id"]: row for row in manifest["records"]}
        self.records = [lookup[i] for i in manifest["folds"][fold][split]]
        self.cache_path = str(Path(audit_root) / "pixels.npy")
        self._cache = None
        self.seed = seed
        self.epoch = multiprocessing.Value("i", 0) if seed is not None else None
        self.transform = transform(seed is not None)

    def __len__(self):
        return len(self.records)

    def __getstate__(self):
        return {**self.__dict__, "_cache": None}

    def set_epoch(self, epoch):
        if self.epoch is not None:
            self.epoch.value = epoch

    def __getitem__(self, index):
        if self._cache is None:
            self._cache = np.load(self.cache_path, mmap_mode="r", allow_pickle=False)
        row = self.records[index]
        image = Image.fromarray(self._cache[row["cache_index"]])
        if self.seed is None:
            tensor = self.transform(image)
        else:
            identity = f"{self.seed}:{self.epoch.value}:{row['id']}".encode()
            seed = int.from_bytes(hashlib.sha256(identity).digest()[:8], "little")
            with torch.random.fork_rng(devices=[]):
                torch.set_rng_state(torch.Generator().manual_seed(seed).get_state())
                tensor = self.transform(image)
        return tensor, torch.tensor(row["grade"], dtype=torch.long), index
