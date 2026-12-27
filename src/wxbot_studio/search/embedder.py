"""search.embedder · 本地向量化（BGE-small-zh，CPU）。

状态：W2 实现（母文档 §6.4 / §12.2 / §12.3；embeddings 表 CHECK 见 storage/schema_index.py）。

职责：
- pack_vector / unpack_vector：连续 little-endian float32 BLOB ↔ ndarray，长度必须等于 dimension*4
- Embedder：延迟加载 transformers 的 AutoTokenizer + AutoModel，mean pooling + L2 归一化
- HashEmbedder：确定性离线替身，同接口同维度，只用于测试与「模型缺失时跑通链路」
- load_embedder：优先真模型；仅当 allow_fallback=True 且模型目录不可用时才退 HashEmbedder
- read_model_revision：从旁挂文件 / config.json / 目录名读修订号，读不到返回空串并标 unknown

不做：
- 不联网、不下载模型、不调 LLM API：模型必须已经躺在本地目录（`local_files_only=True`）
- 不设 token 预算、不做静默裁剪：只有模型的 max_position_embeddings 硬限制，触顶批次会计数上报
- 不写库：向量落盘与 dimension / model_revision 一致性校验属 search.syncer
- 不做「转文字」「跳过图片」之类的多模态降级分支（ADR-002 §9）

契约：母文档 §6.4、§12.2、§12.3
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

import numpy as np

#: 索引侧固定的模型标识。写进 embeddings.model_id，改它等于宣布重建索引。
EMBEDDING_MODEL_ID = "bge-small-zh-v1.5"
#: 索引侧固定的向量维度（与 embeddings.dimension、表 CHECK `length(vector_data)=dimension*4` 一致）。
EMBEDDING_DIMENSION = 512
#: 真模型目录（v3 的只读资产；本仓库不下载、不修改它）。
DEFAULT_MODEL_DIR = (
    Path(__file__).resolve().parents[4] / "wechat-ai-bot-v3" / "models" / EMBEDDING_MODEL_ID
)
#: 哈希替身自己的 model_id：故意与真模型不同，避免把「哈希向量」误写成 BGE 向量。
HASH_MODEL_ID = "hash-ngram-v1"

#: 判定「已就位的模型目录」需要的最小文件集（缺一个都不算就位，避免半拷贝目录冒充模型）。
_CONFIG_NAMES = ("config.json",)
_WEIGHT_NAMES = ("model.safetensors", "pytorch_model.bin", "model.safetensors.index.json")
_TOKENIZER_NAMES = ("tokenizer.json", "vocab.txt", "tokenizer_config.json")
#: 旁挂的修订号文件名（部署方可以手写一个进去）。
_REVISION_SIDECARS = ("REVISION", "revision.txt", "model_revision.txt")
#: 目录名尾部的短哈希（形如 `bge-small-zh-v1.5-1a2b3c4`）才当修订号用。
_DIR_HASH_RE = re.compile(r"(?:^|[-_.])([0-9a-f]{7,40})$")


@dataclass(frozen=True, slots=True)
class ModelRevision:
    """模型修订号及其来源。`known=False` 表示「没读到」，不是「修订号为空字符串」。"""

    revision: str
    source: str

    @property
    def known(self) -> bool:
        return bool(self.revision)


@dataclass(frozen=True, slots=True)
class EmbedderInfo:
    """向量化器自述与写入方需要的一致性字段（syncer 用它填 embeddings 与 index_meta）。"""

    kind: str
    model_id: str
    model_revision: str
    model_revision_known: bool
    dimension: int
    semantic: bool
    model_dir: str


# ── BLOB ↔ ndarray ──────────────────────────────────────


def pack_vector(vector: np.ndarray, *, dim: int | None = None) -> bytes:
    """把一维向量打成连续 little-endian float32 BLOB。

    NaN / Inf 一律拒绝：§6.4 要求异常向量不得进入在线排序，而它一旦落盘就有机会被读到。
    """
    arr = np.asarray(vector)
    if arr.ndim != 1:
        raise ValueError("pack_vector 只接受一维向量，收到 shape=" + str(arr.shape))
    # 先转 float32 再做有限性检查：float64 的巨值转 float32 会溢出成 inf，必须按落盘结果判定。
    arr = np.ascontiguousarray(arr, dtype="<f4")
    if dim is not None and arr.size != dim:
        raise ValueError("向量长度 " + str(arr.size) + " != 期望维度 " + str(dim))
    if not np.all(np.isfinite(arr)):
        raise ValueError("向量含 NaN/Inf，拒绝落盘（§6.4）")
    return arr.tobytes()


def unpack_vector(data: bytes, dim: int) -> np.ndarray:
    """把 BLOB 还原成 (dim,) 的 float32 数组（可写副本，不返回 read-only 视图）。"""
    if not isinstance(dim, int) or isinstance(dim, bool) or dim <= 0:
        raise ValueError("dim 必须是正整数，收到 " + repr(dim))
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("vector_data 必须是 bytes，收到 " + type(data).__name__)
    expected = dim * 4
    size = len(data)
    if size != expected:
        raise ValueError(
            "vector_data 长度 " + str(size) + " != dimension*4 (" + str(expected) + ")，dimension=" + str(dim)
        )
    return np.frombuffer(bytes(data), dtype="<f4").astype(np.float32, copy=True)


def _l2_normalize(matrix: np.ndarray) -> np.ndarray:
    """按行做 L2 归一化；全零行原样返回（除零会制造 NaN，比零向量更糟）。"""
    mat = np.asarray(matrix, dtype=np.float32)
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    norms = np.where(norms == 0.0, np.float32(1.0), norms)
    return (mat / norms).astype(np.float32, copy=False)


def is_model_dir(model_dir: str | Path) -> bool:
    """目录里 config + 权重 + tokenizer 三件齐了才算「模型就位」。"""
    root = Path(model_dir)
    if not root.is_dir():
        return False

    def _has(names: Sequence[str]) -> bool:
        return any((root / name).is_file() for name in names)

    return _has(_CONFIG_NAMES) and _has(_WEIGHT_NAMES) and _has(_TOKENIZER_NAMES)


def read_model_revision(model_dir: str | Path) -> ModelRevision:
    """读模型修订号：旁挂文件 > config.json 的提交字段 > 目录名尾部短哈希；都没有就 unknown。"""
    root = Path(model_dir)
    if not root.is_dir():
        return ModelRevision("", "unknown")
    for name in _REVISION_SIDECARS:
        candidate = root / name
        if candidate.is_file():
            text = candidate.read_text(encoding="utf-8", errors="replace").strip()
            first = text.splitlines()[0].strip() if text else ""
            if first:
                return ModelRevision(first, "sidecar:" + name)
    config = root / "config.json"
    if config.is_file():
        try:
            payload = json.loads(config.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            payload = {}
        if isinstance(payload, dict):
            for key in ("_commit_hash", "commit_hash", "model_revision", "revision"):
                value = payload.get(key)
                if isinstance(value, str) and value.strip():
                    return ModelRevision(value.strip(), "config:" + key)
    matched = _DIR_HASH_RE.search(root.name)
    if matched:
        return ModelRevision(matched.group(1), "dir_name")
    return ModelRevision("", "unknown")


# ── 真模型 ──────────────────────────────────────────────


class Embedder:
    """BGE 本地推理。构造只读元数据，torch / transformers 在首次嵌入时才 import。"""

    kind = "bge"
    semantic = True

    def __init__(
        self,
        model_dir: str | Path | None = None,
        *,
        batch_size: int = 16,
        max_length: int | None = None,
        device: str = "cpu",
    ) -> None:
        self.model_dir = Path(model_dir) if model_dir is not None else DEFAULT_MODEL_DIR
        self.model_id = EMBEDDING_MODEL_ID
        self.dimension = EMBEDDING_DIMENSION
        self.revision = read_model_revision(self.model_dir)
        self.truncated_batches = 0
        self._batch_size = max(1, int(batch_size))
        self._device = device
        self._max_length = max_length
        self._torch = None
        self._tokenizer = None
        self._model = None

    # ── 生命周期 ──

    def _ensure_loaded(self) -> None:
        """惰性加载。任何一步失败都要抛 RuntimeError 并说清「目录 + 原因」，不准吞。"""
        if self._model is not None:
            return
        if not self.model_dir.is_dir():
            raise RuntimeError(
                "embedding 模型目录不存在：" + str(self.model_dir)
                + "（本模块不下载模型；请确认该目录已随部署就位）"
            )
        if not is_model_dir(self.model_dir):
            raise RuntimeError(
                "embedding 模型目录不完整：" + str(self.model_dir)
                + "（需要 config.json + 权重 + tokenizer；半拷贝目录不能当模型用）"
            )
        # 本机装了 tensorflow，但它的 protobuf 与 transformers 4.48 不兼容：只要 transformers
        # 认为 TF 可用，AutoModel 就会连带 import 失败。本项目只用 torch、也不引入 TF 依赖，
        # 所以默认把 TF/Flax 关掉（用 setdefault，尊重使用者显式设置）。
        os.environ.setdefault("USE_TF", "0")
        os.environ.setdefault("USE_FLAX", "0")
        try:
            import torch
            from transformers import AutoModel, AutoTokenizer
        except Exception as exc:  # noqa: BLE001 - 依赖缺失要按「加载失败」上报，不吞成 ImportError
            raise RuntimeError(
                "无法导入 torch / transformers（模型目录 " + str(self.model_dir) + "）："
                + type(exc).__name__ + ": " + str(exc)
            ) from exc
        try:
            tokenizer = AutoTokenizer.from_pretrained(str(self.model_dir), local_files_only=True)
            model = AutoModel.from_pretrained(str(self.model_dir), local_files_only=True)
        except Exception as exc:  # noqa: BLE001 - 同上：带上下文重抛
            raise RuntimeError(
                "加载 embedding 模型失败：" + str(self.model_dir)
                + "；原因 " + type(exc).__name__ + ": " + str(exc)
            ) from exc
        model.eval()
        try:
            model.to(self._device)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                "把 embedding 模型搬到 device=" + self._device + " 失败：" + str(exc)
            ) from exc
        # §12.3：维度以真实模型输出为准，不只是配置常量；不一致就必须停下来，不能让向量长度漂移。
        hidden = int(getattr(model.config, "hidden_size", EMBEDDING_DIMENSION) or 0)
        if hidden != self.dimension:
            raise RuntimeError(
                "模型 hidden_size=" + str(hidden) + " 与索引维度常量 " + str(self.dimension)
                + " 不一致：" + str(self.model_dir)
                + "；这会让 embeddings.dimension 与 vector_data 长度脱钩，必须先定重建策略"
            )
        if self._max_length is None:
            positions = int(getattr(model.config, "max_position_embeddings", 512) or 512)
            # 留 2 个位置给 [CLS]/[SEP]：这是模型硬限制，不是我们加的预算。
            self._max_length = max(16, positions - 2)
        self._torch = torch
        self._tokenizer = tokenizer
        self._model = model

    def info(self) -> EmbedderInfo:
        return EmbedderInfo(
            kind=self.kind,
            model_id=self.model_id,
            model_revision=self.revision.revision,
            model_revision_known=self.revision.known,
            dimension=self.dimension,
            semantic=self.semantic,
            model_dir=str(self.model_dir),
        )

    # ── 推理 ──

    def embed_texts(self, texts: Iterable[str], *, batch_size: int | None = None) -> np.ndarray:
        """批量嵌入，返回 (n, 512) float32，每行已 L2 归一化。空输入不触发模型加载。"""
        if isinstance(texts, str):
            raise TypeError("embed_texts 接收 str 序列；单个字符串请用 embed_query")
        items = list(texts)
        for index, item in enumerate(items):
            if not isinstance(item, str):
                raise TypeError("第 " + str(index) + " 条不是 str，收到 " + type(item).__name__)
        if not items:
            return np.zeros((0, self.dimension), dtype=np.float32)
        self._ensure_loaded()
        torch = self._torch
        tokenizer = self._tokenizer
        model = self._model
        step = max(1, int(batch_size if batch_size is not None else self._batch_size))
        out = np.empty((len(items), self.dimension), dtype=np.float32)
        for start in range(0, len(items), step):
            chunk = items[start:start + step]
            encoded = tokenizer(
                chunk,
                padding=True,
                truncation=True,
                max_length=self._max_length,
                return_tensors="pt",
            )
            moved = {key: value.to(self._device) for key, value in encoded.items()}
            with torch.no_grad():
                hidden = model(**moved).last_hidden_state
                mask = moved["attention_mask"].unsqueeze(-1).to(hidden.dtype)
                pooled = (hidden * mask).sum(dim=1) / mask.sum(dim=1).clamp(min=1e-6)
            batch_out = pooled.detach().to("cpu").numpy().astype(np.float32, copy=False)
            if batch_out.shape[1] != self.dimension:
                raise RuntimeError(
                    "模型实际输出维度 " + str(batch_out.shape[1]) + " != " + str(self.dimension)
                )
            out[start:start + len(chunk)] = batch_out
            # token 数触顶就记一笔：宁可报告「有批次被截断」，也不做无声裁剪。
            if int(encoded["input_ids"].shape[1]) >= int(self._max_length):
                self.truncated_batches += 1
        return _l2_normalize(out)

    def embed_query(self, text: str) -> np.ndarray:
        """单条查询向量 (512,)。

        刻意不加 BGE 的 query 指令前缀：索引端是纯段落，查询端若额外加指令，
        同一句话会得到两个向量，命中率会静默下降且很难查。
        """
        if not isinstance(text, str):
            raise TypeError("embed_query 只接受 str，收到 " + type(text).__name__)
        return self.embed_texts([text])[0]


# ── 离线替身 ────────────────────────────────────────────


class HashEmbedder:
    """字符 n-gram 哈希投影替身（**不是语义向量**）。

    只用于两件事：单测不必加载 95MB 模型；真模型缺失时证明「切片 → 向量 → 落盘」链路是通的。
    它没有语义：同义不同字（「第三章」vs「第 3 章」）几乎不可能相近，所以**不得**写进正式
    embeddings（model_id 故意与 EMBEDDING_MODEL_ID 不同，semantic=False 供写入方拒绝）。
    """

    kind = "hash"
    semantic = False
    model_id = HASH_MODEL_ID

    def __init__(
        self,
        *,
        dimension: int = EMBEDDING_DIMENSION,
        ngram_sizes: Sequence[int] = (1, 2, 3),
        batch_size: int = 64,
    ) -> None:
        self._dimension = int(dimension)
        self._ngram_sizes = tuple(int(n) for n in ngram_sizes if int(n) > 0)
        if not self._ngram_sizes:
            raise ValueError("ngram_sizes 至少要有一个正整数")
        self._batch_size = max(1, int(batch_size))
        self.revision = ModelRevision("", "unknown")

    @property
    def dimension(self) -> int:
        return self._dimension

    def info(self) -> EmbedderInfo:
        return EmbedderInfo(
            kind=self.kind,
            model_id=self.model_id,
            model_revision="",
            model_revision_known=False,
            dimension=self.dimension,
            semantic=False,
            model_dir="",
        )

    def embed_texts(self, texts: Iterable[str], *, batch_size: int | None = None) -> np.ndarray:
        """batch_size 只为与真模型同接口而接受：哈希投影没有批处理成本，逐条算即可。"""
        if isinstance(texts, str):
            raise TypeError("embed_texts 接收 str 序列；单个字符串请用 embed_query")
        items = list(texts)
        for index, item in enumerate(items):
            if not isinstance(item, str):
                raise TypeError("第 " + str(index) + " 条不是 str，收到 " + type(item).__name__)
        if not items:
            return np.zeros((0, self.dimension), dtype=np.float32)
        out = np.empty((len(items), self.dimension), dtype=np.float32)
        for index, item in enumerate(items):
            out[index] = self._one(item)
        return out

    def embed_query(self, text: str) -> np.ndarray:
        if not isinstance(text, str):
            raise TypeError("embed_query 只接受 str，收到 " + type(text).__name__)
        return self._one(text)

    def _one(self, text: str) -> np.ndarray:
        vec = np.zeros(self.dimension, dtype=np.float32)
        grams: list[str] = []
        for size in self._ngram_sizes:
            if size == 1:
                grams.extend(text)
            else:
                grams.extend(text[i:i + size] for i in range(len(text) - size + 1))
        if not grams:
            # 空串 / 比最短 n-gram 还短：给一个固定的非零向量，保住「范数=1」这个不变量。
            grams = [""]
        for gram in grams:
            # blake2b 而不是内置 hash()：内置 hash 每个进程都加盐，跨进程结果会变。
            digest = hashlib.blake2b(gram.encode("utf-8"), digest_size=16).digest()
            slot = int.from_bytes(digest[:4], "little") % self.dimension
            sign = np.float32(1.0) if digest[4] & 1 else np.float32(-1.0)
            vec[slot] += sign
        norm = float(np.linalg.norm(vec))
        if norm > 0.0:
            vec /= np.float32(norm)
        return vec


# ── 工厂 ────────────────────────────────────────────────


def load_embedder(
    model_dir: str | Path | None = None,
    *,
    allow_fallback: bool = False,
    batch_size: int = 16,
    device: str = "cpu",
) -> Embedder | HashEmbedder:
    """优先真模型；只有「目录不可用 **且** 明确允许降级」才给 HashEmbedder。

    默认不允许降级：索引里混进哈希向量比索引建不起来更难查（召回会静默变差）。
    """
    path = Path(model_dir) if model_dir is not None else DEFAULT_MODEL_DIR
    if is_model_dir(path):
        return Embedder(path, batch_size=batch_size, device=device)
    if allow_fallback:
        return HashEmbedder()
    raise RuntimeError(
        "找不到可用的 embedding 模型目录：" + str(path)
        + "（需要 config.json + 权重 + tokenizer；本模块不下载模型）"
        "。若只想跑通链路，用 load_embedder(allow_fallback=True) 拿 HashEmbedder"
        " —— 它是字符哈希向量，不是语义向量，不得写入正式 embeddings"
    )

