"""Train EffectGraphLockKeyModel v2 on real open-source C repos and benchmark ZERO-SHOT on unseen repos.

Controlled 3-arm ablation on identical data, seed, parameter count (~3.1M), and real KMC GCC 2.7.2 grading:
  1. `raw_bits_only`:           Raw 32-bit cur/tgt/xor bits only (no effect graph, no -g J, no CTypeDB, no cross-rel).
  2. `effect_graph_only`:       Probe-discovered Effect-Graph + DAG + frame-spill separation (no -g J, no CTypeDB).
  3. `effect_graph_grounded_v2`: Full Unified Effect-Graph + blind `-g` `J_SA` bipartite bias +
                                 draft var<->reg Jaccard + `CTypeDB` struct-field byte offsets +
                                 active multi-sibling `CrossRelationalHead`.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import random
import sys
import tempfile
import time
from typing import Sequence

import torch
import torch.nn.functional as F

REPO_ROOT = Path(__file__).resolve().parents[2]
_RELJ_DIR = REPO_ROOT / "eval" / "results" / "relj-scratch-20261204"
for _p in (REPO_ROOT, _RELJ_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import relj_tok as RT  # type: ignore  # noqa: E402
from tools.raw_binary_units import compile_and_extract_unit  # noqa: E402
from eval.bitfish.effect_graph import ProbeBitDecoder, build_effect_graph_diff  # noqa: E402
from eval.bitfish.realc_permuter import RealCSample, harvest_realc_dataset  # noqa: E402
from eval.bitfish.effect_model import (  # noqa: E402
    MAX_C_TOKS,
    EffectGraphLockKeyModel,
    collate_realc_batch,
    featurize_effect_graph,
    featurize_realc_draft_and_cands,
)

OUT_DIR = REPO_ROOT / ".cache" / "bitfish-realc-v2-20261215"
OUT_DIR.mkdir(parents=True, exist_ok=True)


def featurize_dataset(
    samples: Sequence[RealCSample],
    decoder: ProbeBitDecoder,
    use_effect_graph: bool,
    use_grounding: bool,
    d_map: dict[str, int],
    b_map: dict[str, int],
    t_map: dict[str, int],
) -> list[dict]:
    out: list[dict] = []
    for s in samples:
        dtoks = RT.lex_c(s.draft_src)
        if s.site_idx >= MAX_C_TOKS or s.site_idx >= len(dtoks):
            continue
        eg = build_effect_graph_diff(s.draft_words, s.draft_relocs, s.target_words, s.target_relocs, decoder=decoder)
        ef = featurize_effect_graph(eg, use_effect_graph=use_effect_graph)
        dc = featurize_realc_draft_and_cands(
            s.draft_src,
            dtoks,
            eg,
            s.candidates,
            draft_words=s.draft_words,
            draft_line_to_asm=s.draft_line_to_asm,
            field_offsets=s.field_offsets,
            field_sizes=s.field_sizes,
            use_effect_graph=use_effect_graph,
            use_grounding=use_grounding,
        )
        cand_tgt = s.candidates.index(s.target_tok) if s.target_tok in s.candidates else -1
        row = {
            **ef,
            **dc,
            "site_target": s.site_idx,
            "cand_target": cand_tgt,
            "draft_gid": d_map.setdefault(s.group_draft_key, len(d_map)),
            "bit_gid": b_map.setdefault(s.group_bit_key, len(b_map)),
            "tok_gid": t_map.setdefault(s.target_tok, len(t_map)),
            "sample": s,
        }
        out.append(row)
    return out


def build_sibling_batches(items: list[dict], batch_size: int, rng: random.Random) -> list[list[dict]]:
    """Keep multi-sibling families together so CrossRelationalHead gets active push & pull pairs."""
    by_fam: dict[str, list[dict]] = defaultdict(list)
    for x in items:
        by_fam[x["sample"].family_key].append(x)
    fams = list(by_fam.values())
    rng.shuffle(fams)
    batches: list[list[dict]] = []
    cur: list[dict] = []
    for fam in fams:
        rng.shuffle(fam)
        for item in fam:
            cur.append(item)
            if len(cur) >= batch_size:
                batches.append(cur)
                cur = []
    if cur:
        batches.append(cur)
    return batches


def train_model(
    train_items: list[dict],
    device: torch.device,
    use_cross_rel: bool,
    epochs: int = 20,
    batch_size: int = 48,
    seed: int = 20261215,
) -> tuple[EffectGraphLockKeyModel, dict[str, float]]:
    torch.manual_seed(seed)
    rng = random.Random(seed)
    model = EffectGraphLockKeyModel(d_model=192, n_heads=6, dropout=0.08).to(device)
    opt = torch.optim.AdamW(model.parameters(), lr=7e-4, weight_decay=1e-2)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=epochs, eta_min=7e-5)

    usable = [x for x in train_items if x["cand_target"] >= 0]
    t0 = time.time()
    last = {}
    for ep in range(epochs):
        model.train()
        batches = build_sibling_batches(usable, batch_size, rng)
        tot_site = tot_cand = tot_cr = 0.0
        site_ok = cand_ok = n_tot = 0
        for chunk in batches:
            b = collate_realc_batch(chunk, device)
            enc = model.encode(b)
            site_loss = F.cross_entropy(enc["site_logits"], b["site_target"])
            cand_logits, z_edit = model.score_candidates(enc, b, b["site_target"])
            cand_loss = F.cross_entropy(cand_logits, b["cand_target"])
            if use_cross_rel:
                cr_loss, _ = model.cross_rel.forward_loss(
                    z_edit, enc["z_eff"], enc["z_draft"],
                    b["draft_gids"], b["bit_gids"], b["tok_gids"],
                )
                loss = site_loss + cand_loss + 0.25 * cr_loss
            else:
                cr_loss = cand_loss * 0.0
                loss = site_loss + cand_loss

            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()

            site_ok += int((enc["site_logits"].argmax(dim=-1) == b["site_target"]).sum().item())
            cand_ok += int((cand_logits.argmax(dim=-1) == b["cand_target"]).sum().item())
            n_tot += len(chunk)
            tot_site += float(site_loss.detach()) * len(chunk)
            tot_cand += float(cand_loss.detach()) * len(chunk)
            tot_cr += float(cr_loss.detach()) * len(chunk)
        sched.step()
        last = {
            "site_loss": round(tot_site / max(1, n_tot), 4),
            "cand_loss": round(tot_cand / max(1, n_tot), 4),
            "cr_loss": round(tot_cr / max(1, n_tot), 4),
            "train_site_acc": round(100.0 * site_ok / max(1, n_tot), 2),
            "train_cand_acc": round(100.0 * cand_ok / max(1, n_tot), 2),
            "train_seconds": round(time.time() - t0, 2),
        }
    return model, last


@torch.no_grad()
def evaluate_zero_shot_gcc(
    model: EffectGraphLockKeyModel,
    val_items: list[dict],
    device: torch.device,
    top_sites: int = 4,
    top_cands_per_site: int = 4,
    max_workers: int = 10,
) -> dict:
    model.eval()
    sup_stats = Counter()
    site_stats = Counter()
    proposals_by_item: list[list[tuple[int, str, str]]] = []

    for start in range(0, len(val_items), 32):
        chunk = val_items[start:start + 32]
        b = collate_realc_batch(chunk, device)
        enc = model.encode(b)

        sup_logits, _ = model.score_candidates(enc, b, b["site_target"])
        sup_logp = F.log_softmax(sup_logits, dim=-1)
        site_logp = F.log_softmax(enc["site_logits"], dim=-1)

        for bi, item in enumerate(chunk):
            s: RealCSample = item["sample"]
            n_c = len(s.candidates)
            sup_stats["n"] += 1
            site_stats["n"] += 1

            s_top = site_logp[bi].topk(min(top_sites, site_logp.size(1))).indices.tolist()
            if s_top[0] == s.site_idx:
                site_stats["k1"] += 1
            if s.site_idx in s_top[:4]:
                site_stats["k4"] += 1

            if item["cand_target"] >= 0:
                c_top = sup_logp[bi, :n_c].topk(min(4, n_c)).indices.tolist()
                if c_top[0] == item["cand_target"]:
                    sup_stats["k1"] += 1
                if item["cand_target"] in c_top:
                    sup_stats["k4"] += 1

            dtoks = RT.lex_c(s.draft_src)
            scored_edits: list[tuple[float, int, str]] = []
            for sp in s_top[:top_sites]:
                if sp >= len(dtoks):
                    continue
                sp_lp = float(site_logp[bi, sp].item())
                one_enc = {k: (v[bi:bi + 1] if isinstance(v, torch.Tensor) else v) for k, v in enc.items()}
                one_b = {k: (v[bi:bi + 1] if isinstance(v, torch.Tensor) else v) for k, v in b.items()}
                cl, _ = model.score_candidates(
                    one_enc, one_b, torch.tensor([sp], dtype=torch.long, device=device),
                )
                clp = F.log_softmax(cl[0, :n_c], dim=-1)
                vals, idxs = clp.topk(min(top_cands_per_site + 1, n_c))
                kept_here = 0
                for cv, ci in zip(vals.tolist(), idxs.tolist()):
                    repl = s.candidates[ci]
                    if repl == dtoks[sp].text:
                        continue
                    scored_edits.append((sp_lp + cv, sp, repl))
                    kept_here += 1
                    if kept_here >= top_cands_per_site:
                        break
            scored_edits.sort(key=lambda t: -t[0])
            props: list[tuple[int, str, str]] = []
            seen_src = {s.draft_src}
            for _, sp, repl in scored_edits:
                ns = RT.apply_span_edit(s.draft_src, dtoks, sp, sp + 1, [repl])
                if ns not in seen_src:
                    seen_src.add(ns)
                    props.append((sp, repl, ns))
                    if len(props) >= 16:
                        break
            proposals_by_item.append(props)

    flat_jobs: list[tuple[int, int, str]] = []
    for idx, props in enumerate(proposals_by_item):
        for rank_i, (_sp, _repl, ns) in enumerate(props):
            flat_jobs.append((idx, rank_i, ns))

    hits_by_item: dict[int, int] = {}
    with tempfile.TemporaryDirectory(prefix="eval_realc_v2_") as work, ThreadPoolExecutor(max_workers=max_workers) as pool:
        work_p = Path(work)

        def grade_one(job):
            ji, (idx, rank_i, ns) = job
            s: RealCSample = val_items[idx]["sample"]
            elf = compile_and_extract_unit(s.recipe, s.context_c, ns, s.function, work_p, f"e{ji}")
            exact = bool(elf and elf["byte_sig"] == s.target_sig)
            return idx, rank_i + 1, exact

        for idx, rank1, exact in pool.map(grade_one, enumerate(flat_jobs)):
            if exact:
                prev = hits_by_item.get(idx)
                if prev is None or rank1 < prev:
                    hits_by_item[idx] = rank1

    def summarize_bucket(indices: Sequence[int]) -> dict:
        n = max(1, len(indices))
        out = {"n": len(indices)}
        for K in (1, 4, 8, 16):
            cnt = sum(1 for i in indices if i in hits_by_item and hits_by_item[i] <= K)
            out[f"k{K}"] = round(100.0 * cnt / n, 1)
        return out

    all_idxs = list(range(len(val_items)))
    by_kind: dict[str, list[int]] = defaultdict(list)
    by_proj: dict[str, list[int]] = defaultdict(list)
    for i, item in enumerate(val_items):
        by_kind[item["sample"].kind].append(i)
        by_proj[item["sample"].project].append(i)

    n = max(1, sup_stats["n"])
    return {
        "n_val_samples": len(val_items),
        "blind_site_acc": {
            "k1": round(100.0 * site_stats["k1"] / n, 1),
            "k4": round(100.0 * site_stats["k4"] / n, 1),
        },
        "supplied_site_token_acc": {
            "k1": round(100.0 * sup_stats["k1"] / n, 1),
            "k4": round(100.0 * sup_stats["k4"] / n, 1),
        },
        "blind_end2end_gcc_exact": summarize_bucket(all_idxs),
        "by_kind_gcc_exact": {k: summarize_bucket(v) for k, v in sorted(by_kind.items())},
        "by_unseen_repo_gcc_exact": {k: summarize_bucket(v) for k, v in sorted(by_proj.items())},
        "total_gcc_compiles": len(flat_jobs),
    }


def main() -> None:
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"Device: {device}", flush=True)
    decoder = ProbeBitDecoder()

    t0 = time.time()
    val_samples, val_stats = harvest_realc_dataset(
        "val", max_functions=140, sites_per_func=5, alts_per_site=1,
        add_sibling_pairs=False, seed=20261215, max_workers=10,
    )
    val_sigs = {s.target_sig for s in val_samples} | {s.draft_sig for s in val_samples}
    val_projs = {s.project for s in val_samples}

    train_samples, train_stats = harvest_realc_dataset(
        "train", max_functions=650, sites_per_func=5, alts_per_site=2,
        add_sibling_pairs=True, seed=20261215, max_workers=10, forbidden_sigs=val_sigs,
    )
    train_projs = {s.project for s in train_samples}
    assert not (train_projs & val_projs), "Project leakage!"
    assert not ({s.target_sig for s in train_samples} & val_sigs), "Signature leakage!"

    print(
        f"Harvested in {time.time() - t0:.1f}s | "
        f"Train: {len(train_samples)} samples (siblings={train_stats.get('sibling_pairs_added', 0)}) across {len(train_projs)} repos | "
        f"Unseen Val: {len(val_samples)} samples across {sorted(val_projs)}",
        flush=True,
    )
    print("Train stats:", train_stats, flush=True)
    print("Val stats:", val_stats, flush=True)

    results = []
    for arm_name, use_eg, use_grd, use_cr in (
        ("raw_bits_only", False, False, False),
        ("effect_graph_only", True, False, False),
        ("effect_graph_grounded_v2", True, True, True),
    ):
        print(f"\n--- Running arm: {arm_name} (eg={use_eg}, grounding={use_grd}, cross_rel={use_cr}) ---", flush=True)
        d_map, b_map, t_map = {}, {}, {}
        tr_feats = featurize_dataset(train_samples, decoder, use_eg, use_grd, d_map, b_map, t_map)
        va_feats = featurize_dataset(val_samples, decoder, use_eg, use_grd, d_map, b_map, t_map)
        model, tr_stats = train_model(tr_feats, device, use_cross_rel=use_cr, epochs=20, batch_size=48, seed=20261215)
        n_params = sum(p.numel() for p in model.parameters())
        ev = evaluate_zero_shot_gcc(model, va_feats, device, top_sites=4, top_cands_per_site=4, max_workers=10)
        rec = {
            "arm": arm_name,
            "params": n_params,
            "train_stats": tr_stats,
            "zero_shot_unseen_repos": ev,
        }
        results.append(rec)
        print(json.dumps(rec, indent=2), flush=True)
        if arm_name == "effect_graph_grounded_v2":
            torch.save(model.state_dict(), OUT_DIR / "effect_graph_grounded_v2.pt")

    (OUT_DIR / "realc_v2_ablation_results.json").write_text(json.dumps(results, indent=2), encoding="utf8")
    print(f"\nSaved results & checkpoint to {OUT_DIR}", flush=True)


if __name__ == "__main__":
    main()
