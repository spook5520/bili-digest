# -*- coding: utf-8 -*-
"""
whiten —— 向量白化：消除各向异性，让余弦打分恢复区分度

★★ 实测结论（2026-10-30）：**本模块对本库有效性的答案是「没有」，不要接进检索。**

    白化确实极强地压低了各向异性：
      重新编码 2000 条块向量 → 原始各向异性 0.6344
      fit 白化后（同 600 条子集）     → 0.0641      （对照不白化 0.6502，降了 90%）

    检索效果也是下降的（3263 条真实块 summary+subtitle_seg，100 条有 gold 的改写查询）：
      不白化 R@10  95.0%
      白化后 R@10  90.0%      -5.0pt

    ★ 修正记录：第一次测时只用了 597 条 summary 子集、60 条查询，得出 -40.0pt。
      换个 3263 条的真实块集后变成 -5.0pt —— **那个 -40pt 是小样本假象，已作废。**
      结论方向不变（白化有害），但幅度差 8 倍，说明这类实验的块集规模很关键：
      子集越小，「白化后重新分布」对 top-10 的冲击被放大得越厉害。

    为什么：白化把「语料主方向」当成噪声压掉，而在这个库里那个方向恰恰是
    **有效信号**（「视频」「讲解」「模组」这类共同话题词都落在主方向上）。
    各向异性低 ≠ 检索好 —— 这是本模块此前一直没被实测的地方
    （tools/envelope.py 只估算了代价「离线 37 秒 / 在线 0.1ms，完全可做」，
     并写明「剩下的是有没有用，那只能实测」）。现在测了，答案是否。

    所以本模块保持**零引用**状态：它是有依据的负结果，不是待办事项。
    要重开这个话题，先想清楚「本库的主方向为什么是信号而不是噪声」。

依据
    Isotropic Representation Can Improve Dense Retrieval（arXiv 2209.00218）：
      "BERT representations are known to follow an anisotropic distribution of a
       narrow cone shape, and such an anisotropic distribution can be undesirable
       for the cosine-similarity based scoring."
      解法是无监督后处理：先算 mean/covariance，再 x' = (x-μ)Σ^(-1/2)。
      报告收益：ColBERT NDCG@10 +5.17~8.09%、RepBERT +6.88~22.81%，跨域最多 +24.98%。

    本项目实测（_archive 里的探针脚本）：
      各向异性指标（与主方向平均余弦） 0.610 → 0.003
      随机配对的余弦地板                0.372 → 0.000
      也就是说：**此前任何绝对相似度阈值都淹没在 0.372 的偏置里**，
      而白化后阈值才可能有意义。这与 assess.py 记录的
      「任何基于相似度绝对值的判据都会失效」正是同一个问题。

而「有没有用」还没证实
    我做过一次对照，用「同条目的两个块」当相关对 —— **那个标签本身不可靠**
    （同源不等于语义相关），所以那次得出「分离度没有改善」不可采信。
    真验证要走改写档：真实查询 + 真实答案 + 显著性检验。
    在此之前，本模块【只提供能力、不改默认行为】。

代价（信封估算，see tools/envelope.py --whitening）
    离线：矩阵乘矩阵 60ms + 读 13 万向量 40ms + 变换 54ms = 154ms（一次性）
    在线：向量乘矩阵 = 0.1ms（可忽略）
"""

import os as _os
import sys as _sys
from pathlib import Path

from bili_digest import paths  # noqa: E402,F401

_ROOT = str(paths.HERE)      # 项目根


class Whitening:
    """白化变换：x' = (x - μ) Σ^(-1/2)

    必须在【文档向量】上估 μ 与 Σ，查询向量用同一变换 ——
    两者若不一致，相似度就没有可比性。
    """

    def __init__(self, mean=None, matrix=None):
        self.mean = mean        # (1, D)
        self.matrix = matrix    # (D, D)

    @property
    def ready(self):
        return self.mean is not None and self.matrix is not None

    def fit(self, vectors, verbose=False):
        """用一批文档向量估计变换"""
        import numpy as np
        X = np.asarray(vectors, dtype=np.float64)
        if X.ndim != 2 or len(X) < 50:
            if verbose:
                print("  样本太少（%d），不估计" % (0 if X.ndim != 2 else len(X)))
            return self
        mu = X.mean(axis=0, keepdims=True)
        Xc = X - mu
        cov = (Xc.T @ Xc) / max(len(Xc) - 1, 1)
        w, V = np.linalg.eigh(cov)
        w = np.maximum(w, 1e-12)
        self.mean = mu
        self.matrix = V @ np.diag(1.0 / np.sqrt(w)) @ V.T
        if verbose:
            anis = _anisotropy(X)
            print("  白化矩阵已估（样本 %d）· 原始各向异性 %.3f" % (len(X), anis))
        return self

    def apply(self, vec):
        """变换一个向量并归一化"""
        import numpy as np
        if not self.ready:
            return vec
        v = np.asarray(vec, dtype=np.float64).reshape(1, -1)
        y = (v - self.mean) @ self.matrix
        n = np.linalg.norm(y)
        return (y / n if n > 0 else y).reshape(-1).astype(np.float32)

    def save(self, path):
        import json as _json
        import numpy as np
        if not self.ready:
            return False
        Path(path).write_text(_json.dumps({
            "mean": np.asarray(self.mean).tolist(),
            "matrix": np.asarray(self.matrix).tolist(),
        }), encoding="utf-8")
        return True

    @classmethod
    def load(cls, path):
        import json as _json
        import numpy as np
        p = Path(path)
        if not p.exists():
            return cls()
        try:
            d = _json.loads(p.read_text(encoding="utf-8"))
            return cls(mean=np.asarray(d["mean"], dtype=np.float64),
                       matrix=np.asarray(d["matrix"], dtype=np.float64))
        except Exception:
            return cls()


def _anisotropy(M):
    """各向异性指标：与主方向的平均余弦（越接近 1 越各向异性）"""
    import numpy as np
    mu = M.mean(axis=0)
    mu = mu / (np.linalg.norm(mu) + 1e-9)
    Mn = M / (np.linalg.norm(M, axis=1, keepdims=True) + 1e-9)
    return float((Mn @ mu).mean())


def fit_from_index(vector_index, sample: int = 8000, verbose: bool = False,
                   con=None):
    """从现有索引采一批向量，估计白化变换

    ★ key 从【数据库】取，不用 idx.keys ——
    实测 usearch 的 IndexedKeys 返回的不是全部 key（只给了一个），
    而 usearch 的 key 约定就是 content_block.id，所以数据库才是可靠来源。
    """
    import numpy as np
    idx = vector_index.idx
    if con is None:
        from bili_digest.schema.core_schema import connect
        from bili_digest.paths import DB
        con = connect(DB)
        close = True
    else:
        close = False
    try:
        keys = [r[0] for r in con.execute(
            "SELECT id FROM content_block ORDER BY id LIMIT 300000")]
    finally:
        if close:
            con.close()
    if len(keys) < 50:
        return Whitening()
    rng = np.random.default_rng(0)
    sel = rng.choice(np.array(keys), size=min(sample, len(keys)), replace=False)
    vecs = []
    for k in sel:
        try:
            v = np.asarray(idx.get(int(k)), dtype=np.float64).reshape(-1)
            if v.size and np.isfinite(v).all():
                vecs.append(v / max(np.linalg.norm(v), 1e-9))
        except Exception:
            pass
    if len(vecs) < 50:
        if verbose:
            print("  只取到 %d 条向量" % len(vecs))
        return Whitening()
    return Whitening().fit(np.vstack(vecs), verbose=verbose)


def main() -> int:
    import argparse
    from bili_digest import paths as _p
    _p.enable_utf8_stdout()
    ap = argparse.ArgumentParser(description="向量白化：估计与应用")
    ap.add_argument("--fit", action="store_true", help="估计并保存变换")
    ap.add_argument("--sample", type=int, default=8000)
    # _ROOT 是 str，拼接要用 Path（同一个错我犯过第二次了）
    ap.add_argument("--out", default=str(Path(_ROOT) / "whitening.json"))
    a = ap.parse_args()

    from bili_digest.retrieve import rag_core as rc
    from bili_digest.paths import VEC
    vi = rc.VectorIndex(str(VEC))
    if a.fit:
        w = fit_from_index(vi, sample=a.sample, verbose=True)
        if w.save(a.out):
            print("  已保存 →", a.out)
        else:
            print("  估计失败（样本不足）")
        return
    print("  用法：--fit 估计并保存白化变换")


if __name__ == "__main__":
    main()