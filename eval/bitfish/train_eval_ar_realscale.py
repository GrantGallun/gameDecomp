"""Zero-Swap 100% Real-C Scaling Trainer for 14.23M `ARCanonicalRelJ`.

Controlled scaling test: ZERO synthetic `synth_c_gen` dilution, ALL 165/112/24 features
& `mode_head` untouched, warm-started from `ar_v1_best.pt` (14.23M active params).

Instead of repeating 6,500 real functions or streaming synthetic C, streams disjoint
chunks of BRAND-NEW real KMC-compiled C89 functions from:
  - `kmc_o2_gccbatch1_clean.jsonl` (7,693 unique real functions)
  - `kmc_o2_gccbatch2.jsonl` (16,839 compiled real functions)
strictly deduplicated against `VAL_PROJECTS` and `val` `byte_sig`s.

Each round `1..R`:
  1. Takes `funcs_per_round` (default 2,000) brand-new real-C functions -> harvests
     ~15k-25k fresh 100% real-C single + insert + construct tasks via `harvest_round_counterfactuals`.
  2. Mixes with `15,000` real `v1` replay tasks (`canon_full_v3` + `construct_raw_v1`).
  3. Trains 1 fresh pass with `wd=0.05` on 2D+ weights, then immediately frees round buffers.
  4. Evaluates unseen-repo validation every round and saves `ar_realscale_best.pt`.

Finally grades the best checkpoint with real KMC GCC 2.7.2 across ALL 3 benchmarks:
  - Benchmark A: 618 unseen-repo tasks (Standalone + Hybrid `expr_lifter` on 220 inserts)
  - Benchmark B: 120 unseen-repo empty-body `{ decls; }` functions (Hybrid `beam_width=3`)
  - Benchmark C: 42 real-N64 SBK2 frozen-control misses (strictly blind Hybrid P1+P2)
"""
from __future__ import annotations

import argparse
from collections import Counter
import gc
import json
from pathlib import Path
import random
import sys
import time

import torch
import torch.nn.functional as F

REPO_ROOT = Path(__file__).resolve().parents[2]
_RELJ_DIR = REPO_ROOT / "eval" / "results" / "relj-scratch-20261204"
for _p in (REPO_ROOT, _RELJ_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from eval.bitfish.ar_decoder import ARCanonicalRelJ  # noqa: E402
from eval.bitfish.canon_model_v3 import (  # noqa: E402
    collate_canon_batch_v3,
    permute_canon_batch_v3_gpu,
)
from eval.bitfish.crossrel_online_loop import harvest_round_counterfactuals  # noqa: E402
from eval.bitfish.effect_graph import ProbeBitDecoder  # noqa: E402
from eval.bitfish.stream_ar_train import (  # noqa: E402
    grade_ar_hybrid_bench_b,
    grade_ar_hybrid_sbk2,
)
from eval.bitfish.train_eval_ar import (  # noqa: E402
    build_ar_optimizer,
    eval_ar_val,
    grade_gcc_ar,
    prepare_ar_targets,
)
from eval.bitfish.train_eval_canon import build_family_batches  # noqa: E402
from eval.bitfish.train_eval_k1 import build_k1_v3_feature  # noqa: E402
from tools.raw_binary_units import VAL_PROJECTS  # noqa: E402

RAW_BASE_CACHE = Path("/home/grant/decomp/bitfish-cache/canon_full_v3.pt")
RAW_CONSTRUCT_CACHE = Path("/home/grant/decomp/bitfish-cache/construct_raw_v1.pt")
CORPUS_DIR = Path("/home/grant/decomp/raw-binary-corpus")
EXTRA_JSONLS = (
    CORPUS_DIR / "kmc_o2_gccbatch1_clean.jsonl",
    CORPUS_DIR / "kmc_o2_gccbatch2.jsonl",
)


def load_new_real_corpus_index(
    val_sigs: set[str],
    v1_train_sigs: set[str],
    extra_glob: str = "kmc_o2_gccbatch*.jsonl",
    exclude_files: tuple[str, ...] = ("kmc_o2_gccbatch1.jsonl",),  # use cleaned batch1
) -> tuple[dict[tuple[str, str], dict], list[tuple[str, str]]]:
    """Load strictly deduplicated, zero-leakage new real KMC-compiled functions into a compact dict."""
    idx: dict[tuple[str, str], dict] = {}
    seen_sigs = set(val_sigs) | set(v1_train_sigs)
    stats: Counter[str] = Counter()

    jsonls = sorted(p for p in CORPUS_DIR.glob(extra_glob) if p.is_file() and p.name not in exclude_files)
    for jp in jsonls:
        for line in jp.read_text(encoding="utf8", errors="replace").splitlines():
            try:
                r = json.loads(line)
            except Exception:
                stats["bad_json"] += 1
                continue
            proj = r.get("project", "")
            if proj in VAL_PROJECTS or r.get("split") == "val":
                stats["skip_val_proj"] += 1
                continue
            sig = r.get("byte_sig", "")
            if not sig or sig in seen_sigs:
                stats["skip_dup"] += 1
                continue
            words = r.get("words") or []
            fn_c = r.get("fn_c") or ""
            if not (4 <= len(words) <= 120) or len(fn_c) > 3200:
                stats["skip_len"] += 1
                continue
            seen_sigs.add(sig)
            key = (proj, r["function"])
            if key not in idx:
                idx[key] = r
                stats[f"ok:{jp.name}"] += 1

    keys = list(idx.keys())
    print(f"Loaded {len(keys)} brand-new unique real-C train functions from {len(jsonls)} files (stats={dict(stats)})", flush=True)
    return idx, keys


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--init-ckpt", type=str, default=str(REPO_ROOT / ".cache/bitfish-ar-v1-20261217/ar_v1_best.pt"))
    ap.add_argument("--rounds", type=int, default=6)
    ap.add_argument("--funcs-per-round", type=int, default=2000)
    ap.add_argument("--replay-size", type=int, default=15000)
    ap.add_argument("--batch-size", type=int, default=64)
    ap.add_argument("--enc-lr", type=float, default=1.0e-4)
    ap.add_argument("--dec-lr", type=float, default=2.2e-4)
    ap.add_argument("--wd", type=float, default=0.05)
    ap.add_argument("--dropout", type=float, default=0.14)
    ap.add_argument("--extra-glob", type=str, default="kmc_o2_gccbatch*.jsonl")
    ap.add_argument("--seed", type=int, default=20261217)
    ap.add_argument("--save-every", type=int, default=6)
    ap.add_argument("--workers", type=int, default=10)
    ap.add_argument("--out-dir", type=str, default=str(REPO_ROOT / ".cache/bitfish-ar-realscale-20261217"))
    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")

    t0 = time.time()
    raw_base = torch.load(RAW_BASE_CACHE, weights_only=False)
    base_train = raw_base["train_tasks"]
    val_tasks = raw_base["val_tasks"]
    del raw_base
    rc = torch.load(RAW_CONSTRUCT_CACHE, weights_only=False)
    con_train = rc["con_train_tasks"]
    val_scratch_cases = rc["val_scratch_cases"]
    del rc

    val_sigs = {t.target_sig for t in val_tasks} | {c.target_sig for c in val_scratch_cases}
    v1_train_sigs = {t.target_sig for t in base_train} | {t.target_sig for t in con_train}

    new_idx, new_keys = load_new_real_corpus_index(val_sigs, v1_train_sigs, extra_glob=args.extra_glob)
    rng = random.Random(args.seed)
    rng.shuffle(new_keys)

    dec = ProbeBitDecoder()
    d_map, b_map, t_map = {}, {}, {}
    val_items = [build_k1_v3_feature(t, dec, d_map, b_map, t_map, keep_task=True) for t in val_tasks]

    train_items = []
    for t in (base_train + con_train):
        it = build_k1_v3_feature(t, dec, d_map, b_map, t_map, keep_task=False)
        if it["representable"]:
            train_items.append(it)
    del base_train, con_train
    gc.collect()

    model = ARCanonicalRelJ(d_model=288, n_heads=8, dropout=args.dropout).to(device)
    n_params = sum(p.numel() for p in model.parameters())
    model.load_state_dict(torch.load(args.init_ckpt, map_location=device, weights_only=True), strict=True)
    print(
        f"ARCanonicalRelJ ({n_params/1e6:.2f}M active params, 100% REAL-C scaling, 0 synth) | "
        f"v1_replay={len(train_items)}, new_real_funcs={len(new_keys)}, val={len(val_items)} [{time.time()-t0:.1f}s]",
        flush=True,
    )

    opt = build_ar_optimizer(model, enc_lr=args.enc_lr, dec_lr=args.dec_lr, wd=args.wd)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=args.rounds, eta_min=1.5e-5)

    def _sel(vm: dict) -> float:
        return 0.35 * vm["val_span_k1"] + 0.30 * vm["val_single_k1"] + 0.35 * vm["val_ins_exact_tf"]

    vm0 = eval_ar_val(model, val_items, device)
    best_score = _sel(vm0)
    best_round = 0
    ckpt_path = out_dir / "ar_realscale_best.pt"
    torch.save(model.state_dict(), ckpt_path)
    print(
        f"  [R0 init] VAL span_k1={100*vm0['val_span_k1']:.2f}% (k6={100*vm0['val_span_k6']:.2f}%) "
        f"single={100*vm0['val_single_k1']:.2f}% ins_exact_tf={100*vm0['val_ins_exact_tf']:.2f}% ar_loss={vm0['val_ar_loss']:.3f}",
        flush=True,
    )

    round_logs = [{"round": 0, **vm0}]
    total_new_tasks = 0
    total_new_funcs_used = 0
    cursor = 0

    for rnd in range(1, args.rounds + 1):
        t_r = time.time()
        if cursor >= len(new_keys):
            rng.shuffle(new_keys)
            cursor = 0
        chunk_keys = set(new_keys[cursor : cursor + args.funcs_per_round])
        cursor += len(chunk_keys)
        total_new_funcs_used += len(chunk_keys)

        # Harvest 100% real-C single + insert + construct tasks from this disjoint chunk!
        t_h = time.time()
        raw_new, h_stats = harvest_round_counterfactuals(
            new_idx, chunk_keys, forbidden_sigs=val_sigs, seed=20275000 + rnd * 997, max_workers=args.workers,
        )
        new_items = []
        while raw_new:
            t = raw_new.pop()
            it = build_k1_v3_feature(t, dec, d_map, b_map, t_map, keep_task=False)
            if it["representable"]:
                new_items.append(it)
        del raw_new
        gc.collect()
        total_new_tasks += len(new_items)
        print(
            f"  [R{rnd}/{args.rounds}] Harvested {len(new_items)} brand-new 100% real-C tasks "
            f"from {len(chunk_keys)} functions [{time.time()-t_h:.1f}s]",
            flush=True,
        )

        # Train 1 pass over new_items + real v1 replay
        replay_slice = rng.sample(train_items, min(args.replay_size, len(train_items)))
        ep_pool = new_items + replay_slice
        model.train()
        batches = build_family_batches(ep_pool, args.batch_size, rng)
        tr_span_ok = tr_span_n = 0
        tr_loss = 0.0
        nb = 0

        for batch_items in batches:
            if len(batch_items) < 2:
                continue
            batch = permute_canon_batch_v3_gpu(collate_canon_batch_v3(batch_items, device))
            B = batch["site_target"].size(0)
            in_ids, tgt_ids, mask = prepare_ar_targets(batch["out_target"], batch["len_target"])

            opt.zero_grad(set_to_none=True)
            with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=(device.type == "cuda")):
                enc = model.encode(batch)
                flat_span = enc["span_logits"].reshape(B, -1)
                span_tgt = batch["site_target"] * 2 + batch["mode_target"]
                span_loss = F.cross_entropy(flat_span.float(), span_tgt)

                logits, z_edit = model.ar_dec(enc, batch["site_target"], batch["mode_target"], in_ids)
                ar_loss = F.cross_entropy(logits[mask].float(), tgt_ids[mask])

                cr_loss, _ = model.cross_rel.forward_loss(
                    z_edit.float(), enc["z_eff"].float(), enc["z_draft"].float(),
                    batch["draft_gids"], batch["bit_gids"], batch["tok_gids"],
                )
                loss = span_loss + 1.2 * ar_loss + 0.25 * cr_loss

            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()

            tr_span_ok += int((flat_span.argmax(dim=-1) == span_tgt).sum().item())
            tr_span_n += B
            tr_loss += float(ar_loss.item())
            nb += 1

        sched.step()
        n_new = len(new_items)
        del new_items, replay_slice, ep_pool
        gc.collect()
        torch.cuda.empty_cache()

        vm = eval_ar_val(model, val_items, device)
        sc = _sel(vm)
        mark = ""
        if sc > best_score:
            best_score = sc
            best_round = rnd
            torch.save(model.state_dict(), ckpt_path)
            mark = " *BEST*"
        if args.save_every > 0 and rnd % args.save_every == 0:
            torch.save(model.state_dict(), out_dir / f"ar_realscale_r{rnd}.pt")
        row = {"round": rnd, "new_tasks": n_new, "tr_span": tr_span_ok / max(1, tr_span_n), "tr_ar_loss": tr_loss / max(1, nb), **vm}
        round_logs.append(row)
        print(
            f"  [R{rnd}/{args.rounds}] new_real={n_new} | tr_span={100*row['tr_span']:5.1f}% tr_loss={row['tr_ar_loss']:.3f} | "
            f"VAL span_k1={100*vm['val_span_k1']:5.2f}% (k6={100*vm['val_span_k6']:5.2f}%) "
            f"single={100*vm['val_single_k1']:5.2f}% ins_exact_tf={100*vm['val_ins_exact_tf']:.2f}% "
            f"ar_loss={vm['val_ar_loss']:.3f} [{time.time()-t_r:.1f}s]{mark}",
            flush=True,
        )

    del train_items, new_idx, new_keys
    gc.collect()
    torch.cuda.empty_cache()

    print(
        f"\n--- Grading BEST AR-RealScale (R{best_round}, {n_params/1e6:.2f}M params, "
        f"new_funcs={total_new_funcs_used}, new_real_tasks={total_new_tasks}) ---",
        flush=True,
    )
    model.load_state_dict(torch.load(ckpt_path, map_location=device, weights_only=True), strict=True)
    model.eval()

    gcc_std = grade_gcc_ar(model, val_items, device, max_k=16, enable_pass2=True, max_workers=args.workers, with_lifter=False)
    print(
        f"  => BENCHMARK A (Standalone AR-RealScale R{best_round}) REAL GCC ZERO-SHOT:\n"
        f"     ALL k1={100*gcc_std['all_k1']:.1f}% k4={100*gcc_std['all_k4']:.1f}% k16={100*gcc_std['all_k16']:.1f}% P1+P2={100*gcc_std['all_p1p2']:.1f}% | "
        f"SINGLE k1={100*gcc_std['single_k1']:.1f}% k4={100*gcc_std['single_k4']:.1f}% k16={100*gcc_std['single_k16']:.1f}% | "
        f"INSERT k1={100*gcc_std['insert_k1']:.1f}% k4={100*gcc_std['insert_k4']:.1f}% k16={100*gcc_std['insert_k16']:.1f}% P1+P2={100*gcc_std['insert_p1p2']:.1f}%",
        flush=True,
    )
    for k, m in gcc_std["by_kind"].items():
        print(f"     {k:8s} (n={m['n']:3d}): k1={100*m['k1']:5.1f}%  k4={100*m['k4']:5.1f}%  k16={100*m['k16']:5.1f}%  P1+P2={100*m['p1p2']:5.1f}%", flush=True)

    gcc_hyb = grade_gcc_ar(model, [x for x in val_items if x["task"].kind == "insert"], device, max_k=16, enable_pass2=True, max_workers=args.workers, with_lifter=True)
    print(
        f"  => BENCHMARK A (AR-RealScale R{best_round} + expr_lifter HYBRID, 220 inserts): "
        f"K1={100*gcc_hyb['insert_k1']:.1f}% K4={100*gcc_hyb['insert_k4']:.1f}% K16={100*gcc_hyb['insert_k16']:.1f}% "
        f"P1+P2={100*gcc_hyb['insert_p1p2']:.1f}% | winners={gcc_hyb['insert_winners']}",
        flush=True,
    )

    bench_b = grade_ar_hybrid_bench_b(model, val_scratch_cases[:120], dec, device, max_workers=args.workers)
    print(
        f"  => BENCHMARK B (120 Empty-Body From-Scratch — HYBRID AR-RealScale R{best_round} + Lifter, beam=3):\n"
        f"     MATCHED = {bench_b['matched']}/{bench_b['n']} ({100*bench_b['rate']:.1f}%) | "
        f"lifter_step1={bench_b['lifter_step1']} | by_nstmts={bench_b['by_nstmts']} [{bench_b['elapsed_s']}s]",
        flush=True,
    )

    bench_c = grade_ar_hybrid_sbk2(model, dec, device)
    print(
        f"  => BENCHMARK C (42 Real-N64 SBK2 Misses — HYBRID AR-RealScale R{best_round} + Lifter):\n"
        f"     P1={bench_c['solved_p1']}/{bench_c['n']} | P1+P2={bench_c['solved_p2']}/{bench_c['n']} | "
        f"Improved={bench_c['improved']}/{bench_c['n']} [{bench_c['elapsed_s']}s]",
        flush=True,
    )
    for nm, how, desc in bench_c["hits"]:
        print(f"       MATCH {nm} [{how}]: {desc}", flush=True)

    res_path = out_dir / "ar_realscale_results.json"
    res_path.write_text(
        json.dumps(
            {
                "n_params": n_params,
                "best_round": best_round,
                "total_new_funcs_used": total_new_funcs_used,
                "total_new_tasks": total_new_tasks,
                "rounds": round_logs,
                "bench_a_standalone": gcc_std,
                "bench_a_hybrid_ins": gcc_hyb,
                "bench_b_hybrid": bench_b,
                "bench_c_sbk2_hybrid": bench_c,
            },
            indent=2,
        ),
        encoding="utf8",
    )
    print(f"Saved full results to {res_path}", flush=True)


if __name__ == "__main__":
    main()
