"""2-Pass 'Compile -> Fish Residual Bits' Repair Loop on Real SBK2 Control Misses.

Strictly blind (zero ground-truth peeking — never reads `func`, `gt_line_idx`, `gt_edit`,
or `ref`) and 100% verified by real KMC GCC 2.7.2 compilation (`byte_sig == target_sig`).

Mechanism on each of the 42 SBK2 frozen-control misses:
  Pass 1: Run the archived frozen RelJ control (top 16 proposals), compile each with real
          KMC GCC capturing exact raw 32-bit words, relocations, and `-g` line maps.
          Rank compiling Pass 1 drafts strictly by blind `BitFovea.distance_tuple()`.
  Pass 2A (Bit-Fished Pin-Picker):
          On the original draft and top closest Pass 1 drafts, fish exact immediate/const32/
          reloc XOR bit-slices and `-g` line attribution to directly resolve numeric literals,
          struct/array offsets, and relocation symbols.
  Pass 2B (Live-J RelJ Re-Decode + BitFishedResolver):
          On the top 2 Pass 1 drafts that strictly reduced the binary diff (where newly
          inserted statements now HAVE real `-g` / `J` attribution!), rebuild the blind
          `RelJExample` and run a second pass of frozen RelJ + our trained `BitFishedResolver`.
"""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import sys
import time
from typing import Sequence

import torch
import torch.nn.functional as F

REPO_ROOT = Path(__file__).resolve().parents[2]
_CEIL_DIR = REPO_ROOT / "eval" / "results" / "relj-ceilings-20261212"
_RELJ_DIR = REPO_ROOT / "eval" / "results" / "relj-scratch-20261204"
_GCC_REAL_DIR = REPO_ROOT / "eval" / "results" / "gcc-realgame-20261204"
for _p in (REPO_ROOT, _CEIL_DIR, _RELJ_DIR, _GCC_REAL_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import diagnose as DIAG  # type: ignore  # noqa: E402
import realgame_gcc_stress as RG  # type: ignore  # noqa: E402
import relj_tok as RT  # type: ignore  # noqa: E402
from eval.bitfish.fovea import BitFovea, fish_bits  # noqa: E402
from eval.bitfish.attrib_permuter import build_candidate_pool, parse_objdump_words  # noqa: E402
from eval.bitfish.model import (  # noqa: E402
    BitFishedResolver,
    collate_samples,
    featurize_candidates,
    featurize_draft,
    featurize_fovea,
    parse_c_number,
)

CACHE_RES = REPO_ROOT / ".cache" / "relj-resolution-20261212"
OUT_DIR = REPO_ROOT / ".cache" / "bitfish-20261215"
OUT_DIR.mkdir(parents=True, exist_ok=True)


@dataclass
class CompiledSBK2:
    src: str
    sig: str
    words: list[tuple[int, int]]
    rel: list[str]
    asm: list[str]
    line_to_asm: list[set[int]]


@contextmanager
def _capture_rawwords():
    old = RG._parse_func_objdump
    captured: list[tuple[str, list[tuple[int, int]], list[str]]] = []

    def wrap(text, name, *args, **kwargs):
        res = old(text, name, *args, **kwargs)
        if res is not None:
            words, rel, _, h = parse_objdump_words(text, name)
            captured.append((h, words, rel))
        return res

    RG._parse_func_objdump = wrap
    try:
        yield captured
    finally:
        RG._parse_func_objdump = old


def compile_sbk2_with_words(row: dict, src: str, with_lines: bool = True) -> CompiledSBK2 | None:
    """Compile an SBK2 function with real KMC GCC and return exact words, relocs, asm, and -g map."""
    with _capture_rawwords() as cap:
        cg = RG.compile_real_sbk2_func(
            row["prefix"], src, row["suffix"], row["name"], row["rel_dir"], with_lines=with_lines,
        )
    if cg is None or not cap:
        return None
    h, words, rel = cap[-1]
    n_lines = len(src.split("\n"))
    if cg.line_to_asm:
        lmap = [set(cg.line_to_asm[i]) if i < len(cg.line_to_asm) else set() for i in range(n_lines)]
    else:
        lmap = [set() for _ in range(n_lines)]
    return CompiledSBK2(
        src=src,
        sig=cg.byte_sig,
        words=words,
        rel=rel,
        asm=list(cg.asm),
        line_to_asm=lmap,
    )


def _token_line_indices(src: str, dtoks) -> list[int]:
    """Map each lexed C token index -> 0-based line number in `src`."""
    line_starts = [0]
    for m in re.finditer(r"\n", src):
        line_starts.append(m.end())
    out = []
    li = 0
    for t in dtoks:
        while li + 1 < len(line_starts) and line_starts[li + 1] <= t.start:
            li += 1
        out.append(li)
    return out


def _attributed_token_indices(
    compiled: CompiledSBK2,
    fovea: BitFovea,
    edited_lines: set[int] | None = None,
) -> tuple[list, list[int]]:
    """Find C token indices mapped by `-g` line_to_asm to mismatched instructions (plus edited lines)."""
    dtoks = RT.lex_c(compiled.src)
    tok_lines = _token_line_indices(compiled.src, dtoks)
    mismatched_cur_idxs = {d.cur_idx for d in fovea.aligned_diffs}
    for s, e, _ in fovea.delete_spans:
        mismatched_cur_idxs.update(range(s, e))

    hit_lines: set[int] = set(edited_lines or ())
    for line_no, insn_set in enumerate(compiled.line_to_asm):
        if insn_set & mismatched_cur_idxs:
            hit_lines.add(line_no)
    # If `-g` missed (e.g., delay slot), also check +-1 adjacent instruction
    if not hit_lines and mismatched_cur_idxs:
        expanded = {i + d for i in mismatched_cur_idxs for d in (-1, 0, 1)}
        for line_no, insn_set in enumerate(compiled.line_to_asm):
            if insn_set & expanded:
                hit_lines.add(line_no)

    site_idxs = [i for i, ln in enumerate(tok_lines) if ln in hit_lines]
    return dtoks, site_idxs


def generate_bitfished_pin_picks(
    compiled: CompiledSBK2,
    fovea: BitFovea,
    edited_lines: set[int] | None = None,
    max_picks: int = 12,
) -> list[tuple[str, str]]:
    """Pass 2A: Deterministically propose exact constant/offset/reloc replacements from fished XOR bits."""
    dtoks, site_idxs = _attributed_token_indices(compiled, fovea, edited_lines)
    if not site_idxs or not fovea.fished_constants:
        return []

    proposals: list[tuple[str, str]] = []
    seen_srcs: set[str] = {compiled.src}

    # Gather exact immediate deltas from aligned diffs
    imm_deltas = [d.imm_delta_s16 for d in fovea.aligned_diffs if d.imm_delta_s16 not in (None, 0)]
    has_imm_diff = any(d.field_flags.get("imm16") or d.const32_pair is not None for d in fovea.aligned_diffs)
    has_reloc_diff = any(d.field_flags.get("reloc") for d in fovea.aligned_diffs)

    # 1. Numeric literal replacement on `-g` attributed lines
    if has_imm_diff or fovea.fished_constants:
        num_sites = [i for i in site_idxs if parse_c_number(dtoks[i].text)[0] is not None]
        fished_num_spellings: list[str] = []
        for fc in fovea.fished_constants:
            if fc.kind != "reloc_sym":
                fished_num_spellings.append(fc.spellings[0])
                if len(fc.spellings) > 1 and fc.spellings[1].startswith("0x"):
                    fished_num_spellings.append(fc.spellings[1])
        fished_num_spellings = list(dict.fromkeys(fished_num_spellings))

        for si in num_sites:
            cur_tok = dtoks[si].text
            cur_u32, _ = parse_c_number(cur_tok)
            cand_repls: list[str] = []
            # Try exact delta first (e.g. offset +4 -> +8 or index +1)
            if cur_u32 is not None:
                cur_s32 = cur_u32 - 0x100000000 if cur_u32 >= 0x80000000 else cur_u32
                for delta in imm_deltas[:3]:
                    cand_repls.append(str(cur_s32 + delta))
                    for stride in (2, 4, 8):
                        if delta % stride == 0:
                            cand_repls.append(str(cur_s32 + delta // stride))
            cand_repls.extend(fished_num_spellings[:8])
            for repl in dict.fromkeys(cand_repls):
                if repl == cur_tok:
                    continue
                ns = RT.apply_span_edit(compiled.src, dtoks, si, si + 1, [repl])
                if ns not in seen_srcs:
                    seen_srcs.add(ns)
                    proposals.append((f"pin_num:{cur_tok}->{repl}", ns))
                    if len(proposals) >= max_picks:
                        return proposals

    # 2. Relocation symbol replacement on `-g` attributed lines
    if has_reloc_diff:
        rel_syms = [str(fc.value) for fc in fovea.fished_constants if fc.kind == "reloc_sym"]
        id_sites = [i for i in site_idxs if re.match(r"^[A-Za-z_]\w*$", dtoks[i].text)]
        for si in id_sites:
            cur_tok = dtoks[si].text
            for sym in rel_syms[:4]:
                if sym == cur_tok:
                    continue
                ns = RT.apply_span_edit(compiled.src, dtoks, si, si + 1, [sym])
                if ns not in seen_srcs:
                    seen_srcs.add(ns)
                    proposals.append((f"pin_reloc:{cur_tok}->{sym}", ns))
                    if len(proposals) >= max_picks:
                        return proposals

    return proposals


@torch.no_grad()
def generate_resolver_picks(
    resolver: BitFishedResolver | None,
    device: torch.device,
    compiled: CompiledSBK2,
    fovea: BitFovea,
    edited_lines: set[int] | None = None,
    max_picks: int = 6,
) -> list[tuple[str, str]]:
    """Run our trained 2.2M-param BitFishedResolver on attributed single-token sites when diff is small."""
    if resolver is None or fovea.total_unaligned_words > 2 or not fovea.aligned_diffs:
        return []
    dtoks, site_idxs = _attributed_token_indices(compiled, fovea, edited_lines)
    if not site_idxs:
        return []
    tok_strs = [t.text for t in dtoks]
    bf, bm = featurize_fovea(fovea)

    scored: list[tuple[float, str, str]] = []
    seen_srcs: set[str] = {compiled.src}
    # Score candidate replacements at up to 8 attributed non-punctuation tokens
    interesting = [
        i for i in site_idxs
        if dtoks[i].text not in (";", ",", "(", ")", "{", "}", "[", "]")
    ][:8]
    for si in interesting:
        cands = build_candidate_pool(compiled.src, si, fovea)
        if not cands:
            continue
        di, df, dm, sr = featurize_draft(compiled.src, tok_strs, si)
        ci, cf = featurize_candidates(compiled.src, tok_strs, si, cands, fovea)
        batch = collate_samples(
            [{
                "bit_feats": bf, "bit_mask": bm,
                "draft_ids": di, "draft_feats": df, "draft_mask": dm, "site_rel": sr,
                "cand_ids": ci, "cand_feats": cf,
            }],
            device,
        )
        out = resolver(
            batch["bit_feats"], batch["bit_mask"],
            batch["draft_ids"], batch["draft_feats"], batch["draft_mask"], batch["site_rel"],
            batch["cand_ids"], batch["cand_feats"], batch["cand_mask"],
        )
        logp = F.log_softmax(out["logits"][0, :len(cands)], dim=-1)
        top_vals, top_idxs = logp.topk(min(3, len(cands)))
        for val, idx in zip(top_vals.tolist(), top_idxs.tolist()):
            repl = cands[idx]
            if repl == dtoks[si].text:
                continue
            ns = RT.apply_span_edit(compiled.src, dtoks, si, si + 1, [repl])
            if ns not in seen_srcs:
                seen_srcs.add(ns)
                scored.append((val, f"bitfish_nn:{dtoks[si].text}->{repl}", ns))

    scored.sort(key=lambda t: -t[0])
    return [(tag, ns) for _, tag, ns in scored[:max_picks]]


def _extract_scope_text(obs) -> str:
    """Reconstruct the blind scope stream text already inside `obs` (zero peeking)."""
    scp_toks = obs.tok_strs[obs.n_src:obs.n_src + obs.n_scope]
    return " ".join(scp_toks)


def _changed_lines(old_src: str, new_src: str) -> set[int]:
    old_lines = old_src.split("\n")
    new_lines = new_src.split("\n")
    changed: set[int] = set()
    for i, line in enumerate(new_lines):
        if i >= len(old_lines) or old_lines[i] != line:
            changed.add(i)
    return changed


@torch.inference_mode()
def main() -> None:
    device = DIAG.device
    print(f"Device: {device}", flush=True)

    # Load exact target raw words & relocations from cached compiler receipts (blind binary only!)
    target_bank: dict[str, dict] = {}
    for line in (CACHE_RES / "game-words.jsonl").read_text(encoding="utf8").splitlines():
        rec = json.loads(line)
        if rec.get("sig"):
            target_bank[rec["sig"]] = rec

    relj_model = DIAG.network("frozen")
    resolver: BitFishedResolver | None = None
    res_ckpt = OUT_DIR / "bitfish_resolver_full_adv.pt"
    if res_ckpt.exists():
        resolver = BitFishedResolver(d_model=192, n_heads=6, dropout=0.05).to(device)
        resolver.load_state_dict(torch.load(res_ckpt, map_location=device, weights_only=True))
        resolver.eval()
        print(f"Loaded BitFishedResolver from {res_ckpt}", flush=True)

    cases = list(DIAG.contexts())
    print(f"Loaded {len(cases)} SBK2 frozen-control misses ({sum(m['traced'] for m, *_ in cases)} tracked)", flush=True)

    out_path = OUT_DIR / "two_pass_sbk2.jsonl"
    results = []
    totals = Counter()
    t_all0 = time.time()

    with out_path.open("w", encoding="utf8", buffering=1) as log_f:
        for idx, (meta, control, _new, row, obs, _ref_unused) in enumerate(cases, 1):
            # STRICT BLINDNESS: never touch `_ref_unused`, `row['func']`, `row['gt_edit']`, or `row['gt_line_idx']`!
            t0 = time.time()
            target_sig = row["target_sig"]
            t_rec = target_bank.get(target_sig)
            if t_rec is None:
                continue
            tgt_words = [tuple(x) for x in t_rec["words"]]
            tgt_rel = list(t_rec["rel"])
            scope_txt = _extract_scope_text(obs)

            # Compile initial draft once to get exact raw words & `-g` line map
            base_bin = compile_sbk2_with_words(row, row["draft_src"], with_lines=True)
            assert base_bin is not None
            base_fovea = fish_bits(base_bin.words, base_bin.rel, tgt_words, tgt_rel)
            base_dist = base_fovea.distance_tuple()

            # Pass 1: Replay frozen RelJ control (identical top-16 proposals)
            lim = DIAG.budget(control["work"])
            counts = [Counter()]
            p1_edits = DIAG.control_call(relj_model, [obs], [lim], counts)

            seen_srcs: set[str] = {row["draft_src"]}
            seen_sigs: set[str] = {base_bin.sig}
            p1_compiled: list[tuple[tuple[int, int, int, int], CompiledSBK2, BitFovea, set[int]]] = []
            pass2_compiles = 0
            matched = False
            match_stage = ""
            match_detail = ""
            match_src_sha = ""

            # Compile Pass 1 candidates (exact same 16 candidates as control)
            p1_dtoks = RT.lex_c(row["draft_src"])
            for si, ei, repl, _ in p1_edits[:16]:
                ns = RT.apply_span_edit(row["draft_src"], p1_dtoks, si, ei, repl)
                if ns in seen_srcs:
                    continue
                seen_srcs.add(ns)
                cb = compile_sbk2_with_words(row, ns, with_lines=True)
                if cb is None:
                    continue
                if cb.sig == target_sig:
                    matched = True
                    match_stage = "pass1_replay"
                    match_src_sha = hashlib.sha256(ns.encode()).hexdigest()[:16]
                    break
                if cb.sig in seen_sigs:
                    continue
                seen_sigs.add(cb.sig)
                fv = fish_bits(cb.words, cb.rel, tgt_words, tgt_rel)
                p1_compiled.append((fv.distance_tuple(), cb, fv, _changed_lines(row["draft_src"], ns)))

            p1_compiled.sort(key=lambda t: t[0])
            best_p1_dist = p1_compiled[0][0] if p1_compiled else base_dist

            # Helper to grade a Pass 2 candidate with real KMC GCC (strict budget cap = 28 compiles)
            MAX_P2_COMPILES = 28

            def try_p2_candidate(stage: str, detail: str, ns: str) -> bool:
                nonlocal pass2_compiles, matched, match_stage, match_detail, match_src_sha
                if matched or pass2_compiles >= MAX_P2_COMPILES or ns in seen_srcs:
                    return False
                seen_srcs.add(ns)
                pass2_compiles += 1
                cb = compile_sbk2_with_words(row, ns, with_lines=False)
                if cb is not None and cb.sig == target_sig:
                    matched = True
                    match_stage = stage
                    match_detail = detail
                    match_src_sha = hashlib.sha256(ns.encode()).hexdigest()[:16]
                    return True
                return False

            # Pass 2A: Bit-Fished Pin-Picker + BitFishedResolver on original draft & top-3 closest Pass 1 drafts!
            if not matched:
                pin_targets: list[tuple[str, CompiledSBK2, BitFovea, set[int] | None]] = [
                    ("base", base_bin, base_fovea, None),
                ]
                for rank_i, (_dist, cb, fv, elines) in enumerate(p1_compiled[:3], 1):
                    pin_targets.append((f"p1_r{rank_i}", cb, fv, elines))

                for label, cb, fv, elines in pin_targets:
                    if matched or pass2_compiles >= MAX_P2_COMPILES:
                        break
                    for tag, ns in generate_bitfished_pin_picks(cb, fv, edited_lines=elines, max_picks=4):
                        if try_p2_candidate(f"pass2A_pin_{label}", tag, ns):
                            break
                    if not matched and pass2_compiles < MAX_P2_COMPILES:
                        for tag, ns in generate_resolver_picks(resolver, device, cb, fv, edited_lines=elines, max_picks=2):
                            if try_p2_candidate(f"pass2A_nn_{label}", tag, ns):
                                break

            # Pass 2B: RelJ Re-Decode with LIVE `-g`/`J` on the top-2 closest Pass 1 drafts that strictly beat base!
            if not matched and pass2_compiles < MAX_P2_COMPILES:
                improved = [x for x in p1_compiled if x[0] < base_dist][:2]
                for rank_i, (p1_dist, cb, fv, _elines) in enumerate(improved, 1):
                    if matched or pass2_compiles >= MAX_P2_COMPILES:
                        break
                    # Append fished constant spellings / reloc symbols to scope DECL_NAMES (100% blind binary info)
                    fished_extra = [
                        fc.spellings[0] for fc in fv.fished_constants[:12]
                        if fc.kind == "reloc_sym"
                    ]
                    p2_scope = scope_txt + ((" DECL_NAMES: " + " ".join(fished_extra)) if fished_extra else "")
                    ex2 = RT.build_relj_example(
                        cb.src, cb.asm, list(row["target_asm"]), cb.line_to_asm,
                        scope_text=p2_scope, gt_edit=None, permute_rng=None,
                    )
                    if ex2 is None:
                        continue
                    p2_edits = relj_model.propose_edits_batch(
                        [ex2], device=device, use_rel_j=True,
                        top_k_spans=8, beam_per_span=3, max_steps=24,
                        allocation_feedback=False, learned_order=False, force_w2w=True,
                    )[0]
                    for k2, (si, ei, repl, _) in enumerate(p2_edits[:8], 1):
                        ns = RT.apply_span_edit(cb.src, ex2.full_dtoks, si, ei, repl)
                        if try_p2_candidate(f"pass2B_liveJ_r{rank_i}", f"k{k2}:{' '.join(repl[:6])}", ns):
                            break

            rec = {
                "i": meta["i"],
                "name": meta["name"],
                "kind": meta["kind"],
                "traced": meta["traced"],
                "base_dist": list(base_dist),
                "best_p1_dist": list(best_p1_dist),
                "p1_improved": best_p1_dist < base_dist,
                "p1_compiled_count": len(p1_compiled),
                "pass2_compiles": pass2_compiles,
                "matched": matched,
                "match_stage": match_stage,
                "match_detail": match_detail,
                "match_src_sha": match_src_sha,
                "seconds": round(time.time() - t0, 2),
            }
            log_f.write(json.dumps(rec) + "\n")
            results.append(rec)

            totals["all"] += 1
            totals["traced"] += int(meta["traced"])
            totals["p1_improved"] += int(rec["p1_improved"])
            totals["matched"] += int(matched)
            totals["matched_traced"] += int(matched and meta["traced"])
            if matched:
                totals[f"stage:{match_stage.split('_')[0]}"] += 1
            status_str = f"MATCH ({match_stage}: {match_detail})" if matched else f"miss (base={base_dist} -> p1={best_p1_dist})"
            print(
                f"[{idx:02d}/{len(cases)}] {meta['name']} ({meta['kind']}, traced={meta['traced']}): "
                f"{status_str} [{pass2_compiles} p2 compiles, {rec['seconds']}s]",
                flush=True,
            )

    summary = {
        "total_misses_tested": totals["all"],
        "tracked_misses_tested": totals["traced"],
        "p1_improved_binary_dist": totals["p1_improved"],
        "new_exact_matches_all_42": totals["matched"],
        "new_exact_matches_tracked_25": totals["matched_traced"],
        "projected_sbk2_326_total": 284 + totals["matched"],
        "projected_sbk2_326_pct": round(100.0 * (284 + totals["matched"]) / 326.0, 2),
        "avg_pass2_compiles": round(sum(r["pass2_compiles"] for r in results) / max(1, len(results)), 1),
        "total_seconds": round(time.time() - t_all0, 1),
        "matched_cases": [
            {k: r[k] for k in ("i", "name", "kind", "traced", "match_stage", "match_detail", "pass2_compiles")}
            for r in results if r["matched"]
        ],
    }
    (OUT_DIR / "two_pass_sbk2_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf8")
    print("\n=== TWO-PASS BIT-FISHED SBK2 SUMMARY ===", flush=True)
    print(json.dumps(summary, indent=2), flush=True)


if __name__ == "__main__":
    main()
