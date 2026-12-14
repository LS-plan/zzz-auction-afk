"""轻量级 Z 级 / 全图鉴 ONNX 视觉嵌入识别器。

基于 ONNX Runtime（纯 CPU 亚毫秒推理）+ 383 组全图鉴原型向量（覆盖 329/329 图鉴与 44/44 Z 级），
支持 0°/90°/180°/270° 四向旋转检索与 Z 级发光边框内裁增强；缺失依赖或模型文件时安全降级为 None。
模型权重来源参考：yyRobin1134/auction-tycoon (item_embedder.onnx / item_embeddings.npz)。
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from cv2.typing import MatLike

from .board import bounds

try:
    import onnxruntime as _ort
except ImportError:
    _ort = None


DEFAULT_ML_DIR = Path(__file__).parent / 'assets' / 'ml'
VALID_QUALITIES = ('Z', 'S', 'A', 'B', 'C')


@dataclass(frozen=True, slots=True)
class EmbeddingMatch:
    price: int
    category: str
    quality: str
    similarity: float
    margin: float


def preprocess_crop_tensor(rgb_crops: list[np.ndarray], size: int = 64) -> np.ndarray:
    """保持主体宽高比居中截取并缩放到 NCHW float32 [0, 1] 张量。"""
    batch = np.empty((len(rgb_crops), 3, size, size), dtype=np.float32)
    for i, img in enumerate(rgb_crops):
        h, w = img.shape[:2]
        short = min(h, w)
        cap = max(short, round(short * 1.15))
        th, tw = min(h, cap), min(w, cap)
        y0 = (h - th) // 2
        x0 = (w - tw) // 2
        cropped = img[y0:y0 + th, x0:x0 + tw]
        interp = cv2.INTER_AREA if min(th, tw) >= size else cv2.INTER_CUBIC
        resized = cv2.resize(cropped, (size, size), interpolation=interp)
        batch[i] = resized.transpose(2, 0, 1).astype(np.float32) / 255.0
    return batch


class OnnxItemEmbedder:
    """轻量 CNN 藏品贴图向量检索器（全图鉴 329/329 + 全部 Z 级，四向旋转匹配）。"""

    def __init__(self, session: Any, proto_path: Path) -> None:
        self._sess = session
        self._input_name = session.get_inputs()[0].name
        with np.load(proto_path, allow_pickle=False) as data:
            self.embeddings = data['embeddings'].astype(np.float32)
            self.grades = data['grades']
            self.categories = data['categories']
            self.dimensions = data['dimensions'].astype(np.int32)
            self.prices = data['prices'].astype(np.int64)
        self._emb_dim = int(self.embeddings.shape[1]) if self.embeddings.ndim == 2 else 64

    def embed_batch(self, rgb_crops: list[np.ndarray]) -> np.ndarray:
        if not rgb_crops:
            return np.zeros((0, self._emb_dim), dtype=np.float32)
        tensor = preprocess_crop_tensor(rgb_crops, size=64)
        out = self._sess.run(None, {self._input_name: tensor})[0].astype(np.float32)
        norms = np.maximum(1e-6, np.linalg.norm(out, axis=1, keepdims=True))
        return out / norms

    def match_crop(
        self,
        crop: np.ndarray,
        quality: str,
        width: int,
        height: int,
        *,
        category: str | None = None,
        min_similarity: float = 0.84,
        min_margin: float = 0.20,
    ) -> EmbeddingMatch | None:
        if (crop is None or not isinstance(crop, np.ndarray) or crop.ndim != 3
                or crop.shape[2] != 3 or crop.size == 0 or quality not in VALID_QUALITIES):
            return None
        dim_specs: list[tuple[np.ndarray, int, int]] = [
            (crop, width, height),
            (cv2.rotate(crop, cv2.ROTATE_180), width, height),
            (cv2.rotate(crop, cv2.ROTATE_90_CLOCKWISE), height, width),
            (cv2.rotate(crop, cv2.ROTATE_90_COUNTERCLOCKWISE), height, width),
        ]
        active_specs: list[tuple[np.ndarray, np.ndarray]] = []
        for view_img, cw, ch in dim_specs:
            mask = (self.grades == quality) & (self.dimensions[:, 0] == cw) & (self.dimensions[:, 1] == ch)
            if category is not None:
                mask &= (self.categories == category)
            ids = np.flatnonzero(mask)
            if ids.size > 0:
                active_specs.append((view_img, ids))
        if not active_specs:
            return None
        vecs = self.embed_batch([spec[0] for spec in active_specs])
        by_key: dict[tuple[str, int], float] = {}
        for (_, ids), vec in zip(active_specs, vecs):
            sims = self.embeddings[ids] @ vec
            for idx, sim in zip(ids, sims):
                key = (str(self.categories[idx]), int(self.prices[idx]))
                s_val = float(sim)
                if s_val > by_key.get(key, -1.0):
                    by_key[key] = s_val
        ordered = sorted(by_key.items(), key=lambda pair: pair[1], reverse=True)
        (best_cat, best_price), best_sim = ordered[0]
        second_sim = ordered[1][1] if len(ordered) > 1 else 0.0
        margin = best_sim - second_sim
        if best_sim < min_similarity or margin < min_margin:
            return None
        return EmbeddingMatch(best_price, best_cat, quality, round(best_sim, 4), round(margin, 4))

    def match_board_item(
        self,
        normalized_rgb: MatLike,
        item: dict[str, Any],
        *,
        min_similarity: float = 0.84,
        min_margin: float = 0.20,
    ) -> EmbeddingMatch | None:
        quality = item.get('quality')
        width = item.get('width')
        height = item.get('height')
        if (quality not in VALID_QUALITIES or not isinstance(width, int) or not isinstance(height, int)
                or width < 1 or height < 1):
            return None
        x1, y1, x2, y2 = bounds(item['row'], item['col'], height, width)
        crop = normalized_rgb[y1 + 2:y2 - 3, x1 + 2:x2 - 3]
        if crop.size == 0 or min(crop.shape[:2]) < 16:
            return None
        inner = crop[6:-6, 6:-6] if min(crop.shape[:2]) > 36 else None
        # Z 级带亮边先裁内圈去发光框，其余品质先用全裁图、未命中时尝试内圈去边框。
        candidates = (inner, crop) if quality == 'Z' else (crop, inner)
        for sample in candidates:
            if sample is None or sample.size == 0:
                continue
            matched = self.match_crop(
                sample, quality, width, height,
                category=item.get('category'),
                min_similarity=min_similarity,
                min_margin=min_margin,
            )
            if matched is not None:
                return matched
        return None


def load_item_embedder(ml_dir: Path | None = None) -> OnnxItemEmbedder | None:
    """加载轻量 ONNX 嵌入模型与图鉴原型库，缺失依赖或文件时返回 None。"""
    if _ort is None:
        return None
    base = ml_dir or DEFAULT_ML_DIR
    model_path = base / 'item_embedder.onnx'
    proto_path = base / 'item_embeddings.npz'
    if not model_path.is_file() or not proto_path.is_file():
        return None
    opts = _ort.SessionOptions()
    opts.intra_op_num_threads = 1
    opts.inter_op_num_threads = 1
    opts.graph_optimization_level = _ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    try:
        sess = _ort.InferenceSession(str(model_path), sess_options=opts, providers=['CPUExecutionProvider'])
        return OnnxItemEmbedder(sess, proto_path)
    except Exception:
        return None
