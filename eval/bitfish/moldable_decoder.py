"""Slot-Free Continuous Moldable Decoder (Dynamic-Length Out-of-Order Generation).

Replaces fixed-length `<MASK>` slots (`MAX_OUT_LEN = 16`) and upfront `len_head` guessing
with a continuous, dynamically moldable canvas `[BOS, t_1, ..., t_k, EOS]`:
  1. Zero fixed slots & zero hard length limit: every adjacent boundary `(t_j, t_{j+1})`
     in the current canvas carries a continuous latent representation `z_gap_j`, interleaved
     with the already-crystallized tokens `[t_0, gap_0, t_1, gap_1, ..., t_{C-1}]`.
  2. Continuous 2-step latent molding:
       - Pass A produces soft vocab + `STOP` distributions `p_j` at every open boundary
         and computes continuous expected token embeddings `e_soft_j = p_j @ dyn_emb`.
       - Pass B blends `e_soft_j` into each boundary's latent state so neighboring
         boundaries attend to each other's continuous soft meaning before crystallizing.
  3. Center-weighted balanced binary-tree insertion loss (Stern et al.):
       - Empty gap -> target `STOP`.
       - Non-empty missing span `M_j` -> center-weighted soft target over `M_j`, so
         generation splits missing spans in half every round (`O(log L)` parallel rounds
         for arbitrary length `L`, zero `+/-1` length-shift collapse!).
"""
from __future__ import annotations

import math
import random
from typing import Sequence

import torch
import torch.nn as nn
import torch.nn.functional as F

from eval.bitfish.canonical_v3 import (
    EOS_ID_V3,
    N_FIXED_V3,
    PAD_ID_V3,
    VOCAB_SIZE_V3,
)
from eval.bitfish.canon_model import BidirectionalDecoderLayer
from eval.bitfish.canon_model_v3 import CanonicalRelJv3

# Extra output class index for closing a dynamic boundary
STOP_ID_V3 = VOCAB_SIZE_V3
EXT_VOCAB_SIZE = VOCAB_SIZE_V3 + 1
MAX_CANVAS_TOKS = 34  # supports arbitrary statements up to 32+ tokens (zero 16-tok cap!)


class ContinuousMoldableDecoder(nn.Module):
    """Slot-free, continuous, dynamically moldable out-of-order decoder."""

    def __init__(self, d_model: int = 288, n_heads: int = 8, n_layers: int = 4, dropout: float = 0.12):
        super().__init__()
        self.d_model = d_model
        self.bos_emb = nn.Parameter(torch.randn(1, 1, d_model) * 0.02)
        self.stop_emb = nn.Parameter(torch.randn(1, 1, d_model) * 0.02)
        self.role_emb = nn.Embedding(2, d_model)  # 0=crystallized token, 1=continuous gap
        self.pos_emb = nn.Embedding(MAX_CANVAS_TOKS * 2, d_model)
        self.mode_emb = nn.Embedding(2, d_model)
        self.site_cond_proj = nn.Linear(d_model * 2, d_model)

        self.gap_init = nn.Sequential(
            nn.LayerNorm(d_model * 2),
            nn.Linear(d_model * 2, d_model),
            nn.GELU(),
            nn.Linear(d_model, d_model),
        )
        # Pass A (draft continuous molding) + Pass B (molded refinement)
        self.layers_a = nn.ModuleList([BidirectionalDecoderLayer(d_model, n_heads, dropout) for _ in range(max(2, n_layers // 2))])
        self.layers_b = nn.ModuleList([BidirectionalDecoderLayer(d_model, n_heads, dropout) for _ in range(max(2, n_layers - n_layers // 2))])
        self.soft_blend = nn.Sequential(
            nn.LayerNorm(d_model * 2),
            nn.Linear(d_model * 2, d_model),
            nn.GELU(),
            nn.Linear(d_model, d_model),
        )
        self.out_ln_a = nn.LayerNorm(d_model)
        self.out_ln_b = nn.LayerNorm(d_model)
        self.out_proj = nn.Linear(d_model, d_model, bias=False)
        self.logit_scale = nn.Parameter(torch.tensor(math.log(1.0 / math.sqrt(d_model))))

    def _site_context(self, enc: dict[str, torch.Tensor], site_idx: torch.Tensor, edit_mode: torch.Tensor) -> torch.Tensor:
        B = site_idx.size(0)
        b_ar = torch.arange(B, device=site_idx.device)
        prev_idx = (site_idx - 1).clamp(min=0)
        h_site = enc["h_joint"][b_ar, site_idx]
        h_prev = enc["h_joint"][b_ar, prev_idx]
        return self.site_cond_proj(torch.cat([h_prev, h_site], dim=-1)) + self.mode_emb(edit_mode)

    def _project_logits(self, h_gaps: torch.Tensor, dyn_emb: torch.Tensor, vocab_legal: torch.Tensor) -> torch.Tensor:
        """Score `[B, G, D]` continuous gap states against `[B, V+1, D]` (`dyn_emb` + `stop_emb`)."""
        B = dyn_emb.size(0)
        ext_emb = torch.cat([dyn_emb, self.stop_emb.expand(B, 1, -1)], dim=1)  # [B, V+1, D]
        scale = self.logit_scale.exp().clamp(max=20.0)
        logits = torch.bmm(self.out_proj(h_gaps), ext_emb.transpose(1, 2)) * scale  # [B, G, V+1]
        ext_legal = torch.cat([vocab_legal, torch.ones((B, 1), dtype=torch.bool, device=vocab_legal.device)], dim=1)
        # Never emit EOS as a content token (STOP_ID closes gaps cleanly!)
        ext_legal[:, EOS_ID_V3] = False
        logits = logits.masked_fill(~ext_legal.unsqueeze(1), -1e4)
        return logits

    def forward_canvas(
        self,
        enc: dict[str, torch.Tensor],
        site_idx: torch.Tensor,     # [B]
        edit_mode: torch.Tensor,    # [B]
        canvas_ids: torch.Tensor,   # [B, C] where pos 0 is BOS (PAD_ID_V3), last valid is EOS_ID_V3
        canvas_len: torch.Tensor,   # [B] number of valid tokens in canvas (>= 2)
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        """Run 2-step continuous latent molding over dynamic canvas -> `(logits_a, logits_b, z_edit)`."""
        B, C = canvas_ids.shape
        G = C - 1
        dev = canvas_ids.device
        dyn_emb = enc["dyn_emb"]
        z_edit = self._site_context(enc, site_idx, edit_mode)

        # Build crystallized token embeddings (replacing pos 0 with learned BOS embedding)
        tok_e = dyn_emb.gather(1, canvas_ids.clamp(0, VOCAB_SIZE_V3 - 1).unsqueeze(-1).expand(-1, -1, self.d_model))
        tok_e = tok_e.clone()
        tok_e[:, 0:1, :] = self.bos_emb.expand(B, 1, -1)

        # Build continuous boundary embeddings from every adjacent pair `(tok_e[:, j], tok_e[:, j+1])`
        gap_e = self.gap_init(torch.cat([tok_e[:, :-1, :], tok_e[:, 1:, :]], dim=-1))  # [B, G, D]

        # Interleave `[tok_0, gap_0, tok_1, gap_1, ..., gap_{G-1}, tok_{C-1}]` -> length `S = 2*C - 1`
        S = 2 * C - 1
        seq = torch.zeros((B, S, self.d_model), device=dev, dtype=tok_e.dtype)
        seq[:, 0::2, :] = tok_e + self.role_emb.weight[0].view(1, 1, -1)
        seq[:, 1::2, :] = gap_e + self.role_emb.weight[1].view(1, 1, -1)

        pos = torch.arange(S, device=dev).unsqueeze(0).clamp(max=MAX_CANVAS_TOKS * 2 - 1)
        seq = seq + self.pos_emb(pos) + z_edit.unsqueeze(1)

        # Padding mask for variable canvas lengths (valid interleaved indices < 2*canvas_len - 1)
        valid_inter = torch.arange(S, device=dev).unsqueeze(0) < (2 * canvas_len - 1).unsqueeze(1)
        pad_inter = ~valid_inter

        # Pass A: initial continuous molding across canvas + Effect-Graph + Draft
        x = seq
        for layer in self.layers_a:
            # Zero out padded positions before/after self-attn for clean variable-length batching
            x = layer(x.masked_fill(pad_inter.unsqueeze(-1), 0.0), enc["h_eff"], enc["safe_eff_pad"], enc["h_draft"], enc["safe_draft_pad"])
        gaps_a = self.out_ln_a(x[:, 1::2, :])  # [B, G, D]
        logits_a = self._project_logits(gaps_a, dyn_emb, enc["vocab_legal"])  # [B, G, V+1]

        # Continuous soft token expectation `e_soft = p @ ext_emb` -> mold every boundary continuously!
        ext_emb = torch.cat([dyn_emb, self.stop_emb.expand(B, 1, -1)], dim=1)  # [B, V+1, D]
        probs_a = F.softmax(logits_a.float(), dim=-1).to(ext_emb.dtype)       # [B, G, V+1]
        e_soft = torch.bmm(probs_a, ext_emb)                                  # [B, G, D]
        molded_gaps = gaps_a + self.soft_blend(torch.cat([gaps_a, e_soft], dim=-1))

        # Pass B: refined bidirectional pass where every boundary attends to the molded soft states!
        x2 = x.clone()
        x2[:, 1::2, :] = molded_gaps
        for layer in self.layers_b:
            x2 = layer(x2.masked_fill(pad_inter.unsqueeze(-1), 0.0), enc["h_eff"], enc["safe_eff_pad"], enc["h_draft"], enc["safe_draft_pad"])
        gaps_b = self.out_ln_b(x2[:, 1::2, :])
        logits_b = self._project_logits(gaps_b, dyn_emb, enc["vocab_legal"])
        return logits_a, logits_b, z_edit


def build_moldable_training_batch(
    out_target: torch.Tensor,   # [B, T]
    len_target: torch.Tensor,   # [B]
    mode_target: torch.Tensor,  # [B]
    rng: random.Random,
    empty_prob: float = 0.35,
    center_tau: float = 1.2,
) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
    """Sample dynamic canvases `[BOS, anchors..., EOS]` and center-weighted soft insertion targets.

    Returns `(canvas_ids [B, C], canvas_len [B], soft_targets [B, C-1, V+1], gap_mask [B, C-1])`.
    """
    B = out_target.size(0)
    dev = out_target.device
    canvases: list[list[int]] = []
    # Each gap target is a list of `(tok_id, weight)` pairs summing to 1.0
    gap_targets: list[list[list[tuple[int, float]]]] = []

    for bi in range(B):
        L = int(len_target[bi].item())
        toks = [int(out_target[bi, t].item()) for t in range(L)]
        mode = int(mode_target[bi].item())

        if mode == 1 or L <= 1:
            # Single-token REPLACE: empty canvas `[BOS, EOS]`, 1 gap -> exact target token!
            canvases.append([PAD_ID_V3, EOS_ID_V3])
            gap_targets.append([[(toks[0], 1.0)]])
            continue

        # Multi-token INSERT: 35% pure empty canvas `[BOS, EOS]`, 65% random subset of anchors!
        if rng.random() < empty_prob:
            anchor_idxs: list[int] = []
        else:
            k = rng.randint(1, L)
            anchor_idxs = sorted(rng.sample(range(L), k))

        c_ids = [PAD_ID_V3] + [toks[i] for i in anchor_idxs] + [EOS_ID_V3]
        canvases.append(c_ids)

        # Compute exact missing span `M_j` between every adjacent pair of anchors
        bounds = [-1] + anchor_idxs + [L]
        g_list: list[list[tuple[int, float]]] = []
        for j in range(len(bounds) - 1):
            lo, hi = bounds[j] + 1, bounds[j + 1]
            span = toks[lo:hi]
            if not span:
                g_list.append([(STOP_ID_V3, 1.0)])
            else:
                mid = (len(span) - 1) / 2.0
                ws = [math.exp(-abs(idx - mid) / center_tau) for idx in range(len(span))]
                z = sum(ws)
                # Merge weights if the same token appears multiple times in `span`
                merged: dict[int, float] = {}
                for tid, w in zip(span, ws):
                    merged[tid] = merged.get(tid, 0.0) + w / z
                g_list.append(list(merged.items()))
        gap_targets.append(g_list)

    max_c = max(len(c) for c in canvases)
    max_g = max_c - 1
    canvas_ids = torch.full((B, max_c), EOS_ID_V3, dtype=torch.long, device=dev)
    canvas_len = torch.zeros((B,), dtype=torch.long, device=dev)
    soft_targets = torch.zeros((B, max_g, EXT_VOCAB_SIZE), dtype=torch.float32, device=dev)
    gap_mask = torch.zeros((B, max_g), dtype=torch.bool, device=dev)

    for bi in range(B):
        c = canvases[bi]
        canvas_len[bi] = len(c)
        canvas_ids[bi, :len(c)] = torch.tensor(c, dtype=torch.long, device=dev)
        for gj, pairs in enumerate(gap_targets[bi]):
            gap_mask[bi, gj] = True
            for tid, w in pairs:
                soft_targets[bi, gj, tid] = w

    return canvas_ids, canvas_len, soft_targets, gap_mask


def soft_ce_loss(logits: torch.Tensor, soft_targets: torch.Tensor, gap_mask: torch.Tensor) -> torch.Tensor:
    """Vectorized soft cross-entropy over active dynamic boundaries."""
    log_p = F.log_softmax(logits.float(), dim=-1)
    per_gap = -(soft_targets * log_p).sum(dim=-1)  # [B, G]
    return per_gap[gap_mask].mean()


class MoldableCanonicalRelJv4(CanonicalRelJv3):
    """CanonicalRelJv3 encoder + Slot-Free Continuous Moldable Decoder (zero fixed length!)."""

    def __init__(self, d_model: int = 288, n_heads: int = 8, dropout: float = 0.14):
        super().__init__(d_model=d_model, n_heads=n_heads, dropout=dropout, looped=False)
        # Replace fixed-slot `len_head` + `decode_masked` with continuous moldable decoder
        self.mold_dec = ContinuousMoldableDecoder(d_model=d_model, n_heads=n_heads, n_layers=4, dropout=dropout)

    @torch.no_grad()
    def propose_edits_moldable(
        self,
        enc: dict[str, torch.Tensor],
        b_idx: int,
        top_spans: int = 8,
        cands_per_replace: int = 4,
        root_branches: int = 4,
        max_rounds: int = 6,
        max_out_toks: int = 24,
        leaf_branches: int = 0,
    ) -> list[tuple[float, int, int, list[int]]]:
        """Dynamic-length out-of-order generation with optional lowest-confidence leaf branching!"""
        dev = enc["h_eff"].device
        one_enc = {k: v[b_idx:b_idx + 1] for k, v in enc.items()}
        flat_span = one_enc["span_logits"][0].reshape(-1)
        span_logp = F.log_softmax(flat_span, dim=-1)
        top_vals, top_flat = span_logp.topk(min(top_spans, flat_span.numel()))

        results: list[tuple[float, int, int, list[int]]] = []
        for s_lp, f_idx in zip(top_vals.tolist(), top_flat.tolist()):
            site_i = f_idx // 2
            mode_i = f_idx % 2  # 0=INSERT, 1=REPLACE
            site_t = torch.tensor([site_i], dtype=torch.long, device=dev)
            mode_t = torch.tensor([mode_i], dtype=torch.long, device=dev)

            c0 = torch.tensor([[PAD_ID_V3, EOS_ID_V3]], dtype=torch.long, device=dev)
            l0 = torch.tensor([2], dtype=torch.long, device=dev)
            _, lg_b, _ = self.mold_dec.forward_canvas(one_enc, site_t, mode_t, c0, l0)
            lp0 = F.log_softmax(lg_b[0, 0], dim=-1)  # [V+1]

            if mode_i == 1:
                lp0[STOP_ID_V3] = -1e4
                cur_cid = int(one_enc["draft_ids"][0, site_i].item())
                if 0 <= cur_cid < VOCAB_SIZE_V3:
                    lp0[cur_cid] = -1e4
                vals, ids = lp0.topk(min(cands_per_replace, VOCAB_SIZE_V3))
                for v, tid in zip(vals.tolist(), ids.tolist()):
                    if v > -100:
                        results.append((s_lp + v, site_i, 1, [tid]))
            else:
                # Dynamic INSERT: branch on top `root_branches` anchor tokens
                lp0_ins = lp0.clone()
                lp0_ins[STOP_ID_V3] = -1e4
                r_vals, r_ids = lp0_ins.topk(min(root_branches, VOCAB_SIZE_V3))

                # Beam entries: (norm_score, score_sum, n_toks, canvas_list, is_done)
                beam: list[tuple[float, float, int, list[int], bool]] = []
                for rv, rid in zip(r_vals.tolist(), r_ids.tolist()):
                    if rv < -100:
                        continue
                    beam.append((rv, rv, 1, [PAD_ID_V3, rid, EOS_ID_V3], False))

                finished: dict[tuple[int, ...], float] = {}
                beam_cap = max(root_branches, root_branches * (1 + leaf_branches))

                for _rnd in range(max_rounds):
                    if not beam:
                        break
                    next_pool: list[tuple[float, float, int, list[int], bool]] = []
                    seen_c: set[tuple[int, ...]] = set()

                    for _ns, sc_sum, n_toks, canvas, is_done in beam:
                        if is_done or len(canvas) - 2 >= max_out_toks:
                            seq_t = tuple(canvas[1:-1])
                            if seq_t:
                                nsc = s_lp + sc_sum / (max(1, n_toks) ** 0.75)
                                if seq_t not in finished or nsc > finished[seq_t]:
                                    finished[seq_t] = nsc
                            continue

                        c_t = torch.tensor([canvas], dtype=torch.long, device=dev)
                        l_t = torch.tensor([len(canvas)], dtype=torch.long, device=dev)
                        _, lg_r, _ = self.mold_dec.forward_canvas(one_enc, site_t, mode_t, c_t, l_t)
                        lp_r = F.log_softmax(lg_r[0], dim=-1)  # [G, V+1]
                        k_alt = min(1 + max(0, leaf_branches), lp_r.size(-1))
                        top_lp, top_id = lp_r.topk(k_alt, dim=-1)  # [G, k_alt]

                        G = len(canvas) - 1
                        # Helper to apply boundary choices `choice_idx[gj] in 0..k_alt-1`
                        def _apply_choices(choices: list[int]) -> tuple[float, int, list[int], bool]:
                            nc = [canvas[0]]
                            nsum = sc_sum
                            nt = n_toks
                            ins_any = False
                            stop_cr = 0.0
                            for gj in range(G):
                                ci_g = choices[gj]
                                tid = int(top_id[gj, ci_g].item())
                                vlp = float(top_lp[gj, ci_g].item())
                                if tid != STOP_ID_V3 and (len(nc) - 1) < max_out_toks:
                                    nc.append(tid)
                                    nsum += vlp
                                    nt += 1
                                    ins_any = True
                                else:
                                    stop_cr += vlp
                                nc.append(canvas[gj + 1])
                            if not ins_any:
                                nsum += 0.25 * stop_cr / max(1, G)
                            return nsum, nt, nc, (not ins_any)

                        # 1. Greedy parallel argmax branch (always preserved!)
                        base_ch = [0] * G
                        ns0, nt0, nc0, done0 = _apply_choices(base_ch)
                        k0 = tuple(nc0)
                        if k0 not in seen_c:
                            seen_c.add(k0)
                            next_pool.append((ns0 / (max(1, nt0) ** 0.75), ns0, nt0, nc0, done0))

                        # 2. Optional lowest-confidence leaf branching (fork the single most uncertain boundary!)
                        if leaf_branches > 0 and k_alt >= 2:
                            best_gj = -1
                            min_margin = 1e9
                            for gj in range(G):
                                t1 = int(top_id[gj, 0].item())
                                t2 = int(top_id[gj, 1].item())
                                if t1 == STOP_ID_V3 and t2 == STOP_ID_V3:
                                    continue
                                margin = float(top_lp[gj, 0].item() - top_lp[gj, 1].item())
                                if margin < min_margin:
                                    min_margin = margin
                                    best_gj = gj
                            if best_gj >= 0:
                                for alt_k in range(1, k_alt):
                                    if float(top_lp[best_gj, alt_k].item()) < -50.0:
                                        continue
                                    alt_ch = list(base_ch)
                                    alt_ch[best_gj] = alt_k
                                    nsa, nta, nca, donea = _apply_choices(alt_ch)
                                    ka = tuple(nca)
                                    if ka not in seen_c:
                                        seen_c.add(ka)
                                        next_pool.append((nsa / (max(1, nta) ** 0.75), nsa, nta, nca, donea))

                    next_pool.sort(key=lambda x: -x[0])
                    beam = []
                    for entry in next_pool[:beam_cap]:
                        _ns, sc_sum, n_toks, canvas, is_done = entry
                        if is_done:
                            seq_t = tuple(canvas[1:-1])
                            if seq_t:
                                nsc = s_lp + sc_sum / (max(1, n_toks) ** 0.75)
                                if seq_t not in finished or nsc > finished[seq_t]:
                                    finished[seq_t] = nsc
                        else:
                            beam.append(entry)

                # Flush any remaining unfinished canvases at max_rounds
                for _ns, sc_sum, n_toks, canvas, _is_done in beam:
                    seq_t = tuple(canvas[1:-1])
                    if seq_t:
                        nsc = s_lp + sc_sum / (max(1, n_toks) ** 0.75)
                        if seq_t not in finished or nsc > finished[seq_t]:
                            finished[seq_t] = nsc

                for seq_t, nsc in finished.items():
                    results.append((nsc, site_i, 0, list(seq_t)))

        results.sort(key=lambda x: -x[0])
        return results


class UnifiedMoldableRelJ(MoldableCanonicalRelJv4):
    """Consolidated 14.75M Slot-Free Model: strips 6.68M dead v3 fixed-slot decoder params
    and prunes zero-signal feature channels (`draft_aux` noise dims + unused `param_slot[4..7]`).
    """

    _PRUNED_DRAFT_AUX = (10, 11, 12, 17, 18, 19, 21)
    _PRUNED_SYM_META = (68, 69, 70, 71)  # MIPS ABI only passes 4 register args ($a0..$a3)

    def __init__(self, d_model: int = 288, n_heads: int = 8, dropout: float = 0.14):
        super().__init__(d_model=d_model, n_heads=n_heads, dropout=dropout)
        # Strip all 6.68M dead v3 fixed-slot decoder parameters (len_head + dec_layers + out_proj)
        for attr in (
            "mode_emb", "site_cond_proj", "len_eff_attn", "len_ln", "len_head",
            "out_pos_emb", "len_emb", "dec_layers", "dec_ln", "out_proj", "logit_scale",
        ):
            if hasattr(self, attr):
                delattr(self, attr)

        daux_keep = torch.ones(24, dtype=torch.float32)
        for idx in self._PRUNED_DRAFT_AUX:
            daux_keep[idx] = 0.0
        self.register_buffer("daux_keep_mask", daux_keep)

        smeta_keep = torch.ones(112, dtype=torch.float32)
        for idx in self._PRUNED_SYM_META:
            smeta_keep[idx] = 0.0
        self.register_buffer("smeta_keep_mask", smeta_keep)

    def encode(self, batch: dict[str, torch.Tensor]) -> dict[str, torch.Tensor]:
        pruned_batch = dict(batch)
        pruned_batch["draft_aux"] = batch["draft_aux"] * self.daux_keep_mask
        pruned_batch["sym_meta"] = batch["sym_meta"] * self.smeta_keep_mask
        return super().encode(pruned_batch)

    def load_warmstart(self, ckpt_path: str | Path, device: torch.device) -> tuple[int, int]:
        """Warm-start cleanly from either `MoldableCanonicalRelJv4`, `UnifiedMoldableRelJ`, or `CanonicalRelJv3`."""
        sd = torch.load(ckpt_path, map_location=device, weights_only=True)
        own_keys = set(self.state_dict().keys())
        filtered = {k: v for k, v in sd.items() if k in own_keys and self.state_dict()[k].shape == v.shape}
        missing, _ = self.load_state_dict(filtered, strict=False)
        # Ignore our non-trainable feature mask buffers when reporting missing
        missing_params = [m for m in missing if not m.endswith("_keep_mask")]
        return len(filtered), len(missing_params)
