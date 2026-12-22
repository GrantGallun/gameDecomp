"""~9M-Parameter Name-Free Canonical RelJ v2 with Non-AR Parallel Masked-Edit Decoding.

Key architectural properties:
  1. Dynamic Lock-and-Key Vocabulary (`dyn_emb [B, VOCAB_SIZE, D]`):
     Every canonical token (`v0..v63`, `f0..f63`, `fn0..fn31`, `c0..c31`, plus fixed C ops/types)
     gets an instance-specific embedding combining its role embedding with its exact binary
     grounding metadata (`sym_meta`: 32-bit fished value/match, CTypeDB byte offset/width,
     ABI register & draft var<->reg Jaccard, reloc match). Unbound slots are masked out.
  2. Unified Effect-Graph + `J_SA` Encoder (`d_model=288`, `n_heads=8`, 4+4 layers):
     Lifted EffectNodes (probe + COP1 FP + mult/div + frame-spill separation + `def->use` DAG)
     fused with canonicalized real-C draft via bipartite `-g` `J_SA` cross-attention bias.
  3. Unified Edit-Span Head (`span_len in {0: INSERT, 1: REPLACE}`):
     One model handles BOTH single-token precision repairs AND arbitrary multi-token C
     statement insertions (up to 16 canonical tokens, 100% C representable — no closed templates).
  4. Non-AR Bidirectional Parallel Masked-Edit Decoder (4 layers, confidence-first unmasking):
     Trained with discrete masked diffusion (`p in (0, 1]`). At inference, locks the highest-
     confidence tokens first (punctuation, fished constants, offset-matched fields, calls) and
     refines remaining slots bidirectionally in 4 parallel rounds.
"""
from __future__ import annotations

import math
from typing import Sequence

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

from eval.bitfish.canonical import (
    CANON2ID,
    EOS_ID,
    FIXED_TOKENS,
    MASK_ID,
    PAD_ID,
    SYM_META_DIM,
    VOCAB_SIZE,
)
from eval.bitfish.effect_graph import EFFECT_FORMS, EFFECT_OPS
from eval.bitfish.effect_model import (
    EFF_FEAT_DIM,
    MAX_C_TOKS,
    MAX_EFF_NODES,
    BiasedCrossAttention,
    EffectGraphLayer,
)
from eval.bitfish.model import CrossRelationalHead

MAX_OUT_LEN = 16
DRAFT_POS_FEAT_DIM = 8  # [body_started, rel_pos, hits_exact, hits_first, hits_adj, frac_hit, is_stmt_boundary, is_decl]
N_FIXED = len(FIXED_TOKENS)


class BidirectionalDecoderLayer(nn.Module):
    """Non-AR bidirectional masked-edit layer: self-attn + Effect-Graph cross-attn + Draft cross-attn."""

    def __init__(self, d_model: int, n_heads: int, dropout: float = 0.08):
        super().__init__()
        self.ln1 = nn.LayerNorm(d_model)
        self.self_attn = nn.MultiheadAttention(d_model, n_heads, dropout=dropout, batch_first=True)
        self.ln2 = nn.LayerNorm(d_model)
        self.eff_attn = nn.MultiheadAttention(d_model, n_heads, dropout=dropout, batch_first=True)
        self.ln3 = nn.LayerNorm(d_model)
        self.draft_attn = nn.MultiheadAttention(d_model, n_heads, dropout=dropout, batch_first=True)
        self.ln4 = nn.LayerNorm(d_model)
        self.ff = nn.Sequential(
            nn.Linear(d_model, d_model * 3),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(d_model * 3, d_model),
            nn.Dropout(dropout),
        )
        self.drop = nn.Dropout(dropout)

    def forward(
        self,
        x: torch.Tensor,
        h_eff: torch.Tensor,
        eff_pad: torch.Tensor,
        h_draft: torch.Tensor,
        draft_pad: torch.Tensor,
    ) -> torch.Tensor:
        h = self.ln1(x)
        sa, _ = self.self_attn(h, h, h, need_weights=False)
        x = x + self.drop(sa)
        ea, _ = self.eff_attn(self.ln2(x), h_eff, h_eff, key_padding_mask=eff_pad, need_weights=False)
        x = x + self.drop(ea)
        da, _ = self.draft_attn(self.ln3(x), h_draft, h_draft, key_padding_mask=draft_pad, need_weights=False)
        x = x + self.drop(da)
        x = x + self.ff(self.ln4(x))
        return x


class CanonicalRelJv2(nn.Module):
    """~9M-param name-free Effect-Graph + Parallel Masked-Edit Transformer."""

    def __init__(
        self,
        d_model: int = 288,
        n_heads: int = 8,
        n_eff_layers: int = 4,
        n_draft_layers: int = 4,
        n_dec_layers: int = 4,
        dropout: float = 0.08,
    ):
        super().__init__()
        self.d_model = d_model
        self.base_tok_emb = nn.Embedding(VOCAB_SIZE, d_model, padding_idx=PAD_ID)
        self.sym_meta_proj = nn.Sequential(
            nn.Linear(SYM_META_DIM, d_model),
            nn.LayerNorm(d_model),
            nn.GELU(),
            nn.Linear(d_model, d_model),
        )
        self.dyn_ln = nn.LayerNorm(d_model)

        # Effect-Graph encoder
        self.form_cur_emb = nn.Embedding(len(EFFECT_FORMS), d_model)
        self.form_tgt_emb = nn.Embedding(len(EFFECT_FORMS), d_model)
        self.op_cur_emb = nn.Embedding(len(EFFECT_OPS), d_model)
        self.op_tgt_emb = nn.Embedding(len(EFFECT_OPS), d_model)
        self.eff_in = nn.Sequential(
            nn.Linear(EFF_FEAT_DIM, d_model),
            nn.LayerNorm(d_model),
            nn.GELU(),
            nn.Linear(d_model, d_model),
        )
        self.eff_layers = nn.ModuleList([EffectGraphLayer(d_model, n_heads, dropout) for _ in range(n_eff_layers)])
        self.eff_ln = nn.LayerNorm(d_model)

        # Canonical C draft encoder
        self.draft_pos_emb = nn.Embedding(MAX_C_TOKS, d_model)
        self.draft_aux_in = nn.Linear(DRAFT_POS_FEAT_DIM, d_model, bias=False)
        d_layer = nn.TransformerEncoderLayer(
            d_model=d_model, nhead=n_heads, dim_feedforward=d_model * 3,
            dropout=dropout, activation="gelu", batch_first=True, norm_first=True,
        )
        self.draft_enc = nn.TransformerEncoder(d_layer, num_layers=n_draft_layers, enable_nested_tensor=False)

        # Bipartite -g J_SA cross-attention -> joint site + edit-mode head (span_len 0=INSERT, 1=REPLACE)
        self.draft_eff_attn = BiasedCrossAttention(d_model, n_heads, dropout)
        self.draft_eff_ln = nn.LayerNorm(d_model)
        self.span_head = nn.Sequential(
            nn.LayerNorm(d_model * 2),
            nn.Linear(d_model * 2, d_model),
            nn.GELU(),
            nn.Linear(d_model, 2),  # [insert_before_i, replace_tok_i]
        )

        # Non-AR Parallel Masked-Edit Decoder
        self.out_pos_emb = nn.Embedding(MAX_OUT_LEN, d_model)
        self.mode_emb = nn.Embedding(2, d_model)  # 0=INSERT, 1=REPLACE
        self.site_cond_proj = nn.Linear(d_model * 2, d_model)
        self.dec_layers = nn.ModuleList(
            [BidirectionalDecoderLayer(d_model, n_heads, dropout) for _ in range(n_dec_layers)]
        )
        self.dec_ln = nn.LayerNorm(d_model)
        self.out_proj = nn.Linear(d_model, d_model, bias=False)
        self.logit_scale = nn.Parameter(torch.tensor(math.log(1.0 / math.sqrt(d_model))))

        # Training-only cross-relational similarity head (detached from inference)
        self.cross_rel = CrossRelationalHead(d_model=d_model, d_proj=160)

    def build_dyn_vocab(self, sym_meta: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        """Build instance-specific `[B, V, D]` dynamic embeddings & `[B, V]` legal output mask."""
        B = sym_meta.size(0)
        base = self.base_tok_emb.weight.unsqueeze(0).expand(B, -1, -1)
        dyn = self.dyn_ln(base + self.sym_meta_proj(sym_meta))

        # Fixed C tokens (except PAD/MASK/UNK) are always legal; dynamic V/F/FN/C slots legal iff bound!
        legal = torch.zeros((B, VOCAB_SIZE), dtype=torch.bool, device=sym_meta.device)
        legal[:, :N_FIXED] = True
        legal[:, PAD_ID] = False
        legal[:, MASK_ID] = False
        legal[:, UNK_ID_CONST] = False
        # sym_meta[..., 73] == 1.0 iff slot is bound in this instance!
        legal[:, N_FIXED:] = (sym_meta[:, N_FIXED:, 73] > 0.5)
        return dyn, legal

    def encode(self, batch: dict[str, torch.Tensor]) -> dict[str, torch.Tensor]:
        dyn_emb, vocab_legal = self.build_dyn_vocab(batch["sym_meta"])
        B, L = batch["draft_ids"].shape

        eff_mask = batch["eff_mask"]
        safe_eff_pad = (~eff_mask).clone()
        safe_eff_pad[safe_eff_pad.all(dim=1), 0] = False

        h_eff = (
            self.eff_in(batch["eff_feats"])
            + self.form_cur_emb(batch["form_cur"])
            + self.form_tgt_emb(batch["form_tgt"])
            + self.op_cur_emb(batch["op_cur"])
            + self.op_tgt_emb(batch["op_tgt"])
        )
        for layer in self.eff_layers:
            h_eff = layer(h_eff, batch["eff_adj"], safe_eff_pad)
        h_eff = self.eff_ln(h_eff)

        draft_mask = batch["draft_mask"]
        safe_draft_pad = (~draft_mask).clone()
        safe_draft_pad[safe_draft_pad.all(dim=1), 0] = False

        # Lookup each draft token in its dynamic grounded vocab!
        idx_exp = batch["draft_ids"].unsqueeze(-1).expand(-1, -1, self.d_model)
        d_tok = dyn_emb.gather(1, idx_exp)
        pos = torch.arange(L, device=d_tok.device).unsqueeze(0).clamp(max=MAX_C_TOKS - 1)
        h_draft = self.draft_enc(
            d_tok + self.draft_pos_emb(pos) + self.draft_aux_in(batch["draft_aux"]),
            src_key_padding_mask=safe_draft_pad,
        )
        d_read = self.draft_eff_attn(h_draft, h_eff, batch["j_ce"], safe_eff_pad)
        h_joint = self.draft_eff_ln(h_draft + d_read)

        span_logits = self.span_head(torch.cat([h_draft, h_joint], dim=-1))  # [B, L, 2]
        span_logits = span_logits.masked_fill(~draft_mask.unsqueeze(-1), -1e4)

        em = eff_mask.float().unsqueeze(-1)
        z_eff = (h_eff * em).sum(dim=1) / em.sum(dim=1).clamp(min=1.0)
        dm = draft_mask.float().unsqueeze(-1)
        z_draft = (h_draft * dm).sum(dim=1) / dm.sum(dim=1).clamp(min=1.0)

        return {
            "dyn_emb": dyn_emb,
            "vocab_legal": vocab_legal,
            "h_eff": h_eff,
            "h_draft": h_draft,
            "h_joint": h_joint,
            "safe_eff_pad": safe_eff_pad,
            "safe_draft_pad": safe_draft_pad,
            "span_logits": span_logits,
            "z_eff": z_eff,
            "z_draft": z_draft,
        }

    def decode_masked(
        self,
        enc: dict[str, torch.Tensor],
        site_idx: torch.Tensor,    # [B]
        edit_mode: torch.Tensor,   # [B] (0=INSERT, 1=REPLACE)
        out_in_ids: torch.Tensor,  # [B, T] (T <= MAX_OUT_LEN)
    ) -> tuple[torch.Tensor, torch.Tensor]:
        """Predict all T output positions simultaneously in parallel."""
        B, T = out_in_ids.shape
        dev = out_in_ids.device
        dyn_emb = enc["dyn_emb"]

        # Context vector anchored at edit site (and left neighbor for insertions!)
        b_arange = torch.arange(B, device=dev)
        prev_idx = (site_idx - 1).clamp(min=0)
        h_site = enc["h_joint"][b_arange, site_idx]
        h_prev = enc["h_joint"][b_arange, prev_idx]
        z_edit = self.site_cond_proj(torch.cat([h_prev, h_site], dim=-1)) + self.mode_emb(edit_mode)

        x = dyn_emb.gather(1, out_in_ids.unsqueeze(-1).expand(-1, -1, self.d_model))
        pos = torch.arange(T, device=dev).unsqueeze(0)
        x = x + self.out_pos_emb(pos) + z_edit.unsqueeze(1)

        for layer in self.dec_layers:
            x = layer(x, enc["h_eff"], enc["safe_eff_pad"], enc["h_draft"], enc["safe_draft_pad"])
        x = self.out_proj(self.dec_ln(x))  # [B, T, D]

        scale = self.logit_scale.exp().clamp(max=20.0)
        logits = torch.bmm(x, dyn_emb.transpose(1, 2)) * scale  # [B, T, V]
        logits = logits.masked_fill(~enc["vocab_legal"].unsqueeze(1), -1e4)
        return logits, z_edit

    @torch.no_grad()
    def propose_edits(
        self,
        enc: dict[str, torch.Tensor],
        b_idx: int,
        top_spans: int = 6,
        cands_per_replace: int = 4,
        branches_per_insert: int = 4,
        n_rounds: int = 4,
    ) -> list[tuple[float, int, int, list[int]]]:
        """Propose ranked `(score, site_idx, edit_mode, canon_tok_ids)` via parallel masked unmasking."""
        dev = enc["h_eff"].device
        one_enc = {k: v[b_idx:b_idx + 1] for k, v in enc.items()}
        flat_span = one_enc["span_logits"][0].reshape(-1)  # [L * 2]
        span_logp = F.log_softmax(flat_span, dim=-1)
        top_vals, top_flat = span_logp.topk(min(top_spans, flat_span.numel()))

        results: list[tuple[float, int, int, list[int]]] = []
        for s_lp, f_idx in zip(top_vals.tolist(), top_flat.tolist()):
            site_i = f_idx // 2
            mode_i = f_idx % 2  # 0=INSERT, 1=REPLACE
            site_t = torch.tensor([site_i], dtype=torch.long, device=dev)
            mode_t = torch.tensor([mode_i], dtype=torch.long, device=dev)

            if mode_i == 1:
                # Single-token precision REPLACE: 1 parallel forward pass at position 0!
                inp = torch.full((1, MAX_OUT_LEN), EOS_ID, dtype=torch.long, device=dev)
                inp[0, 0] = MASK_ID
                logits, _ = self.decode_masked(one_enc, site_t, mode_t, inp)
                lp0 = F.log_softmax(logits[0, 0], dim=-1)
                lp0[EOS_ID] = -1e4
                vals, ids = lp0.topk(min(cands_per_replace, VOCAB_SIZE))
                for v, tid in zip(vals.tolist(), ids.tolist()):
                    if v > -100:
                        results.append((s_lp + v, site_i, 1, [tid]))
            else:
                # Multi-token INSERT: confidence-guided parallel iterative unmasking (4 rounds!)
                # Round 0: predict all 16 slots from full [<MASK>] * 16, branch on top uncertain non-EOS slot!
                init_in = torch.full((1, MAX_OUT_LEN), MASK_ID, dtype=torch.long, device=dev)
                logits0, _ = self.decode_masked(one_enc, site_t, mode_t, init_in)
                logp0 = F.log_softmax(logits0[0], dim=-1)  # [T, V]
                best_lp0, best_id0 = logp0.max(dim=-1)

                # Identify the first active content positions (before predicted EOS)
                non_eos = [t for t in range(MAX_OUT_LEN) if int(best_id0[t].item()) != EOS_ID]
                if not non_eos:
                    non_eos = [0, 1, 2]
                # Choose branching anchor: lowest-confidence non-EOS position (biggest fork!)
                branch_pos = min(non_eos, key=lambda t: float(best_lp0[t].item()))
                b_vals, b_ids = logp0[branch_pos].topk(min(branches_per_insert, VOCAB_SIZE))

                # Run `branches_per_insert` parallel masked-diffusion trajectories in a single batched pass!
                B_br = len(b_ids)
                cur = torch.full((B_br, MAX_OUT_LEN), MASK_ID, dtype=torch.long, device=dev)
                locked = torch.zeros((B_br, MAX_OUT_LEN), dtype=torch.bool, device=dev)
                scores = torch.zeros((B_br, MAX_OUT_LEN), dtype=torch.float32, device=dev)
                for bi in range(B_br):
                    cur[bi, branch_pos] = b_ids[bi]
                    locked[bi, branch_pos] = True
                    scores[bi, branch_pos] = b_vals[bi]

                br_enc = {k: v.expand(B_br, *([-1] * (v.ndim - 1))) for k, v in one_enc.items()}
                br_site = site_t.expand(B_br)
                br_mode = mode_t.expand(B_br)

                for r in range(n_rounds):
                    lg, _ = self.decode_masked(br_enc, br_site, br_mode, cur)
                    lp = F.log_softmax(lg, dim=-1)
                    max_lp, max_id = lp.max(dim=-1)  # [B_br, T]
                    # Unmask top fraction of remaining positions by confidence (100% on final round)
                    n_rem = (~locked[0]).sum().item()
                    if n_rem == 0:
                        break
                    k_unmask = n_rem if r == n_rounds - 1 else max(1, (n_rem + (n_rounds - r) - 1) // (n_rounds - r))
                    for bi in range(B_br):
                        rem_pos = torch.nonzero(~locked[bi], as_tuple=False).squeeze(-1)
                        if rem_pos.numel() == 0:
                            continue
                        rem_conf = max_lp[bi, rem_pos]
                        take = rem_pos[rem_conf.topk(min(k_unmask, rem_pos.numel())).indices]
                        cur[bi, take] = max_id[bi, take]
                        scores[bi, take] = max_lp[bi, take]
                        locked[bi, take] = True

                for bi in range(B_br):
                    seq = []
                    tok_score = 0.0
                    for t in range(MAX_OUT_LEN):
                        tid = int(cur[bi, t].item())
                        if tid == EOS_ID:
                            tok_score += float(scores[bi, t].item())
                            break
                        seq.append(tid)
                        tok_score += float(scores[bi, t].item())
                    if seq:
                        # Length-normalized score so multi-token inserts compete fairly with single-token edits
                        norm_score = s_lp + tok_score / (len(seq) ** 0.5)
                        results.append((norm_score, site_i, 0, seq))

        results.sort(key=lambda x: -x[0])
        return results


UNK_ID_CONST = CANON2ID["<UNK>"]


def collate_canon_batch(items: Sequence[dict], device: torch.device) -> dict[str, torch.Tensor]:
    def _f(key):
        return torch.from_numpy(np.stack([x[key] for x in items], axis=0)).to(device=device, dtype=torch.float32)

    def _l(key):
        return torch.from_numpy(np.stack([x[key] for x in items], axis=0)).to(device=device, dtype=torch.long)

    def _b(key):
        return torch.from_numpy(np.stack([x[key] for x in items], axis=0)).to(device=device, dtype=torch.bool)

    return {
        "sym_meta": _f("sym_meta"),
        "eff_feats": _f("eff_feats"),
        "form_cur": _l("form_cur"),
        "form_tgt": _l("form_tgt"),
        "op_cur": _l("op_cur"),
        "op_tgt": _l("op_tgt"),
        "eff_mask": _b("eff_mask"),
        "eff_adj": _f("eff_adj"),
        "draft_ids": _l("draft_ids"),
        "draft_aux": _f("draft_aux"),
        "draft_mask": _b("draft_mask"),
        "j_ce": _f("j_ce"),
        "site_target": torch.tensor([x["site_target"] for x in items], dtype=torch.long, device=device),
        "mode_target": torch.tensor([x["mode_target"] for x in items], dtype=torch.long, device=device),
        "out_target": _l("out_target"),
        "draft_gids": torch.tensor([x["draft_gid"] for x in items], dtype=torch.long, device=device),
        "bit_gids": torch.tensor([x["bit_gid"] for x in items], dtype=torch.long, device=device),
        "tok_gids": torch.tensor([x["tok_gid"] for x in items], dtype=torch.long, device=device),
    }
