"""Zero-Shot Real-N64 SBK2 Benchmark for our Name-Free CanonicalRelJv3 (`k1_v3_stream_best.pt`).

Evaluates our 14.6M name-free model (which has NEVER seen SBK2 or any N64 game source!)
strictly blind on the 42 SBK2 frozen-control misses (where frozen RelJ scored 0/42 at K16),
using real KMC GCC 2.7.2 compilation and byte-exact signature verification.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import sys
import time

import torch

REPO_ROOT = Path(__file__).resolve().parents[2]
_CEIL_DIR = REPO_ROOT / "eval" / "results" / "relj-ceilings-20261212"
_RELJ_DIR = REPO_ROOT / "eval" / "results" / "relj-scratch-20261204"
_GCC_REAL_DIR = REPO_ROOT / "eval" / "results" / "gcc-realgame-20261204"
for _p in (REPO_ROOT, _CEIL_DIR, _RELJ_DIR, _GCC_REAL_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import diagnose as DIAG  # type: ignore  # noqa: E402
from eval.bitfish.canon_data import UnifiedTask  # noqa: E402
from eval.bitfish.canon_model_v3 import CanonicalRelJv3, collate_canon_batch_v3  # noqa: E402
from eval.bitfish.canonical_v3 import CanonicalTableV3  # noqa: E402
from eval.bitfish.effect_graph import (  # noqa: E402
    ProbeBitDecoder,
    build_effect_graph_diff,
    normalize_corpus_relocs,
    normalize_corpus_words,
)
from eval.bitfish.realc_permuter import extract_struct_field_map  # noqa: E402
from eval.bitfish.train_eval_k1 import apply_canonical_edit, build_k1_v3_feature  # noqa: E402
from eval.bitfish.two_pass_sbk2 import CACHE_RES, compile_sbk2_with_words  # noqa: E402


@torch.inference_mode()
def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ckpt", type=str, default=str(REPO_ROOT / ".cache/bitfish-stream-scale-20261216/k1_v3_stream_best.pt"))
    ap.add_argument("--max-k", type=int, default=16)
    ap.add_argument("--out-json", type=str, default=str(REPO_ROOT / ".cache/bitfish-stream-scale-20261216/sbk2_zeroshot_42.json"))
    args = ap.parse_args()

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    model = CanonicalRelJv3(dropout=0.14, looped=False).to(device)
    model.load_state_dict(torch.load(args.ckpt, map_location=device, weights_only=True))
    model.eval()
    dec = ProbeBitDecoder()

    target_bank: dict[str, dict] = {}
    for line in (CACHE_RES / "game-words.jsonl").read_text(encoding="utf8").splitlines():
        rec = json.loads(line)
        if rec.get("sig"):
            target_bank[rec["sig"]] = rec

    cases = list(DIAG.contexts())
    print(f"Loaded {len(cases)} SBK2 frozen-control misses | ckpt={args.ckpt}", flush=True)

    solved_p1 = 0
    solved_p2 = 0
    improved_p1 = 0
    results = []
    t0 = time.time()

    for idx, (meta, _ctrl, _new, row, _obs, _ref_unused) in enumerate(cases, 1):
        # Strictly blind: never read `_ref_unused`, `row["func"]`, `row["gt_edit"]`, or `row["gt_line_idx"]`!
        target_sig = row["target_sig"]
        trec = target_bank.get(target_sig)
        if trec is None:
            continue
        tgt_words = normalize_corpus_words(trec["words"])
        tgt_rel = normalize_corpus_relocs(trec["rel"])

        base_bin = compile_sbk2_with_words(row, row["draft_src"], with_lines=True)
        if base_bin is None:
            continue
        f_offs, f_sizes = extract_struct_field_map(row.get("prefix", ""))

        def _propose(cur_src: str, cb, k_lim: int) -> list[tuple[float, int, int, str, str]]:
            eg = build_effect_graph_diff(
                cb.words, cb.rel, tgt_words, tgt_rel, decoder=dec, max_nodes=64,
            )
            t_obj = UnifiedTask(
                task_id=f"sbk2_{idx}", project="sbk2", function=row["name"], split="val",
                kind="unknown", edit_mode=0, recipe="kmc-O2",
                context_c=row.get("prefix", ""), draft_src=cur_src, target_src="",
                site_idx=0, target_tokens=["0"],
                draft_words=cb.words, draft_relocs=cb.rel,
                target_words=tgt_words, target_relocs=tgt_rel,
                draft_sig=cb.sig, target_sig=target_sig,
                group_draft_key="", group_bit_key="", family_key="",
                draft_line_to_asm=cb.line_to_asm,
                field_offsets=f_offs, field_sizes=f_sizes, eg=eg,
            )
            item = build_k1_v3_feature(t_obj, dec, {}, {}, {}, keep_task=True)
            batch = collate_canon_batch_v3([item], device)
            with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=(device.type == "cuda")):
                enc = model.encode(batch)
                raw = model.propose_edits(enc, 0, top_spans=8, cands_per_replace=4, len_branches=3, branches_per_len=3, n_rounds=4)
            tbl: CanonicalTableV3 = item["table"]
            seen = {cur_src}
            out = []
            for sc, si, mi, cids in raw:
                toks = tbl.decode_ids(cids)
                ns = apply_canonical_edit(cur_src, si, mi, toks)
                if ns and ns not in seen:
                    seen.add(ns)
                    out.append((sc, si, mi, " ".join(toks), ns))
                    if len(out) >= k_lim:
                        break
            return out

        base_eg = build_effect_graph_diff(base_bin.words, base_bin.rel, tgt_words, tgt_rel, decoder=dec, max_nodes=64)
        base_dist = base_eg.fovea.distance_tuple()

        p1_cands = _propose(row["draft_src"], base_bin, args.max_k)
        matched = False
        stage = "miss"
        rank_hit = None
        edit_hit = ""
        best_near = None  # (dist, src, cb)

        for r_i, (_sc, _si, mi, txt, ns) in enumerate(p1_cands, start=1):
            cb = compile_sbk2_with_words(row, ns, with_lines=False)
            if cb is None:
                continue
            if cb.sig == target_sig:
                matched = True
                stage = "pass1"
                rank_hit = r_i
                edit_hit = f"m{mi}: {txt}"
                solved_p1 += 1
                solved_p2 += 1
                break
            eg_c = build_effect_graph_diff(cb.words, cb.rel, tgt_words, tgt_rel, decoder=dec, max_nodes=64)
            d_c = eg_c.fovea.distance_tuple()
            if d_c < base_dist and (best_near is None or d_c < best_near[0]):
                best_near = (d_c, ns, cb)

        if not matched and best_near is not None:
            improved_p1 += 1
            d_n, ns_n, _ = best_near
            cb_n = compile_sbk2_with_words(row, ns_n, with_lines=True)
            if cb_n is not None:
                p2_cands = _propose(ns_n, cb_n, 10)
                for r2, (_sc, _si, mi, txt, ns2) in enumerate(p2_cands, start=1):
                    cb2 = compile_sbk2_with_words(row, ns2, with_lines=False)
                    if cb2 is not None and cb2.sig == target_sig:
                        matched = True
                        stage = "pass2"
                        rank_hit = r2
                        edit_hit = f"p2_m{mi}: {txt}"
                        solved_p2 += 1
                        break

        status_str = f"MATCH ({stage} r{rank_hit}: {edit_hit})" if matched else (f"improved {base_dist}->{best_near[0]}" if best_near else f"miss {base_dist}")
        print(f"  [{idx:02d}/{len(cases)}] {row['name']:36s} (tracked={str(meta['traced']):5s}) -> {status_str}", flush=True)
        results.append({
            "name": row["name"],
            "tracked": bool(meta["traced"]),
            "matched": matched,
            "stage": stage,
            "rank": rank_hit,
            "edit": edit_hit,
            "base_dist": base_dist,
            "best_p1_dist": best_near[0] if best_near else base_dist,
        })

    summary = {
        "n_cases": len(results),
        "solved_p1": solved_p1,
        "solved_p1p2": solved_p2,
        "improved_p1": improved_p1,
        "elapsed_s": round(time.time() - t0, 1),
        "cases": results,
    }
    Path(args.out_json).write_text(json.dumps(summary, indent=2), encoding="utf8")
    print(
        f"\n=> ZERO-SHOT SBK2 (42 frozen-control misses): "
        f"P1={solved_p1}/{len(results)} | P1+P2={solved_p2}/{len(results)} | improved_p1={improved_p1}/{len(results)} [{summary['elapsed_s']}s]",
        flush=True,
    )


if __name__ == "__main__":
    main()
