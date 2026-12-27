"""tests.search · Embedder / 向量打包测试（母文档 §6.4 / §12.2 / §12.3）。

默认不加载 torch（只有 test_real_model_embedding 会真跑，且目录不存在就跳过）。
可直接运行：python tests/search/test_embedder.py
"""
from __future__ import annotations

import shutil
import struct
import sys
import tempfile
import traceback
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir  # noqa: E402
from wxbot_studio.search import embedder as E  # noqa: E402

#: 本文件 import 完成时 torch 是否已被加载：用来钉死「import 模块不得拖进重依赖」。
_TORCH_AT_IMPORT = "torch" in sys.modules


class SkipTest(Exception):
    """条件跳过（pytest.skip 的等价物，本仓库测试是裸脚本）。"""


def _tmpdir(name: str) -> Path:
    root = scratch_dir(prefix="wxbot-embed-") / name
    root.mkdir(parents=True, exist_ok=True)
    return root


def test_constants_match_schema():
    """维度常量必须与 embeddings 表 CHECK (length = dimension*4) 对得上。"""
    assert E.EMBEDDING_MODEL_ID == "bge-small-zh-v1.5"
    assert E.EMBEDDING_DIMENSION == 512
    assert E.EMBEDDING_DIMENSION * 4 == 2048


def test_pack_unpack_roundtrip():
    vec = np.arange(E.EMBEDDING_DIMENSION, dtype=np.float32) / 512.0
    blob = E.pack_vector(vec)
    assert isinstance(blob, bytes)
    assert len(blob) == 2048
    back = E.unpack_vector(blob, E.EMBEDDING_DIMENSION)
    assert back.shape == (512,) and back.dtype == np.float32
    assert np.array_equal(back, vec)
    # 返回可写副本：frombuffer 的只读视图会让下游在归一化时就地写入时报错。
    back[0] = 99.0
    assert back[0] == 99.0


def test_pack_is_little_endian_float32():
    blob = E.pack_vector(np.array([1.5, -2.25], dtype=np.float32))
    assert blob[:4] == struct.pack("<f", 1.5)
    assert blob[4:] == struct.pack("<f", -2.25)
    assert E.unpack_vector(blob, 2).tolist() == [1.5, -2.25]


def test_pack_rejects_bad_vectors():
    nan_vec = np.zeros(E.EMBEDDING_DIMENSION, dtype=np.float32)
    nan_vec[3] = np.nan
    for bad, label in ((nan_vec, "NaN"), (np.full(512, np.inf, dtype=np.float32), "Inf")):
        try:
            E.pack_vector(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(label + " 向量必须拒绝落盘（§6.4）")
    try:
        E.pack_vector(np.zeros((2, 512), dtype=np.float32))
    except ValueError:
        pass
    else:
        raise AssertionError("二维输入必须被拒绝，不能悄悄展平")
    try:
        E.pack_vector(np.zeros(511, dtype=np.float32), dim=512)
    except ValueError:
        pass
    else:
        raise AssertionError("与 dim 不符的长度必须被拒绝")


def test_unpack_rejects_length_mismatch():
    blob = E.pack_vector(np.zeros(512, dtype=np.float32))
    try:
        E.unpack_vector(blob[:-4], 512)
    except ValueError as exc:
        assert "2044" in str(exc) and "2048" in str(exc), str(exc)
    else:
        raise AssertionError("长度不符必须抛 ValueError")
    try:
        E.unpack_vector(blob, 0)
    except ValueError:
        pass
    else:
        raise AssertionError("dim<=0 必须被拒绝")
    try:
        E.unpack_vector("not-bytes", 512)  # type: ignore[arg-type]
    except TypeError:
        pass
    else:
        raise AssertionError("非 bytes 必须抛 TypeError")


def test_hash_embedder_shape_and_norm():
    h = E.HashEmbedder()
    mat = h.embed_texts(["第三章讲了什么", "小红今天没来", ""])
    assert mat.shape == (3, E.EMBEDDING_DIMENSION)
    assert mat.dtype == np.float32
    norms = np.linalg.norm(mat, axis=1)
    assert np.allclose(norms, 1.0, atol=1e-5), norms
    # 空串也要给出单位向量：否则下游归一化会产出 NaN。
    assert norms[2] > 0.0
    single = h.embed_query("第三章讲了什么")
    assert single.shape == (512,) and single.dtype == np.float32
    assert np.allclose(single, mat[0])


def test_hash_embedder_deterministic_and_distinct():
    same_a = E.HashEmbedder().embed_texts(["第三章讲了什么"])[0]
    same_b = E.HashEmbedder().embed_texts(["第三章讲了什么"])[0]
    # 跨实例一致：用 blake2b 而不是内置 hash()（后者每进程加盐）。
    assert np.array_equal(same_a, same_b)
    other = E.HashEmbedder().embed_texts(["第三章讲了什么"])[0]
    assert np.array_equal(same_a, other)
    diff = E.HashEmbedder().embed_texts(["第四章讲了什么"])[0]
    assert not np.array_equal(same_a, diff)
    assert float(same_a @ diff) < 0.999


def test_hash_embedder_empty_batch():
    h = E.HashEmbedder()
    empty = h.embed_texts([])
    assert empty.shape == (0, 512) and empty.dtype == np.float32
    try:
        h.embed_texts("单条字符串")  # type: ignore[arg-type]
    except TypeError:
        pass
    else:
        raise AssertionError("误传 str 必须被拒绝，否则会被逐字拆成 n 条")


def test_hash_embedder_is_not_semantic():
    """替身不得冒充真模型：model_id 与语义标记都要能拦住误写入。"""
    info = E.HashEmbedder().info()
    assert info.model_id == E.HASH_MODEL_ID
    assert info.model_id != E.EMBEDDING_MODEL_ID
    assert info.semantic is False
    assert info.dimension == 512
    assert info.model_revision == "" and info.model_revision_known is False
    assert E.Embedder().info().semantic is True


def test_hash_vector_packs_to_2048_bytes():
    vec = E.HashEmbedder().embed_query("第三章讲了什么")
    blob = E.pack_vector(vec, dim=E.EMBEDDING_DIMENSION)
    assert len(blob) == 2048
    assert np.array_equal(E.unpack_vector(blob, 512), vec)


def test_load_embedder_missing_dir_raises_with_path():
    missing = Path(tempfile.gettempdir()) / "wxbot-no-such-model-dir-9f3a"
    missing = missing.resolve()
    assert not missing.exists()
    try:
        E.load_embedder(missing)
    except RuntimeError as exc:
        message = str(exc)
        assert str(missing) in message, message
        assert "HashEmbedder" in message, message
    else:
        raise AssertionError("目录不存在且未允许降级时必须抛 RuntimeError")
    # 半拷贝目录（缺权重）同样不能当模型用。
    half = _tmpdir("half-model")
    try:
        (half / "config.json").write_text("{}", encoding="utf-8")
        try:
            E.load_embedder(half)
        except RuntimeError as exc:
            assert str(half) in str(exc), str(exc)
        else:
            raise AssertionError("缺权重的目录必须抛 RuntimeError")
    finally:
        shutil.rmtree(half.parent, ignore_errors=True)


def test_load_embedder_fallback_only_when_allowed():
    missing = (Path(tempfile.gettempdir()) / "wxbot-no-such-model-dir-9f3a").resolve()
    fallback = E.load_embedder(missing, allow_fallback=True)
    assert isinstance(fallback, E.HashEmbedder)
    assert fallback.embed_query("你好").shape == (512,)


def test_load_embedder_prefers_real_model_without_loading_torch():
    if not E.is_model_dir(E.DEFAULT_MODEL_DIR):
        raise SkipTest("real model dir missing: " + str(E.DEFAULT_MODEL_DIR))
    emb = E.load_embedder()
    assert isinstance(emb, E.Embedder)
    assert emb.info().model_dir == str(E.DEFAULT_MODEL_DIR)
    # 构造与 info() 都不该拖进 torch：只有真正 embed 时才 import。
    assert _TORCH_AT_IMPORT is False, "本测试文件 import 时不应加载 torch"


def test_embedder_reports_missing_dir_before_loading_torch():
    missing = (Path(tempfile.gettempdir()) / "wxbot-no-such-model-dir-9f3a").resolve()
    emb = E.Embedder(missing)
    try:
        emb.embed_query("你好")
    except RuntimeError as exc:
        assert str(missing) in str(exc), str(exc)
        assert "模型目录不存在" in str(exc), str(exc)
    else:
        raise AssertionError("模型目录不存在时必须抛 RuntimeError")


def test_embed_texts_empty_returns_zero_rows_without_model():
    missing = (Path(tempfile.gettempdir()) / "wxbot-no-such-model-dir-9f3a").resolve()
    emb = E.Embedder(missing)
    rows = emb.embed_texts([])
    assert rows.shape == (0, 512) and rows.dtype == np.float32
    try:
        emb.embed_texts(["ok", 3])  # type: ignore[list-item]
    except TypeError:
        pass
    else:
        raise AssertionError("非 str 元素必须被拒绝")


def test_read_model_revision_sources():
    # 1) 什么都没写 -> 空串 + unknown（不得编造修订号）
    bare = _tmpdir("bare-model")
    try:
        (bare / "config.json").write_text("{}", encoding="utf-8")
        rev = E.read_model_revision(bare)
        assert rev.revision == "" and rev.source == "unknown" and rev.known is False
    finally:
        shutil.rmtree(bare.parent, ignore_errors=True)
    # 2) config.json 里的 _commit_hash
    cfg = _tmpdir("cfg-model")
    try:
        (cfg / "config.json").write_text('{"_commit_hash": "deadbeefcafe"}', encoding="utf-8")
        rev = E.read_model_revision(cfg)
        assert rev.revision == "deadbeefcafe" and rev.source == "config:_commit_hash"
        assert rev.known is True
    finally:
        shutil.rmtree(cfg.parent, ignore_errors=True)
    # 3) 旁挂文件优先于 config
    side = _tmpdir("side-model")
    try:
        (side / "config.json").write_text('{"_commit_hash": "fromconfig"}', encoding="utf-8")
        (side / "REVISION").write_text("deployed-rev-42\n", encoding="utf-8")
        rev = E.read_model_revision(side)
        assert rev.revision == "deployed-rev-42" and rev.source == "sidecar:REVISION"
    finally:
        shutil.rmtree(side.parent, ignore_errors=True)
    # 4) 目录名尾部短哈希
    hashed = _tmpdir("bge-small-zh-v1.5-1a2b3c4d")
    try:
        rev = E.read_model_revision(hashed)
        assert rev.revision == "1a2b3c4d" and rev.source == "dir_name"
    finally:
        shutil.rmtree(hashed.parent, ignore_errors=True)
    # 5) 目录不存在
    rev = E.read_model_revision(Path(tempfile.gettempdir()) / "wxbot-nope-rev")
    assert rev.revision == "" and rev.known is False


def test_is_model_dir_rejects_incomplete_dirs():
    bare = _tmpdir("incomplete")
    try:
        assert E.is_model_dir(bare) is False
        (bare / "config.json").write_text("{}", encoding="utf-8")
        assert E.is_model_dir(bare) is False
        (bare / "model.safetensors").write_bytes(b"")
        (bare / "vocab.txt").write_text("", encoding="utf-8")
        assert E.is_model_dir(bare) is True
    finally:
        shutil.rmtree(bare.parent, ignore_errors=True)


def test_real_model_embedding():
    """真跑一次 BGE：目录不存在就跳过（绝不下载模型）。"""
    if not E.is_model_dir(E.DEFAULT_MODEL_DIR):
        raise SkipTest("real model dir missing: " + str(E.DEFAULT_MODEL_DIR))
    emb = E.load_embedder()
    texts = ["第三章讲了什么", "第三章讲了哪些内容", "今天天气不错香蕉苹果"]
    mat = emb.embed_texts(texts)
    assert mat.shape == (3, E.EMBEDDING_DIMENSION), mat.shape
    assert mat.dtype == np.float32
    assert np.allclose(np.linalg.norm(mat, axis=1), 1.0, atol=1e-4)
    # 同一模型内比相对关系，不设绝对阈值：近义句的余弦必须高于无关句。
    assert float(mat[0] @ mat[1]) > float(mat[0] @ mat[2])
    vec = emb.embed_query("第三章讲了什么")
    blob = E.pack_vector(vec, dim=E.EMBEDDING_DIMENSION)
    assert len(blob) == 2048
    assert np.array_equal(E.unpack_vector(blob, E.EMBEDDING_DIMENSION), vec)
    info = emb.info()
    assert info.model_id == E.EMBEDDING_MODEL_ID and info.dimension == 512
    assert info.semantic is True
    assert info.model_revision_known == bool(info.model_revision)


def main() -> int:
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass
    tests = [(n, o) for n, o in sorted(globals().items()) if n.startswith("test_") and callable(o)]
    passed = failed = skipped = 0
    for name, fn in tests:
        try:
            fn()
            passed += 1
            print("PASS " + name)
        except SkipTest as exc:
            skipped += 1
            print("SKIP " + name + " (" + str(exc) + ")")
        except Exception:
            failed += 1
            print("FAIL " + name)
            traceback.print_exc()
    print("")
    if skipped:
        print(str(skipped) + " skipped")
    print(str(passed) + " passed, " + str(failed) + " failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
