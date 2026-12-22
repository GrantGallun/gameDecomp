"""K1-First Canonical RelJ v3: Token-Level Attribution + Length-Conditioned Parallel Decoder.

Upgrades over v2 (`canon_model.py`) specifically engineered to maximize K1 exact match:
  1. Direct token-attribution skip into `span_head` (`[h_draft, h_joint, h_joint - h_draft, aux]`)
     so fine-grained token-level `j_ce` and `draft_aux[16]` break line-level ties cleanly.
  2. Dedicated Effect-Graph-Attending `len_head` predicting exact statement length `L in 1..15`
     BEFORE parallel unmasking.
  3. Length-conditioned parallel masked-edit decoder (`len_emb(L)` + hard `<EOS>` clamping at
     positions `>= L`) so multi-token `insert` statements anchor from BOTH start and end with
     zero length-shift misalignment.
  4. Optional weight-tied looped backbone (`looped=True`) so either untied or looped depth
     can be selected via config.
"""
from __future__ import annotations

import math
from typing import Sequence

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

from eval.bitfish.canonical_v3 import (
    CANON2ID_V3,
    DRAFT_AUX_DIM_V3,
    EOS_ID_V3,
    MASK_ID_V3,
    N_CONSTS,
    N_FIELDS,
    N_FIXED_V3,
    N_FUNCS,
    N_TYPES,
    N_VARS,
    PAD_ID_V3,
    SYM_META_DIM_V3,
    UNK_ID_V3,
    VOCAB_SIZE_V3,
)
from eval.bitfish.canon_model import BidirectionalDecoderLayer, MAX_OUT_LEN
from eval.bitfish.effect_graph import EFFECT_FORMS, EFFECT_OPS
from eval.bitfish.effect_model import (
    EFF_FEAT_DIM,
    MAX_C_TOKS,
    MAX_EFF_NODES,
    BiasedCrossAttention,
    EffectGraphLayer,
)
from eval.bitfish.model import CrossRelationalHead


class CanonicalRelJv3(nn.Module):
    """K1-first Effect-Graph + Length-Conditioned Parallel Masked-Edit Transformer."""

    def __init__(
        self,
        d_model: int = 288,
        n_heads: int = 8,
        n_eff_layers: int = 4,
        n_draft_layers: int = 4,
        n_dec_layers: int = 4,
        dropout: float = 0.12,
        looped: bool = False,
        n_eff_loops: int = 8,
        n_draft_loops: int = 6,
        n_dec_loops: int = 6,
        n_adj_channels: int = 3,
        n_rel_channels: int = 1,
        n_bridges: int = 1,
    ):
        super().__init__()
        self.d_model = d_model
        self.looped = looped
        self.n_eff_loops = n_eff_loops
        self.n_draft_loops = n_draft_loops
        self.n_dec_loops = n_dec_loops
        self.n_adj_channels = n_adj_channels
        self.n_rel_channels = n_rel_channels
        self.n_bridges = n_bridges

        # Dynamic lock-and-key vocabulary [VOCAB_SIZE_V3, D]
        self.base_tok_emb = nn.Embedding(VOCAB_SIZE_V3, d_model, padding_idx=PAD_ID_V3)
        self.sym_meta_proj = nn.Sequential(
            nn.Linear(SYM_META_DIM_V3, d_model),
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
            nn.Linear(EFF_FEAT_DIM + 4, d_model),
            nn.LayerNorm(d_model),
            nn.GELU(),
            nn.Linear(d_model, d_model),
        )
        if looped:
            self.eff_layer = EffectGraphLayer(d_model, n_heads, dropout, n_adj_channels=n_adj_channels)
            self.eff_step_emb = nn.Embedding(n_eff_loops, d_model)
        else:
            self.eff_layers = nn.ModuleList(
                [EffectGraphLayer(d_model, n_heads, dropout, n_adj_channels=n_adj_channels) for _ in range(n_eff_layers)]
            )
        self.eff_ln = nn.LayerNorm(d_model)

        # Canonical C draft encoder
        self.draft_pos_emb = nn.Embedding(MAX_C_TOKS, d_model)
        self.draft_aux_in = nn.Linear(DRAFT_AUX_DIM_V3, d_model, bias=False)
        if looped:
            self.draft_layer = nn.TransformerEncoderLayer(
                d_model=d_model, nhead=n_heads, dim_feedforward=d_model * 3,
                dropout=dropout, activation="gelu", batch_first=True, norm_first=True,
            )
            self.draft_step_emb = nn.Embedding(n_draft_loops, d_model)
        else:
            d_layer = nn.TransformerEncoderLayer(
                d_model=d_model, nhead=n_heads, dim_feedforward=d_model * 3,
                dropout=dropout, activation="gelu", batch_first=True, norm_first=True,
            )
            self.draft_enc = nn.TransformerEncoder(d_layer, num_layers=n_draft_layers, enable_nested_tensor=False)

        # Token-level bipartite J_SA (or multi-channel relational) cross-attention + global mode head + span head
        self.draft_eff_attn = BiasedCrossAttention(d_model, n_heads, dropout, n_rel_channels=n_rel_channels)
        self.draft_eff_ln = nn.LayerNorm(d_model)
        if n_bridges >= 2:
            self.draft_eff_attn_mid = BiasedCrossAttention(d_model, n_heads, dropout, n_rel_channels=n_rel_channels)
            self.draft_eff_mid_ln = nn.LayerNorm(d_model)
            self.mid_bridge_gate = nn.Parameter(torch.zeros(1))
        self.mode_head = nn.Sequential(
            nn.LayerNorm(d_model + 10),
            nn.Linear(d_model + 10, d_model // 2),
            nn.GELU(),
            nn.Linear(d_model // 2, 2),  # global [INSERT, REPLACE] prior from root-cause + cascade diff shape!
        )
        self.span_head = nn.Sequential(
            nn.LayerNorm(d_model * 4 + DRAFT_AUX_DIM_V3),
            nn.Linear(d_model * 4 + DRAFT_AUX_DIM_V3, d_model),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(d_model, 2),  # [insert_before_i, replace_tok_i]
        )

        # Length prediction head (attends to Effect-Graph to count missing statement tokens!)
        self.mode_emb = nn.Embedding(2, d_model)
        self.site_cond_proj = nn.Linear(d_model * 2, d_model)
        self.len_eff_attn = nn.MultiheadAttention(d_model, n_heads, dropout=dropout, batch_first=True)
        self.len_ln = nn.LayerNorm(d_model)
        self.len_head = nn.Sequential(
            nn.Linear(d_model + 10, d_model),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(d_model, MAX_OUT_LEN),  # class 1..15 = exact token count (0 unused)
        )

        # Length-Conditioned Non-AR Parallel Masked-Edit Decoder
        self.out_pos_emb = nn.Embedding(MAX_OUT_LEN, d_model)
        self.len_emb = nn.Embedding(MAX_OUT_LEN + 1, d_model)
        if looped:
            self.dec_layer = BidirectionalDecoderLayer(d_model, n_heads, dropout)
            self.dec_step_emb = nn.Embedding(n_dec_loops, d_model)
        else:
            self.dec_layers = nn.ModuleList(
                [BidirectionalDecoderLayer(d_model, n_heads, dropout) for _ in range(n_dec_layers)]
            )
        self.dec_ln = nn.LayerNorm(d_model)
        self.out_proj = nn.Linear(d_model, d_model, bias=False)
        self.logit_scale = nn.Parameter(torch.tensor(math.log(1.0 / math.sqrt(d_model))))

        # Training-only cross-relational similarity head
        self.cross_rel = CrossRelationalHead(d_model=d_model, d_proj=160)

    def build_dyn_vocab(self, sym_meta: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        B, V, F_dim = sym_meta.shape
        base = self.base_tok_emb.weight.unsqueeze(0).expand(B, -1, -1)

        # Active-slot sparse projection: fixed keywords (96) and unbound dynamic slots (~170)
        # have all-zero sym_meta, so project the zero vector once and run the 2-layer MLP only
        # on the ~35 bound slots per function (~8.5x fewer MLP FLOPs, 100% bit-exact!).
        zero_in = torch.zeros((1, F_dim), device=sym_meta.device, dtype=sym_meta.dtype)
        zero_proj = self.sym_meta_proj(zero_in)  # [1, D]
        active = (sym_meta != 0).any(dim=-1)     # [B, V]
        if active.any():
            act_proj = self.sym_meta_proj(sym_meta[active])
            proj = zero_proj.view(1, 1, -1).expand(B, V, -1).to(act_proj.dtype).clone()
            proj[active] = act_proj
        else:
            proj = zero_proj.view(1, 1, -1).expand(B, V, -1)
        dyn = self.dyn_ln(base + proj)

        legal = torch.zeros((B, VOCAB_SIZE_V3), dtype=torch.bool, device=sym_meta.device)
        legal[:, :N_FIXED_V3] = True
        legal[:, PAD_ID_V3] = False
        legal[:, MASK_ID_V3] = False
        legal[:, UNK_ID_V3] = False
        legal[:, N_FIXED_V3:] = (sym_meta[:, N_FIXED_V3:, 73] > 0.5)
        return dyn, legal

    def encode(self, batch: dict[str, torch.Tensor]) -> dict[str, torch.Tensor]:
        dyn_emb, vocab_legal = self.build_dyn_vocab(batch["sym_meta"])
        B, L = batch["draft_ids"].shape

        eff_mask = batch["eff_mask"]
        safe_eff_pad = (~eff_mask).clone()
        safe_eff_pad[safe_eff_pad.all(dim=1), 0] = False

        h_eff0 = (
            self.eff_in(batch["eff_feats"])
            + self.form_cur_emb(batch["form_cur"])
            + self.form_tgt_emb(batch["form_tgt"])
            + self.op_cur_emb(batch["op_cur"])
            + self.op_tgt_emb(batch["op_tgt"])
        )
        h_eff = h_eff0
        if self.looped:
            for t in range(self.n_eff_loops):
                step_e = self.eff_step_emb.weight[t].view(1, 1, -1)
                h_eff = self.eff_layer(h_eff + h_eff0 * 0.25 + step_e, batch["eff_adj"], safe_eff_pad)
        else:
            for layer in self.eff_layers:
                h_eff = layer(h_eff, batch["eff_adj"], safe_eff_pad)
        h_eff = self.eff_ln(h_eff)

        draft_mask = batch["draft_mask"]
        safe_draft_pad = (~draft_mask).clone()
        safe_draft_pad[safe_draft_pad.all(dim=1), 0] = False

        idx_exp = batch["draft_ids"].unsqueeze(-1).expand(-1, -1, self.d_model)
        d_tok = dyn_emb.gather(1, idx_exp)
        pos = torch.arange(L, device=d_tok.device).unsqueeze(0).clamp(max=MAX_C_TOKS - 1)
        h_d0 = d_tok + self.draft_pos_emb(pos) + self.draft_aux_in(batch["draft_aux"])
        j_bias = batch["j_rel"] if (self.n_rel_channels > 1 and "j_rel" in batch) else batch["j_ce"]
        if self.looped:
            h_draft = h_d0
            mid_step = self.n_draft_loops // 2
            for t in range(self.n_draft_loops):
                step_d = self.draft_step_emb.weight[t].view(1, 1, -1)
                h_draft = self.draft_layer(h_draft + h_d0 * 0.25 + step_d, src_key_padding_mask=safe_draft_pad)
                if self.n_bridges >= 2 and t == mid_step - 1:
                    mid_read = self.draft_eff_attn_mid(self.draft_eff_mid_ln(h_draft), h_eff, j_bias, safe_eff_pad)
                    h_draft = h_draft + self.mid_bridge_gate * mid_read
        elif self.n_bridges >= 2:
            h_draft = h_d0
            mid_idx = len(self.draft_enc.layers) // 2
            for li, d_layer in enumerate(self.draft_enc.layers):
                h_draft = d_layer(h_draft, src_key_padding_mask=safe_draft_pad)
                if li == mid_idx - 1:
                    mid_read = self.draft_eff_attn_mid(self.draft_eff_mid_ln(h_draft), h_eff, j_bias, safe_eff_pad)
                    h_draft = h_draft + self.mid_bridge_gate * mid_read
            if self.draft_enc.norm is not None:
                h_draft = self.draft_enc.norm(h_draft)
        else:
            h_draft = self.draft_enc(h_d0, src_key_padding_mask=safe_draft_pad)

        d_read = self.draft_eff_attn(h_draft, h_eff, j_bias, safe_eff_pad)
        h_joint = self.draft_eff_ln(h_draft + d_read)

        em = eff_mask.float().unsqueeze(-1)
        z_eff = (h_eff * em).sum(dim=1) / em.sum(dim=1).clamp(min=1.0)
        dm = draft_mask.float().unsqueeze(-1)
        z_draft = (h_draft * dm).sum(dim=1) / dm.sum(dim=1).clamp(min=1.0)

        ef_m = eff_mask.float()
        is_cas = batch["eff_feats"][:, :, 155]
        root_m = ef_m * (1.0 - is_cas).clamp(0.0, 1.0)
        r_sub = (batch["eff_feats"][:, :, 136] * root_m).sum(dim=1)
        r_ins = (batch["eff_feats"][:, :, 137] * root_m).sum(dim=1)
        r_del = (batch["eff_feats"][:, :, 138] * root_m).sum(dim=1)
        r_tot = (r_sub + r_ins + r_del).clamp(min=1.0)
        t_sub = (batch["eff_feats"][:, :, 136] * ef_m).sum(dim=1)
        t_ins = (batch["eff_feats"][:, :, 137] * ef_m).sum(dim=1)
        t_del = (batch["eff_feats"][:, :, 138] * ef_m).sum(dim=1)
        t_tot = (t_sub + t_ins + t_del).clamp(min=1.0)
        cas_frac = (is_cas * ef_m).sum(dim=1) / t_tot
        diff_shape = torch.stack([
            (r_sub / 16.0).clamp(max=2.0),
            (r_ins / 16.0).clamp(max=2.0),
            (r_del / 16.0).clamp(max=2.0),
            r_ins / r_tot,
            (r_ins >= 2.0).float(),
            ((r_ins - r_del) / 16.0).clamp(-2.0, 2.0),
            (t_sub / 16.0).clamp(max=2.0),
            (t_ins / 16.0).clamp(max=2.0),
            (t_del / 16.0).clamp(max=2.0),
            cas_frac,
        ], dim=-1)  # [B, 10]
        mode_bias = self.mode_head(torch.cat([z_eff, diff_shape], dim=-1))  # [B, 2]

        z_eff_exp = z_eff.unsqueeze(1).expand(-1, L, -1)
        span_in = torch.cat([h_draft, h_joint, h_joint - h_draft, z_eff_exp, batch["draft_aux"]], dim=-1)
        span_logits = self.span_head(span_in) + mode_bias.unsqueeze(1)  # [B, L, 2]
        span_logits = span_logits.masked_fill(~draft_mask.unsqueeze(-1), -1e4)

        # Structural op-type counts of root-cause `+` inserted block for `len_head`!
        ins_m = root_m * batch["eff_feats"][:, :, 137]
        z_ins_root = (h_eff * ins_m.unsqueeze(-1)).sum(dim=1) / ins_m.sum(dim=1, keepdim=True).clamp(min=1.0)
        z_ins_root = z_ins_root * (ins_m.sum(dim=1, keepdim=True) > 0.5).to(z_ins_root.dtype)
        eff_root_flags = torch.stack([ins_m, root_m], dim=1)  # [B, 2, K]
        ft = batch["form_tgt"]
        ins_struct = torch.stack([
            (ins_m.sum(dim=1) / 12.0).clamp(max=2.0),
            (((ft == 2) | (ft == 11)).float() * ins_m).sum(dim=1) / 6.0,   # loads
            (((ft == 3) | (ft == 12)).float() * ins_m).sum(dim=1) / 6.0,   # stores
            ((ft == 9).float() * ins_m).sum(dim=1) / 4.0,                  # calls
            (((ft == 8) | (ft == 16)).float() * ins_m).sum(dim=1) / 4.0,   # branches
            (((ft == 4) | (ft == 5) | (ft == 6)).float() * ins_m).sum(dim=1) / 6.0,  # arith/imm/lit
            ((ft >= 11).float() * ins_m).sum(dim=1) / 6.0,                 # fp ops
            (batch["eff_feats"][:, :, 157] * ins_m).sum(dim=1) / 4.0,      # reloc ins
            (batch["eff_feats"][:, :, 158] * ins_m).sum(dim=1) / 4.0,      # mul ins
            (r_del / 12.0).clamp(max=2.0),                                 # root dels
        ], dim=-1)  # [B, 10]

        return {
            "dyn_emb": dyn_emb,
            "vocab_legal": vocab_legal,
            "draft_ids": batch["draft_ids"],
            "h_eff": h_eff,
            "h_draft": h_draft,
            "h_joint": h_joint,
            "safe_eff_pad": safe_eff_pad,
            "safe_draft_pad": safe_draft_pad,
            "span_logits": span_logits,
            "z_eff": z_eff,
            "z_draft": z_draft,
            "z_ins_root": z_ins_root,
            "eff_root_flags": eff_root_flags,
            "ins_struct": ins_struct,
        }

    def predict_length(
        self,
        enc: dict[str, torch.Tensor],
        site_idx: torch.Tensor,
        edit_mode: torch.Tensor,
    ) -> tuple[torch.Tensor, torch.Tensor]:
        """Predict exact output token length `1..MAX_OUT_LEN-1` conditioned on site + Effect-Graph."""
        B = site_idx.size(0)
        b_arange = torch.arange(B, device=site_idx.device)
        prev_idx = (site_idx - 1).clamp(min=0)
        h_site = enc["h_joint"][b_arange, site_idx]
        h_prev = enc["h_joint"][b_arange, prev_idx]
        z_edit = self.site_cond_proj(torch.cat([h_prev, h_site], dim=-1)) + self.mode_emb(edit_mode)

        q = z_edit.unsqueeze(1)
        ea, _ = self.len_eff_attn(q, enc["h_eff"], enc["h_eff"], key_padding_mask=enc["safe_eff_pad"], need_weights=False)
        z_len = self.len_ln(z_edit + ea.squeeze(1))
        len_logits = self.len_head(torch.cat([z_len, enc["ins_struct"]], dim=-1))  # [B, MAX_OUT_LEN]
        len_logits[:, 0] = -1e4  # length 0 is invalid
        return len_logits, z_edit

    def decode_masked(
        self,
        enc: dict[str, torch.Tensor],
        site_idx: torch.Tensor,
        edit_mode: torch.Tensor,
        out_in_ids: torch.Tensor,
        pred_len: torch.Tensor,  # [B] exact target/predicted length in [1..MAX_OUT_LEN-1]
        z_edit: torch.Tensor | None = None,
    ) -> tuple[torch.Tensor, torch.Tensor]:
        """Predict all T output positions simultaneously conditioned on exact length `pred_len`."""
        B, T = out_in_ids.shape
        dev = out_in_ids.device
        dyn_emb = enc["dyn_emb"]

        if z_edit is None:
            b_arange = torch.arange(B, device=dev)
            prev_idx = (site_idx - 1).clamp(min=0)
            h_site = enc["h_joint"][b_arange, site_idx]
            h_prev = enc["h_joint"][b_arange, prev_idx]
            z_edit = self.site_cond_proj(torch.cat([h_prev, h_site], dim=-1)) + self.mode_emb(edit_mode)

        pos = torch.arange(T, device=dev).unsqueeze(0)
        # Hard-clamp positions >= pred_len to EOS so the decoder anchors from BOTH start & end!
        clamped_in = torch.where(pos >= pred_len.unsqueeze(1), torch.full_like(out_in_ids, EOS_ID_V3), out_in_ids)

        x0 = (
            dyn_emb.gather(1, clamped_in.unsqueeze(-1).expand(-1, -1, self.d_model))
            + self.out_pos_emb(pos)
            + z_edit.unsqueeze(1)
            + self.len_emb(pred_len.clamp(1, MAX_OUT_LEN)).unsqueeze(1)
        )
        x = x0
        if self.looped:
            for t in range(self.n_dec_loops):
                step_c = self.dec_step_emb.weight[t].view(1, 1, -1)
                x = self.dec_layer(
                    x + x0 * 0.25 + step_c,
                    enc["h_eff"], enc["safe_eff_pad"],
                    enc["h_draft"], enc["safe_draft_pad"],
                )
        else:
            for layer in self.dec_layers:
                x = layer(x, enc["h_eff"], enc["safe_eff_pad"], enc["h_draft"], enc["safe_draft_pad"])

        x = self.out_proj(self.dec_ln(x))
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
        len_branches: int = 2,
        branches_per_len: int = 2,
        n_rounds: int = 4,
    ) -> list[tuple[float, int, int, list[int]]]:
        """Propose ranked `(score, site_idx, edit_mode, canon_tok_ids)` with length-conditioned unmasking."""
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

            if mode_i == 1:
                pred_l = torch.tensor([1], dtype=torch.long, device=dev)
                inp = torch.full((1, MAX_OUT_LEN), EOS_ID_V3, dtype=torch.long, device=dev)
                inp[0, 0] = MASK_ID_V3
                logits, _ = self.decode_masked(one_enc, site_t, mode_t, inp, pred_l)
                lp0 = F.log_softmax(logits[0, 0], dim=-1)
                lp0[EOS_ID_V3] = -1e4
                # Mask out no-op self-prediction (replacing token with itself can never fix a diff!)
                cur_cid = int(one_enc["draft_ids"][0, site_i].item())
                if 0 <= cur_cid < VOCAB_SIZE_V3:
                    lp0[cur_cid] = -1e4
                vals, ids = lp0.topk(min(cands_per_replace, VOCAB_SIZE_V3))
                for v, tid in zip(vals.tolist(), ids.tolist()):
                    if v > -100:
                        results.append((s_lp + v, site_i, 1, [tid]))
            else:
                len_logits, z_edit = self.predict_length(one_enc, site_t, mode_t)
                # Statements have length >= 2 (e.g., `return ;` or `x ++ ;`)
                len_logits[0, 1] = -1e4
                len_logp = F.log_softmax(len_logits[0], dim=-1)
                top_l_vals, top_l_ids = len_logp.topk(min(len_branches, MAX_OUT_LEN - 2))

                for l_lp, L_val in zip(top_l_vals.tolist(), top_l_ids.tolist()):
                    if L_val < 2 or l_lp < -100:
                        continue
                    L_t = torch.tensor([L_val], dtype=torch.long, device=dev)
                    init_in = torch.full((1, MAX_OUT_LEN), EOS_ID_V3, dtype=torch.long, device=dev)
                    init_in[0, :L_val] = MASK_ID_V3
                    logits0, _ = self.decode_masked(one_enc, site_t, mode_t, init_in, L_t, z_edit=z_edit)
                    logp0 = F.log_softmax(logits0[0, :L_val], dim=-1)  # [L_val, V]
                    logp0[:, EOS_ID_V3] = -1e4
                    best_lp0, _ = logp0.max(dim=-1)

                    # Branch on the single lowest-confidence active slot in [0..L_val-1]
                    branch_pos = int(torch.argmin(best_lp0).item())
                    b_vals, b_ids = logp0[branch_pos].topk(min(branches_per_len, VOCAB_SIZE_V3))
                    B_br = len(b_ids)

                    cur = torch.full((B_br, MAX_OUT_LEN), EOS_ID_V3, dtype=torch.long, device=dev)
                    cur[:, :L_val] = MASK_ID_V3
                    locked = torch.ones((B_br, MAX_OUT_LEN), dtype=torch.bool, device=dev)
                    locked[:, :L_val] = False
                    scores = torch.zeros((B_br, MAX_OUT_LEN), dtype=torch.float32, device=dev)
                    for bi in range(B_br):
                        cur[bi, branch_pos] = b_ids[bi]
                        locked[bi, branch_pos] = True
                        scores[bi, branch_pos] = b_vals[bi]

                    br_enc = {k: v.expand(B_br, *([-1] * (v.ndim - 1))) for k, v in one_enc.items()}
                    br_site = site_t.expand(B_br)
                    br_mode = mode_t.expand(B_br)
                    br_len = L_t.expand(B_br)
                    br_z = z_edit.expand(B_br, -1)

                    for r in range(n_rounds):
                        n_rem = int((~locked[0, :L_val]).sum().item())
                        if n_rem == 0:
                            break
                        lg, _ = self.decode_masked(br_enc, br_site, br_mode, cur, br_len, z_edit=br_z)
                        lp = F.log_softmax(lg[:, :L_val], dim=-1)
                        lp[:, :, EOS_ID_V3] = -1e4
                        max_lp, max_id = lp.max(dim=-1)  # [B_br, L_val]
                        k_unmask = n_rem if r == n_rounds - 1 else max(1, (n_rem + (n_rounds - r) - 1) // (n_rounds - r))
                        for bi in range(B_br):
                            rem_pos = torch.nonzero(~locked[bi, :L_val], as_tuple=False).squeeze(-1)
                            if rem_pos.numel() == 0:
                                continue
                            rem_conf = max_lp[bi, rem_pos]
                            take = rem_pos[rem_conf.topk(min(k_unmask, rem_pos.numel())).indices]
                            cur[bi, take] = max_id[bi, take]
                            scores[bi, take] = max_lp[bi, take]
                            locked[bi, take] = True

                    for bi in range(B_br):
                        seq = [int(cur[bi, t].item()) for t in range(L_val)]
                        tok_score = float(scores[bi, :L_val].sum().item())
                        norm_score = s_lp + 0.8 * l_lp + tok_score / (L_val ** 0.75)
                        results.append((norm_score, site_i, 0, seq))

        results.sort(key=lambda x: -x[0])
        return results


def permute_canon_batch_v3_gpu(batch: dict[str, torch.Tensor]) -> dict[str, torch.Tensor]:
    """Randomly permute `<V*>`, `<F*>`, `<FN*>`, `<C*>`, and `<T*>` slots on GPU per batch."""
    dev = batch["sym_meta"].device
    perm = torch.arange(VOCAB_SIZE_V3, device=dev)
    off = N_FIXED_V3
    for count in (N_VARS, N_FIELDS, N_FUNCS, N_CONSTS, N_TYPES):
        perm[off:off + count] = off + torch.randperm(count, device=dev)
        off += count
    inv_perm = torch.empty_like(perm)
    inv_perm[perm] = torch.arange(VOCAB_SIZE_V3, device=dev)

    out = dict(batch)
    out["sym_meta"] = batch["sym_meta"][:, inv_perm, :]
    out["draft_ids"] = perm[batch["draft_ids"]]
    out["out_target"] = perm[batch["out_target"]]
    return out


def collate_canon_batch_v3(
    items: Sequence[dict],
    device: torch.device,
    trim_pad: bool = False,
) -> dict[str, torch.Tensor]:
    def _f(key):
        return torch.from_numpy(np.stack([x[key] for x in items], axis=0)).to(device=device, dtype=torch.float32)

    def _l(key):
        return torch.from_numpy(np.stack([x[key] for x in items], axis=0)).to(device=device, dtype=torch.long)

    def _b(key):
        return torch.from_numpy(np.stack([x[key] for x in items], axis=0)).to(device=device, dtype=torch.bool)

    eff_mask = _b("eff_mask")
    draft_mask = _b("draft_mask")
    max_k = max(1, int(eff_mask.sum(dim=1).max().item())) if trim_pad else eff_mask.size(1)
    max_l = max(1, int(draft_mask.sum(dim=1).max().item())) if trim_pad else draft_mask.size(1)

    batch = {
        "sym_meta": _f("sym_meta"),
        "eff_feats": _f("eff_feats")[:, :max_k],
        "form_cur": _l("form_cur")[:, :max_k],
        "form_tgt": _l("form_tgt")[:, :max_k],
        "op_cur": _l("op_cur")[:, :max_k],
        "op_tgt": _l("op_tgt")[:, :max_k],
        "eff_mask": eff_mask[:, :max_k],
        "eff_adj": _f("eff_adj")[:, :, :max_k, :max_k],
        "draft_ids": _l("draft_ids")[:, :max_l],
        "draft_aux": _f("draft_aux")[:, :max_l],
        "draft_mask": draft_mask[:, :max_l],
        "site_target": torch.tensor([x["site_target"] for x in items], dtype=torch.long, device=device),
        "mode_target": torch.tensor([x["mode_target"] for x in items], dtype=torch.long, device=device),
        "len_target": torch.tensor([x["len_target"] for x in items], dtype=torch.long, device=device),
        "out_target": _l("out_target"),
        "draft_gids": torch.tensor([x["draft_gid"] for x in items], dtype=torch.long, device=device),
        "bit_gids": torch.tensor([x["bit_gid"] for x in items], dtype=torch.long, device=device),
        "tok_gids": torch.tensor([x["tok_gid"] for x in items], dtype=torch.long, device=device),
    }
    if "j_ce" in items[0]:
        batch["j_ce"] = _f("j_ce")[:, :max_l, :max_k]

    if "j_rel_idx" in items[0]:
        B = len(items)
        j_rel = torch.zeros((B, 5, max_l, max_k), dtype=torch.float32)
        for bi, it in enumerate(items):
            idx = it["j_rel_idx"]
            val = it["j_rel_val"]
            if idx.size > 0:
                c_i = idx[0]
                t_i = idx[1]
                k_i = idx[2]
                m = (t_i < max_l) & (k_i < max_k)
                if m.any():
                    j_rel[bi, c_i[m], t_i[m], k_i[m]] = torch.from_numpy(val[m].astype(np.float32))
        batch["j_rel"] = j_rel.to(device=device)

    return batch
