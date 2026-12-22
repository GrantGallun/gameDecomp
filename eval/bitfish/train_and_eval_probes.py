"""Train and benchmark BitFishedResolver on the exact reserved 1-bit binary probes.

Runs a controlled 3-arm comparison on the exact 53 reserved 1-bit pairs (and all 62 reserved
pairs) from `.cache/relj-resolution-20261212/reserved.pt` with strict zero-leakage:
every reserved, validation, and SBK2 target signature is excluded from training and from
every adversarial permuter round.

Arms:
  1. `biased_sft`:    BitFishedResolver trained on standard imbalanced drafts (no cross-rel head,
                      no adversarial rounds) — demonstrates draft-shortcut vulnerability.
  2. `crossrel_only`: + training-only CrossRelationalHead (same-draft/diff-bit push +
                      diff-draft/same-bit invariance pull) on the SAME biased initial data.
  3. `full_adv`:      + AttributionMap-driven AdversarialPermuter rounds steered by
                      CrossRelationalHead failure diagnoses.

Evaluates:
  - Both-ways conditional preference (same criterion as relj-fidelity / relj-resolution)
  - Both-ways top-1 exact choice out of the full blind candidate pool
  - Real KMC GCC compiler-verified exact match rate (compile predicted C -> check byte_sig)
  - Parameter-permutation / draft-swap invariance stress test
"""
from __future__ import annotations

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import random
import sys
import time
from typing import Sequence

import torch
import torch.nn.functional as F

REPO_ROOT = Path(__file__).resolve().parents[2]
_RELJ_DIR = REPO_ROOT / "eval" / "results" / "relj-scratch-20261204"
_FID_DIR = REPO_ROOT / "eval" / "results" / "relj-fidelity-20261212"
for _p in (REPO_ROOT, _RELJ_DIR, _FID_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import relj_tok as RT  # type: ignore  # noqa: E402
from eval.bitfish.fovea import BitFovea, fish_bits  # noqa: E402
from eval.bitfish.attrib_permuter import (  # noqa: E402
    AdversarialPermuter,
    CompiledBinary,
    CounterfactualSample,
    build_candidate_pool,
    compile_standalone_c,
)
from eval.bitfish.model import (  # noqa: E402
    BitFishedResolver,
    collate_samples,
    featurize_candidates,
    featurize_draft,
    featurize_fovea,
)

CACHE_RES = REPO_ROOT / ".cache" / "relj-resolution-20261212"
CACHE_FID = REPO_ROOT / ".cache" / "relj-fidelity-20261212"
OUT_DIR = REPO_ROOT / ".cache" / "bitfish-20261215"
OUT_DIR.mkdir(parents=True, exist_ok=True)


def _load_forbidden_sigs() -> set[str]:
    """Collect every reserved, validation, and SBK2 target signature so training never sees them."""
    forbidden: set[str] = set()
    for fname in ("reserved.pt", "validation.pt"):
        p = CACHE_RES / fname
        if p.exists():
            data = torch.load(p, weights_only=False, map_location="cpu")
            for item in data:
                for row in item.get("rows", ()):
                    b = row.get("bin", {})
                    if b.get("sig"):
                        forbidden.add(b["sig"])
    gw = CACHE_RES / "game-words.jsonl"
    if gw.exists():
        for line in gw.read_text(encoding="utf8").splitlines():
            rec = json.loads(line)
            if rec.get("sig"):
                forbidden.add(rec["sig"])
    return forbidden


def _reconstruct_synth_cases() -> list[tuple]:
    """Deterministic reconstruction of the exact synthetic probe templates (no side effects)."""
    proto = "unsigned probe(unsigned a, unsigned b, unsigned c, unsigned d)"

    def make(kind, expr, a, b, d, header=proto, pre="", bit=-1):
        tpl = header + "\n{\n    return " + expr + ";\n}"
        return (
            "synthetic", kind, bit,
            dict(prefix=pre, suffix="", name="probe", include_dirs=[]),
            [tpl.replace("@", str(w)) for w in (d, a, b)],
            "",
        )

    out = []
    for base in (0x13579BDF, 0x2468ACE0):
        for j in range(32):
            out.append(make("literal_bit", "a ^ @", base, base ^ (1 << j), 0x13568DC1, bit=j))
    for i in (0, 2, 4, 8, 16, 32, 64, 128, 256, 512, 1024, 2048, 4096, 8192, 16384, 32766, 65534):
        for kind, expr in (("low_bit", "a + @"), ("index", "p[@]")):
            header = proto if kind == "low_bit" else "unsigned probe(const unsigned *p)"
            out.append(make(kind, expr, i, i + 1, 7, header, bit=0))
    for op in ("+", "^", "-", "&", "|", "*", "<", "=="):
        for x, y, z in (("a", "b", "d"), ("a", "c", "b"), ("c", "d", "a")):
            out.append(make("register", "@ " + op + " 27", x, y, z))
    for x, y, z in (
        ("<", "<=", "=="), ("==", "!=", ">"), (">", ">=", "=="),
        ("&", "|", "^"), ("+", "-", "^"), ("<<", ">>", "&"), ("^", "|", "+"),
    ):
        for rhs in ("b", "5", "17"):
            out.append(make("operator", "a @ " + rhs, x, y, z))
    for x, y, z in (("char", "short", "int"), ("short", "int", "char")):
        out.append(make("width", "(unsigned @)a", x, y, z))
    for typ in ("char", "short", "int"):
        out.append(make("signedness", "(@ " + typ + ")a < 10", "signed", "unsigned", "const"))
    for which in ("x", "y"):
        pre = "extern unsigned x(unsigned), y(unsigned), z(unsigned);\n"
        out.append(
            make(
                "relocation_visible" if which == "y" else "relocation_unseen",
                "@(a)" + (" + x(b) + y(c)" if which == "y" else ""),
                "x", "y", "z", pre=pre,
            )
        )
    for n in (1, 3, 7, 13):
        out.append(make("float", "a + @", "1.25f", "1.5f", str(n) + ".0f", "float probe(float a)"))
    for x, y in (("1", "1U"), ("10", "012"), ("10", "0xA"), ("1.0", "1.0f"), ("0", "0U")):
        out.append(make("spelling", "a + @", x, y, "19"))
    return out


def load_reserved_pairs() -> list[dict]:
    """Load the exact 62 reserved pairs from reserved.pt and compile each draft once with real GCC."""
    reserved = torch.load(CACHE_RES / "reserved.pt", weights_only=False, map_location="cpu")
    rendered = {x["case"]: x for x in torch.load(CACHE_FID / "rendered.pt", weights_only=False, map_location="cpu")}
    synth = _reconstruct_synth_cases()

    drafts_needed: dict[tuple[str, str], tuple[str, str]] = {}
    items = []
    for p in reserved:
        cid = p["id"]
        assert cid < len(synth), f"Reserved id {cid} outside synth"
        _, kind, bit, meta, srcs, _ = synth[cid]
        draft_src = srcs[0]
        prefix = meta["prefix"]
        ren = rendered[cid]
        drafts_needed[(prefix, draft_src)] = (prefix, draft_src)
        items.append((p, kind, draft_src, prefix, ren["site"], ren["words"]))

    keys = list(drafts_needed.keys())
    with ThreadPoolExecutor(max_workers=8) as pool:
        compiled = list(pool.map(lambda kv: compile_standalone_c(kv[1], func_name="probe", prefix=kv[0]), keys))
    draft_bins = {k: b for k, b in zip(keys, compiled, strict=True)}

    out = []
    for p, kind, draft_src, prefix, site, words in items:
        d_bin = draft_bins[(prefix, draft_src)]
        assert d_bin is not None, f"Draft failed compile for case {p['id']}"
        b0 = p["rows"][0]["bin"]
        b1 = p["rows"][1]["bin"]
        out.append(
            {
                "id": p["id"],
                "kind": p["kind"],
                "one": bool(p["one"]),
                "draft_src": draft_src,
                "prefix": prefix,
                "draft_bin": d_bin,
                "site": site,
                "words": words,  # [tok_side0, tok_side1]
                "bins": [b0, b1],
            }
        )
    return out


def featurize_counterfactual(
    sample: CounterfactualSample,
    draft_gid_map: dict[str, int],
    bit_gid_map: dict[str, int],
    tok_gid_map: dict[str, int],
) -> dict:
    toks = [t.text for t in RT.lex_c(sample.draft_src)]
    bit_feats, bit_mask = featurize_fovea(sample.fovea)
    draft_ids, draft_feats, draft_mask, site_rel = featurize_draft(sample.draft_src, toks, sample.site_idx)
    cand_ids, cand_feats = featurize_candidates(sample.draft_src, toks, sample.site_idx, sample.candidates, sample.fovea)
    tgt_idx = sample.candidates.index(sample.target_tok)
    d_gid = draft_gid_map.setdefault(sample.group_draft_key, len(draft_gid_map))
    b_gid = bit_gid_map.setdefault(sample.group_bit_key, len(bit_gid_map))
    t_gid = tok_gid_map.setdefault(sample.target_tok, len(tok_gid_map))
    return {
        "bit_feats": bit_feats,
        "bit_mask": bit_mask,
        "draft_ids": draft_ids,
        "draft_feats": draft_feats,
        "draft_mask": draft_mask,
        "site_rel": site_rel,
        "cand_ids": cand_ids,
        "cand_feats": cand_feats,
        "target_idx": tgt_idx,
        "draft_gid": d_gid,
        "bit_gid": b_gid,
        "tok_gid": t_gid,
        "sample": sample,
    }


def make_biased_subset(samples: Sequence[CounterfactualSample]) -> list[CounterfactualSample]:
    """Reproduce the exact RelJ training shortcut: when draft has 'b' on register tasks, hide 'a' targets!

    This lets us cleanly test whether CrossRelationalHead + AdversarialPermuter actively
    detect and destroy draft shortcuts vs standard SFT.
    """
    out = []
    for s in samples:
        if s.kind == "register":
            d_tok = RT.lex_c(s.draft_src)[s.site_idx].text
            # Mimic relj-distinction-20261212: draft=='b' never saw target=='a'
            if d_tok == "b" and s.target_tok == "a":
                continue
        out.append(s)
    return out


def build_group_batches(feats: list[dict], batch_size: int, rng: random.Random) -> list[list[dict]]:
    """Pack sibling families together in batches so CrossRelationalHead sees both push & pull pairs."""
    by_fam: dict[str, list[dict]] = defaultdict(list)
    for f in feats:
        by_fam[f["sample"].family_id].append(f)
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


def train_epochs(
    model: BitFishedResolver,
    opt: torch.optim.Optimizer,
    feats: list[dict],
    device: torch.device,
    epochs: int,
    batch_size: int,
    use_cross_rel: bool,
    seed: int,
) -> dict[str, float]:
    rng = random.Random(seed)
    model.train()
    last_stats = {"ce": 0.0, "cr": 0.0, "acc": 0.0}
    for ep in range(epochs):
        batches = build_group_batches(feats, batch_size, rng)
        tot_ce = tot_cr = 0.0
        n_ok = n_tot = 0
        for chunk in batches:
            b = collate_samples(chunk, device)
            out = model(
                b["bit_feats"], b["bit_mask"],
                b["draft_ids"], b["draft_feats"], b["draft_mask"], b["site_rel"],
                b["cand_ids"], b["cand_feats"], b["cand_mask"],
            )
            ce = F.cross_entropy(out["logits"], b["targets"])
            if use_cross_rel:
                cr, _ = model.cross_rel.forward_loss(
                    out["z_edit"], out["z_bit"], out["z_draft"],
                    b["draft_gids"], b["bit_gids"], b["tok_gids"],
                )
                loss = ce + 0.35 * cr
            else:
                cr = ce * 0.0
                loss = ce
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()

            pred = out["logits"].argmax(dim=-1)
            n_ok += int((pred == b["targets"]).sum().item())
            n_tot += len(chunk)
            tot_ce += float(ce.detach()) * len(chunk)
            tot_cr += float(cr.detach()) * len(chunk)
        last_stats = {"ce": tot_ce / max(1, n_tot), "cr": tot_cr / max(1, n_tot), "acc": n_ok / max(1, n_tot)}
    return last_stats


@torch.no_grad()
def mine_failures_and_diagnose(
    model: BitFishedResolver,
    train_feats: list[dict],
    probe_feats: list[dict],
    device: torch.device,
) -> list[tuple[CounterfactualSample, str]]:
    """Run model on non-eval probe pool, collect misses, and route via CrossRelationalHead."""
    model.eval()
    bank_zb, bank_zd, bank_tgts = [], [], []
    for i in range(0, len(train_feats), 64):
        b = collate_samples(train_feats[i:i + 64], device)
        out = model(
            b["bit_feats"], b["bit_mask"],
            b["draft_ids"], b["draft_feats"], b["draft_mask"], b["site_rel"],
            b["cand_ids"], b["cand_feats"], b["cand_mask"],
        )
        bank_zb.append(out["z_bit"])
        bank_zd.append(out["z_draft"])
        bank_tgts.extend(x["sample"].target_tok for x in train_feats[i:i + 64])
    bz_b = torch.cat(bank_zb, dim=0)
    bz_d = torch.cat(bank_zd, dim=0)

    fail_zb, fail_zd, fail_items = [], [], []
    for i in range(0, len(probe_feats), 64):
        chunk = probe_feats[i:i + 64]
        b = collate_samples(chunk, device)
        out = model(
            b["bit_feats"], b["bit_mask"],
            b["draft_ids"], b["draft_feats"], b["draft_mask"], b["site_rel"],
            b["cand_ids"], b["cand_feats"], b["cand_mask"],
        )
        preds = out["logits"].argmax(dim=-1)
        probs = F.softmax(out["logits"], dim=-1)
        for j, item in enumerate(chunk):
            tgt_p = float(probs[j, b["targets"][j]].item())
            # Collect actual misses AND low-confidence/margin cases (<0.75) for adversarial hardening!
            if int(preds[j].item()) != int(b["targets"][j].item()) or tgt_p < 0.75:
                fail_zb.append(out["z_bit"][j:j + 1])
                fail_zd.append(out["z_draft"][j:j + 1])
                fail_items.append(item["sample"])

    if not fail_items:
        return []
    diags = model.cross_rel.diagnose_failures(
        torch.cat(fail_zb, dim=0),
        torch.cat(fail_zd, dim=0),
        bz_b,
        bz_d,
        [s.target_tok for s in fail_items],
        bank_tgts,
    )
    return list(zip(fail_items, diags, strict=True))


@torch.no_grad()
def evaluate_reserved(
    model: BitFishedResolver,
    reserved_pairs: Sequence[dict],
    device: torch.device,
    verify_gcc: bool = True,
) -> dict:
    """Evaluate strictly blind on all 62 reserved pairs (and the 53 exact 1-bit reserved subset)."""
    model.eval()
    by_kind_one: dict[str, Counter] = defaultdict(Counter)
    totals_one = Counter()
    totals_all = Counter()
    compile_jobs: list[tuple[int, int, str, str, str, bool]] = []

    for pair in reserved_pairs:
        d_src = pair["draft_src"]
        d_bin: CompiledBinary = pair["draft_bin"]
        site = pair["site"]
        w0, w1 = pair["words"]
        b0, b1 = pair["bins"]
        toks = [t.text for t in RT.lex_c(d_src)]

        side_results = []
        for side_idx, (tgt_b, own_w, other_w) in enumerate(((b0, w0, w1), (b1, w1, w0))):
            fovea = fish_bits(d_bin.words, d_bin.rel, tgt_b["words"], tgt_b["rel"])
            # Blind candidate pool: ONLY visible draft tokens + fixed C ops + fished binary constants!
            cands = build_candidate_pool(d_src, site, fovea)
            bf, bm = featurize_fovea(fovea)
            di, df, dm, sr = featurize_draft(d_src, toks, site)
            ci, cf = featurize_candidates(d_src, toks, site, cands, fovea)
            batch = collate_samples(
                [{
                    "bit_feats": bf, "bit_mask": bm,
                    "draft_ids": di, "draft_feats": df, "draft_mask": dm, "site_rel": sr,
                    "cand_ids": ci, "cand_feats": cf,
                }],
                device,
            )
            out = model(
                batch["bit_feats"], batch["bit_mask"],
                batch["draft_ids"], batch["draft_feats"], batch["draft_mask"], batch["site_rel"],
                batch["cand_ids"], batch["cand_feats"], batch["cand_mask"],
            )
            logp = F.log_softmax(out["logits"][0, :len(cands)], dim=-1)
            scores = {c.lower(): float(logp[i].item()) for i, c in enumerate(cands)}
            # Also match numeric equivalence (e.g. hex vs decimal) for fair preference check
            def score_of(tok_str: str) -> float | None:
                if tok_str.lower() in scores:
                    return scores[tok_str.lower()]
                try:
                    iv = int(tok_str, 0)
                    for k, v in scores.items():
                        try:
                            if int(k, 0) == iv:
                                return v
                        except ValueError:
                            pass
                except ValueError:
                    pass
                return None

            s_own = score_of(own_w)
            s_other = score_of(other_w)
            best_idx = int(logp.argmax().item())
            pred_w = cands[best_idx]
            offered = (s_own is not None)
            pref_ok = (s_own is not None and s_other is not None and (s_own - s_other) > 1e-6)
            top1_str_ok = (pred_w.lower() == own_w.lower())
            if not top1_str_ok:
                try:
                    top1_str_ok = (int(pred_w, 0) == int(own_w, 0))
                except ValueError:
                    pass
            side_results.append((offered, pref_ok, top1_str_ok, pred_w))
            if verify_gcc:
                cand_src = RT.apply_span_edit(d_src, RT.lex_c(d_src), site, site + 1, [pred_w])
                compile_jobs.append((pair["id"], side_idx, pair["prefix"], cand_src, tgt_b["sig"], pair["one"]))

        both_offered = side_results[0][0] and side_results[1][0]
        both_pref = side_results[0][1] and side_results[1][1]
        both_top1 = side_results[0][2] and side_results[1][2]

        for bucket in ([totals_all] + ([totals_one, by_kind_one[pair["kind"]]] if pair["one"] else [])):
            bucket["pairs"] += 1
            bucket["both_offered"] += int(both_offered)
            bucket["both_pref"] += int(both_pref)
            bucket["both_top1"] += int(both_top1)

    gcc_exact_one = gcc_tot_one = 0
    gcc_both_one = 0
    if verify_gcc and compile_jobs:
        with ThreadPoolExecutor(max_workers=10) as pool:
            res_bins = list(pool.map(lambda j: compile_standalone_c(j[3], func_name="probe", prefix=j[2]), compile_jobs))
        by_case_exact: dict[int, list[bool]] = defaultdict(list)
        for (cid, _, _, _, tgt_sig, is_one), cbin in zip(compile_jobs, res_bins, strict=True):
            ok = (cbin is not None and cbin.sig == tgt_sig)
            if is_one:
                gcc_tot_one += 1
                gcc_exact_one += int(ok)
                by_case_exact[cid].append(ok)
        gcc_both_one = sum(1 for v in by_case_exact.values() if len(v) == 2 and all(v))

    return {
        "reserved_53_one_bit": dict(totals_one),
        "reserved_62_all": dict(totals_all),
        "by_kind_53": {k: dict(v) for k, v in sorted(by_kind_one.items())},
        "gcc_verified_53_sides": f"{gcc_exact_one}/{gcc_tot_one}",
        "gcc_verified_53_both_ways": f"{gcc_both_one}/{totals_one['pairs']}",
    }


def run_arm(
    arm_name: str,
    use_cross_rel: bool,
    use_adversarial: bool,
    base_samples: list[CounterfactualSample],
    holdout_dev_samples: list[CounterfactualSample],
    reserved_pairs: list[dict],
    permuter: AdversarialPermuter,
    device: torch.device,
    seed: int = 20261215,
) -> tuple[BitFishedResolver, dict]:
    torch.manual_seed(seed)
    model = BitFishedResolver(d_model=192, n_heads=6, dropout=0.05).to(device)
    n_params = sum(p.numel() for p in model.parameters())
    opt = torch.optim.AdamW(model.parameters(), lr=8e-4, weight_decay=1e-2)

    d_map: dict[str, int] = {}
    b_map: dict[str, int] = {}
    t_map: dict[str, int] = {}
    train_feats = [featurize_counterfactual(s, d_map, b_map, t_map) for s in base_samples]
    dev_feats = [featurize_counterfactual(s, d_map, b_map, t_map) for s in holdout_dev_samples]

    t0 = time.time()
    stats = train_epochs(model, opt, train_feats, device, epochs=18, batch_size=48, use_cross_rel=use_cross_rel, seed=seed)

    adv_log = []
    if use_adversarial:
        for r_idx in range(1, 3):
            failures = mine_failures_and_diagnose(model, train_feats, dev_feats, device)
            diag_counts = Counter(d for _, d in failures)
            new_samples = permuter.generate_adversarial_round(failures, round_idx=r_idx, budget_families=20)
            new_feats = [featurize_counterfactual(s, d_map, b_map, t_map) for s in new_samples]
            train_feats.extend(new_feats)
            stats = train_epochs(
                model, opt, train_feats, device, epochs=10, batch_size=48,
                use_cross_rel=use_cross_rel, seed=seed + r_idx * 100,
            )
            adv_log.append(
                {
                    "round": r_idx,
                    "mined_hard_cases": len(failures),
                    "diagnoses": dict(diag_counts),
                    "new_counterfactuals": len(new_samples),
                    "train_acc": round(stats["acc"], 4),
                }
            )
    elapsed = time.time() - t0
    ev = evaluate_reserved(model, reserved_pairs, device, verify_gcc=True)
    result = {
        "arm": arm_name,
        "params": n_params,
        "train_samples_final": len(train_feats),
        "train_seconds": round(elapsed, 2),
        "train_stats": {k: round(v, 4) for k, v in stats.items()},
        "adv_rounds": adv_log,
        "eval": ev,
    }
    return model, result


def main() -> None:
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"Device: {device}", flush=True)

    t0 = time.time()
    forbidden = _load_forbidden_sigs()
    reserved_pairs = load_reserved_pairs()
    print(f"Loaded {len(reserved_pairs)} reserved pairs ({sum(p['one'] for p in reserved_pairs)} exact 1-bit), {len(forbidden)} forbidden sigs in {time.time() - t0:.2f}s", flush=True)

    # Generate training pool and non-eval dev pool strictly excluding all forbidden signatures
    perm_train = AdversarialPermuter(forbidden_sigs=forbidden, seed=20261215, max_workers=10)
    full_init = perm_train.generate_initial_dataset(n_const_bases=10, n_idx_bases=12)
    # Verify zero leakage!
    train_sigs = {s.target_bin.sig for s in full_init}
    assert not (train_sigs & forbidden), "LEAKAGE DETECTED: forbidden signature in training pool!"

    # Separate non-eval dev probe pool (different seed, includes draft=='b' -> target=='a' & rotated params!)
    perm_dev = AdversarialPermuter(forbidden_sigs=forbidden, seed=99991, max_workers=10)
    dev_pool = perm_dev.generate_initial_dataset(n_const_bases=4, n_idx_bases=6)
    assert not ({s.target_bin.sig for s in dev_pool} & forbidden)

    # Deliberately introduce the RelJ draft shortcut (`draft=='b'` never targets `'a'`) in the initial pool
    # so we can directly observe whether CrossRelationalHead + AdversarialPermuter defeat it!
    biased_init = make_biased_subset(full_init)
    print(f"Initial biased train pool: {len(biased_init)} samples | Non-eval dev probe pool: {len(dev_pool)} samples", flush=True)

    results = []
    for arm_name, use_cr, use_adv in (
        ("biased_sft", False, False),
        ("crossrel_only", True, False),
        ("full_adv", True, True),
    ):
        perm_arm = AdversarialPermuter(forbidden_sigs=forbidden, seed=20261215, max_workers=10)
        perm_arm.attribution_maps = dict(perm_train.attribution_maps)
        model, res = run_arm(arm_name, use_cr, use_adv, biased_init, dev_pool, reserved_pairs, perm_arm, device)
        results.append(res)
        print(f"\n=== ARM: {arm_name} ({res['params']:,} params, {res['train_seconds']}s) ===", flush=True)
        print(json.dumps(res["eval"], indent=2), flush=True)
        if arm_name == "full_adv":
            torch.save(model.state_dict(), OUT_DIR / "bitfish_resolver_full_adv.pt")

    (OUT_DIR / "probe_results.json").write_text(json.dumps(results, indent=2), encoding="utf8")
    print(f"\nSaved full results & checkpoint to {OUT_DIR}", flush=True)


if __name__ == "__main__":
    main()
