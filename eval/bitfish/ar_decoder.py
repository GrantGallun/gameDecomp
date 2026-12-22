"""Clean 4-Layer Causal Autoregressive (AR) Statement Decoder with Exact Beam Search.

Motivated directly by the causal failure waterfall (`causal_diagnosis.py`, 618 unseen tasks):
  - Fixed-slot `CanonicalRelJv3` loses 69/220 (31.4%) of INSERT K1 strictly to `len_head`
    guessing the wrong upfront length `L` (even after finding the exact right site!).
  - Slot-free `Moldable` removes `len_head` (+3.1% K1), but its soft-target parallel
    binary-tree loss cannot do exact chain-rule beam search (-11.8% K16 vs v3).
  - A causal AR decoder over ONLY the single missing statement (2..24 tokens), conditioned
    on the exact same 8.0M bidirectional Effect-Graph + Draft + `j_ce` encoder, eliminates
    `len_head` AND preserves exact chain-rule probabilities P(t_1..t_L, EOS | enc) for
    fast, batched exact beam search!
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Sequence

import torch
import torch.nn as nn
import torch.nn.functional as F

from eval.bitfish.canon_model_v3 import CanonicalRelJv3
from eval.bitfish.canonical_v3 import EOS_ID_V3, PAD_ID_V3, VOCAB_SIZE_V3

MAX_AR_LEN = 32  # BOS + up to 30 tokens + EOS (no 16-token cap!)


class CausalDecoderLayer(nn.Module):
    """Pre-LN causal self-attention -> cross-attention to Effect-Graph -> cross-attention to Draft -> FFN."""

    def __init__(self, d_model: int, n_heads: int, dropout: float = 0.14):
        super().__init__()
        self.d_model = d_model
        self.n_heads = n_heads
        self.d_head = d_model // n_heads
        self.ln1 = nn.LayerNorm(d_model)
        self.self_attn = nn.MultiheadAttention(d_model, n_heads, dropout=dropout, batch_first=True)
        self.ln2 = nn.LayerNorm(d_model)
        self.eff_attn = nn.MultiheadAttention(d_model, n_heads, dropout=dropout, batch_first=True)
        # Zero-init per-head bias toward [root_inserted, root_diff] MIPS nodes (16 floats/layer, zero-shock!)
        self.eff_bias_w = nn.Parameter(torch.zeros(n_heads, 2))
        self.ln3 = nn.LayerNorm(d_model)
        self.draft_attn = nn.MultiheadAttention(d_model, n_heads, dropout=dropout, batch_first=True)
        self.ln4 = nn.LayerNorm(d_model)
        self.ffn = nn.Sequential(
            nn.Linear(d_model, d_model * 3),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(d_model * 3, d_model),
            nn.Dropout(dropout),
        )
        self.drop = nn.Dropout(dropout)

    @staticmethod
    def _proj_kv(mha: nn.MultiheadAttention, kv_in: torch.Tensor, n_heads: int, d_head: int) -> tuple[torch.Tensor, torch.Tensor]:
        """Project K and V once from an encoder memory tensor [B, S, D] -> ([B, H, S, d_h], [B, H, S, d_h])."""
        D = n_heads * d_head
        w_kv = mha.in_proj_weight[D:]
        b_kv = mha.in_proj_bias[D:] if mha.in_proj_bias is not None else None
        kv = F.linear(kv_in, w_kv, b_kv)
        B, S, _ = kv.shape
        kv = kv.view(B, S, 2, n_heads, d_head).permute(2, 0, 3, 1, 4)
        return kv[0].contiguous(), kv[1].contiguous()

    @staticmethod
    def _proj_q(mha: nn.MultiheadAttention, q_in: torch.Tensor, n_heads: int, d_head: int) -> torch.Tensor:
        D = n_heads * d_head
        w_q = mha.in_proj_weight[:D]
        b_q = mha.in_proj_bias[:D] if mha.in_proj_bias is not None else None
        q = F.linear(q_in, w_q, b_q)
        B, T, _ = q.shape
        return q.view(B, T, n_heads, d_head).transpose(1, 2)

    def precompute_cross_kv(
        self,
        h_eff: torch.Tensor,
        h_draft: torch.Tensor,
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
        k_eff, v_eff = self._proj_kv(self.eff_attn, h_eff, self.n_heads, self.d_head)
        k_draft, v_draft = self._proj_kv(self.draft_attn, h_draft, self.n_heads, self.d_head)
        return k_eff, v_eff, k_draft, v_draft

    def forward_step(
        self,
        x_step: torch.Tensor,  # [N, 1, D]
        self_kv: tuple[torch.Tensor, torch.Tensor] | None,
        cross_kv: tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor],
        eff_attn_bias: torch.Tensor,    # [1, 1, 1, K] float (0.0 or -inf)
        draft_attn_bias: torch.Tensor,  # [1, 1, 1, L] float (0.0 or -inf)
    ) -> tuple[torch.Tensor, tuple[torch.Tensor, torch.Tensor]]:
        """Single-token incremental decode step with exact self-KV + precomputed cross-KV cache."""
        N = x_step.size(0)
        H, dh = self.n_heads, self.d_head

        # 1. Incremental causal self-attention (query is single newest token -> attends to all 0..t)
        q_in = self.ln1(x_step)
        qkv = F.linear(q_in, self.self_attn.in_proj_weight, self.self_attn.in_proj_bias)
        qkv = qkv.view(N, 1, 3, H, dh).permute(2, 0, 3, 1, 4)
        q_s, k_new, v_new = qkv[0], qkv[1], qkv[2]
        if self_kv is not None:
            k_all = torch.cat([self_kv[0], k_new], dim=2)
            v_all = torch.cat([self_kv[1], v_new], dim=2)
        else:
            k_all, v_all = k_new, v_new
        sa = F.scaled_dot_product_attention(q_s, k_all, v_all)
        sa = self.self_attn.out_proj(sa.transpose(1, 2).contiguous().view(N, 1, self.d_model))
        x = x_step + sa

        # 2. Cached cross-attention to Effect-Graph (with learned per-head [root_ins, root_diff] bias)
        k_eff, v_eff, k_draft, v_draft = cross_kv
        q_e = self._proj_q(self.eff_attn, self.ln2(x), H, dh)
        ea = F.scaled_dot_product_attention(
            q_e,
            k_eff.expand(N, -1, -1, -1),
            v_eff.expand(N, -1, -1, -1),
            attn_mask=eff_attn_bias.to(q_e.dtype),
        )
        ea = self.eff_attn.out_proj(ea.transpose(1, 2).contiguous().view(N, 1, self.d_model))
        x = x + ea

        # 3. Cached cross-attention to Draft
        q_d = self._proj_q(self.draft_attn, self.ln3(x), H, dh)
        da = F.scaled_dot_product_attention(
            q_d,
            k_draft.expand(N, -1, -1, -1),
            v_draft.expand(N, -1, -1, -1),
            attn_mask=draft_attn_bias.to(q_d.dtype),
        )
        da = self.draft_attn.out_proj(da.transpose(1, 2).contiguous().view(N, 1, self.d_model))
        x = x + da

        # 4. FFN
        x = x + self.ffn(self.ln4(x))
        return x, (k_all, v_all)

    def forward(
        self,
        x: torch.Tensor,
        causal_mask: torch.Tensor,
        h_eff: torch.Tensor,
        eff_pad: torch.Tensor,
        h_draft: torch.Tensor,
        draft_pad: torch.Tensor,
        eff_root_flags: torch.Tensor | None = None,  # [B, 2, K]
    ) -> torch.Tensor:
        q = self.ln1(x)
        sa, _ = self.self_attn(q, q, q, attn_mask=causal_mask, need_weights=False)
        x = x + self.drop(sa)

        if eff_root_flags is not None:
            B, T, _ = x.shape
            H, dh = self.n_heads, self.d_head
            q_e = self._proj_q(self.eff_attn, self.ln2(x), H, dh)
            k_e, v_e = self._proj_kv(self.eff_attn, h_eff, H, dh)
            e_bias = torch.einsum("hc,bck->bhk", self.eff_bias_w, eff_root_flags.to(self.eff_bias_w.dtype))
            e_bias = e_bias.masked_fill(eff_pad.unsqueeze(1), float("-inf")).unsqueeze(2)  # [B, H, 1, K]
            ea = F.scaled_dot_product_attention(
                q_e, k_e, v_e,
                attn_mask=e_bias.to(q_e.dtype),
                dropout_p=(self.eff_attn.dropout if self.training else 0.0),
            )
            ea = self.eff_attn.out_proj(ea.transpose(1, 2).contiguous().view(B, T, self.d_model))
        else:
            ea, _ = self.eff_attn(self.ln2(x), h_eff, h_eff, key_padding_mask=eff_pad, need_weights=False)
        x = x + self.drop(ea)
        da, _ = self.draft_attn(self.ln3(x), h_draft, h_draft, key_padding_mask=draft_pad, need_weights=False)
        x = x + self.drop(da)
        x = x + self.ffn(self.ln4(x))
        return x


class CausalARDecoder(nn.Module):
    """4-layer causal AR decoder over dynamic canonical vocabulary (`dyn_emb`)."""

    def __init__(self, d_model: int = 288, n_heads: int = 8, n_layers: int = 4, dropout: float = 0.14):
        super().__init__()
        self.mode_emb = nn.Embedding(2, d_model)
        self.site_cond_proj = nn.Linear(d_model * 2, d_model)
        # Zero-init projection of root-inserted MIPS summary so pos0_head sees the inserted block directly!
        self.ins_root_proj = nn.Linear(d_model, d_model, bias=False)
        nn.init.zeros_(self.ins_root_proj.weight)
        self.bos_emb = nn.Parameter(torch.randn(1, 1, d_model) * 0.02)
        self.pos_emb = nn.Embedding(MAX_AR_LEN, d_model)
        self.layers = nn.ModuleList([CausalDecoderLayer(d_model, n_heads, dropout) for _ in range(n_layers)])
        self.ln_out = nn.LayerNorm(d_model)
        self.out_proj = nn.Linear(d_model, d_model, bias=False)
        self.logit_scale = nn.Parameter(torch.tensor(math.log(1.0 / math.sqrt(d_model))))

    def site_context(self, enc: dict[str, torch.Tensor], site_idx: torch.Tensor, mode_idx: torch.Tensor) -> torch.Tensor:
        B = site_idx.size(0)
        ba = torch.arange(B, device=site_idx.device)
        prev_idx = (site_idx - 1).clamp(min=0)
        h_s = enc["h_joint"][ba, site_idx]
        h_p = enc["h_joint"][ba, prev_idx]
        z = self.site_cond_proj(torch.cat([h_p, h_s], dim=-1)) + self.mode_emb(mode_idx)  # [B, D]
        if "z_ins_root" in enc:
            z = z + self.ins_root_proj(enc["z_ins_root"])
        return z

    def forward(
        self,
        enc: dict[str, torch.Tensor],
        site_idx: torch.Tensor,
        mode_idx: torch.Tensor,
        in_tok_ids: torch.Tensor,  # [B, T], position 0 is BOS (PAD_ID_V3), positions 1..T-1 are target tokens
    ) -> tuple[torch.Tensor, torch.Tensor]:
        B, T = in_tok_ids.shape
        dev = in_tok_ids.device
        dyn_emb = enc["dyn_emb"]  # [B, V, D]
        z_edit = self.site_context(enc, site_idx, mode_idx)  # [B, D]

        # Gather dynamic token embeddings for all input tokens
        safe_ids = in_tok_ids.clamp(min=0, max=VOCAB_SIZE_V3 - 1)
        tok_e = torch.gather(dyn_emb, 1, safe_ids.unsqueeze(-1).expand(-1, -1, dyn_emb.size(-1)))
        # Replace slot 0 (BOS) with learned BOS embedding
        bos = self.bos_emb.expand(B, 1, -1)
        tok_e = torch.cat([bos, tok_e[:, 1:]], dim=1) if T > 1 else bos

        pos = torch.arange(T, device=dev).unsqueeze(0)
        x = tok_e + self.pos_emb(pos) + z_edit.unsqueeze(1)

        causal_mask = torch.triu(torch.ones((T, T), dtype=torch.bool, device=dev), diagonal=1)
        eff_root_flags = enc.get("eff_root_flags", None)
        for layer in self.layers:
            x = layer(x, causal_mask, enc["h_eff"], enc["safe_eff_pad"], enc["h_draft"], enc["safe_draft_pad"], eff_root_flags=eff_root_flags)

        h_out = self.out_proj(self.ln_out(x))
        scale = self.logit_scale.exp().clamp(max=20.0)
        logits = torch.bmm(h_out, dyn_emb.transpose(1, 2)) * scale  # [B, T, V]
        # Allow EOS everywhere, mask out illegal/unbound slots
        legal = enc["vocab_legal"].clone()
        legal[:, EOS_ID_V3] = True
        logits = logits.masked_fill(~legal.unsqueeze(1), -1e4)
        return logits, z_edit

    def precompute_memory(self, one_enc: dict[str, torch.Tensor]) -> dict:
        """Precompute cross-attention K/V projections and per-layer root-diff attention biases ONCE per function."""
        cross_kvs = [layer.precompute_cross_kv(one_enc["h_eff"], one_enc["h_draft"]) for layer in self.layers]
        eff_pad = one_enc["safe_eff_pad"]      # [1, K] bool (True=pad)
        draft_pad = one_enc["safe_draft_pad"]  # [1, L] bool (True=pad)
        eff_root_flags = one_enc.get("eff_root_flags", None)  # [1, 2, K]
        eff_biases = []
        for layer in self.layers:
            if eff_root_flags is not None:
                eb = torch.einsum("hc,bck->bhk", layer.eff_bias_w, eff_root_flags.to(layer.eff_bias_w.dtype))
                eb = eb.masked_fill(eff_pad.unsqueeze(1), float("-inf")).unsqueeze(2)  # [1, H, 1, K]
            else:
                eb = torch.zeros((1, 1, 1, eff_pad.size(1)), device=eff_pad.device, dtype=torch.float32)
                eb.masked_fill_(eff_pad.view(1, 1, 1, -1), float("-inf"))
            eff_biases.append(eb)
        draft_bias = torch.zeros((1, 1, 1, draft_pad.size(1)), device=draft_pad.device, dtype=torch.float32)
        draft_bias.masked_fill_(draft_pad.view(1, 1, 1, -1), float("-inf"))
        legal = one_enc["vocab_legal"].clone()  # [1, V]
        legal[:, EOS_ID_V3] = True
        return {
            "cross_kvs": cross_kvs,
            "eff_biases": eff_biases,
            "draft_bias": draft_bias,
            "dyn_emb": one_enc["dyn_emb"],  # [1, V, D]
            "legal": legal,                 # [1, V]
        }

    def forward_step(
        self,
        mem: dict,
        z_edit: torch.Tensor,     # [N, D]
        tok_ids: torch.Tensor,    # [N] (ignored when step_idx == 0; uses bos_emb)
        step_idx: int,
        self_kvs: list[tuple[torch.Tensor, torch.Tensor] | None] | None = None,
    ) -> tuple[torch.Tensor, list[tuple[torch.Tensor, torch.Tensor]]]:
        """Single-token cached AR step for N active spans/beams -> (logits [N, V], new_self_kvs)."""
        N = z_edit.size(0)
        dyn_emb = mem["dyn_emb"]  # [1, V, D]
        if step_idx == 0:
            tok_e = self.bos_emb.expand(N, 1, -1)
        else:
            safe_ids = tok_ids.clamp(min=0, max=VOCAB_SIZE_V3 - 1)
            tok_e = dyn_emb[0, safe_ids].unsqueeze(1)  # [N, 1, D]

        pos_e = self.pos_emb.weight[min(step_idx, MAX_AR_LEN - 1)].view(1, 1, -1)
        x = tok_e + pos_e + z_edit.unsqueeze(1)

        new_kvs: list[tuple[torch.Tensor, torch.Tensor]] = []
        for li, layer in enumerate(self.layers):
            prev_kv = self_kvs[li] if self_kvs is not None else None
            x, kv = layer.forward_step(x, prev_kv, mem["cross_kvs"][li], mem["eff_biases"][li], mem["draft_bias"])
            new_kvs.append(kv)

        h_out = self.out_proj(self.ln_out(x)).squeeze(1)  # [N, D]
        scale = self.logit_scale.exp().clamp(max=20.0)
        logits = torch.matmul(h_out, dyn_emb[0].transpose(0, 1)) * scale  # [N, V]
        logits = logits.masked_fill(~mem["legal"], -1e4)
        return logits, new_kvs


class ARCanonicalRelJ(CanonicalRelJv3):
    """Exact same 8.0M CanonicalRelJv3 encoder (ALL 165/112/24 features & mode_head untouched!)
    paired with the 4-layer CausalARDecoder (~14.23M active params; +0.33M if `n_bridges=2`).
    """

    def __init__(
        self,
        d_model: int = 288,
        n_heads: int = 8,
        dropout: float = 0.14,
        n_adj_channels: int = 3,
        n_rel_channels: int = 1,
        n_bridges: int = 1,
    ):
        super().__init__(
            d_model=d_model,
            n_heads=n_heads,
            dropout=dropout,
            looped=False,
            n_adj_channels=n_adj_channels,
            n_rel_channels=n_rel_channels,
            n_bridges=n_bridges,
        )
        for attr in (
            "mode_emb", "site_cond_proj", "len_eff_attn", "len_ln", "len_head",
            "out_pos_emb", "len_emb", "dec_layers", "dec_ln", "out_proj", "logit_scale",
        ):
            if hasattr(self, attr):
                delattr(self, attr)
        self.ar_dec = CausalARDecoder(d_model=d_model, n_heads=n_heads, n_layers=4, dropout=dropout)

    def load_encoder_warmstart(self, ckpt_path: str | Path, device: torch.device) -> tuple[int, int]:
        sd = torch.load(ckpt_path, map_location=device, weights_only=True)
        own = self.state_dict()
        filtered = {k: v for k, v in sd.items() if k in own and own[k].shape == v.shape}
        missing, _ = self.load_state_dict(filtered, strict=False)
        return len(filtered), len(missing)

    def load_stage3_warmstart(self, ckpt_path: str | Path, device: torch.device) -> tuple[int, int]:
        """Exact zero-shock warm-start from a 14.23M Stage-3 ARCanonicalRelJ checkpoint into v2
        (5-ch relational biases, 5-ch transitive SSA adjacency, 2nd gated cross-attention bridge).
        """
        sd = torch.load(ckpt_path, map_location=device, weights_only=True)
        own = self.state_dict()
        loaded = 0
        with torch.no_grad():
            for k, v in sd.items():
                if k in own and own[k].shape == v.shape:
                    own[k].copy_(v)
                    loaded += 1
                elif k.endswith(".dag_w") and k in own and v.ndim == 2 and own[k].ndim == 2:
                    c_old = min(v.size(1), own[k].size(1))
                    own[k].zero_()
                    own[k][:, :c_old].copy_(v[:, :c_old])
                    loaded += 1
                elif k == "draft_eff_attn.j_w" and k in own and v.ndim == 1 and own[k].ndim == 2:
                    # Old scalar j_ce was ch0 + max(ch1, ch2, ch3); preserve initial scale cleanly!
                    own[k].zero_()
                    own[k][:, :4].copy_(v.unsqueeze(1).expand(-1, 4))
                    loaded += 1
            if self.n_bridges >= 2 and hasattr(self, "draft_eff_attn_mid") and "draft_eff_attn_mid.q_proj.weight" not in sd:
                for sub in ("q_proj.weight", "kv_proj.weight", "out_proj.weight", "j_w"):
                    src_k = f"draft_eff_attn.{sub}"
                    dst_k = f"draft_eff_attn_mid.{sub}"
                    if src_k in own and dst_k in own and own[src_k].shape == own[dst_k].shape:
                        own[dst_k].copy_(own[src_k])
                self.mid_bridge_gate.zero_()
        self.load_state_dict(own, strict=True)
        return loaded, max(0, len(own) - loaded)

    @torch.no_grad()
    def propose_edits_ar(
        self,
        enc: dict[str, torch.Tensor],
        b_idx: int,
        top_spans: int = 6,
        cands_per_replace: int = 4,
        beam_size: int = 5,
        max_out_toks: int = 24,
        len_penalty: float = 0.6,
    ) -> list[tuple[float, int, int, list[int]]]:
        """Exact KV-cached, span-batched beam search over causal AR statement decoder.

        Precomputes cross-attention K/V once per function and batches all `top_spans` & beams
        with incremental self-KV caching: drops O(S * B * T^2 * (L+K)) -> O((L+K) + S * B * T * (L+K+T)).
        """
        dev = enc["h_eff"].device
        one_enc = {k: v[b_idx:b_idx + 1] for k, v in enc.items()}
        flat_span = one_enc["span_logits"][0].reshape(-1)
        span_logp = F.log_softmax(flat_span, dim=-1)
        top_vals, top_flat = span_logp.topk(min(top_spans, flat_span.numel()))

        span_lps = top_vals.tolist()
        span_sites = [f_idx // 2 for f_idx in top_flat.tolist()]
        span_modes = [f_idx % 2 for f_idx in top_flat.tolist()]
        S = len(span_lps)
        if S == 0:
            return []

        # 1. Precompute cross-attention K/V ONCE for the function
        mem = self.ar_dec.precompute_memory(one_enc)

        # 2. Batch ALL top_spans together at Step 0 (BOS)
        exp_enc = {k: v.expand(S, *v.shape[1:]) for k, v in one_enc.items()}
        site_t = torch.tensor(span_sites, dtype=torch.long, device=dev)
        mode_t = torch.tensor(span_modes, dtype=torch.long, device=dev)
        z_spans = self.ar_dec.site_context(exp_enc, site_t, mode_t)  # [S, D]
        bos_ids = torch.full((S,), PAD_ID_V3, dtype=torch.long, device=dev)
        lg0, kvs0 = self.ar_dec.forward_step(mem, z_spans, bos_ids, step_idx=0, self_kvs=None)
        lp0_all = F.log_softmax(lg0, dim=-1)  # [S, V]

        results: list[tuple[float, int, int, list[int]]] = []
        # Collect active INSERT beams across all insert spans simultaneously!
        # Each beam tracks: (span_slot_idx, score, tok_seq_list)
        active_span_idx: list[int] = []
        active_scores: list[float] = []
        active_seqs: list[list[int]] = []
        active_kv_src: list[int] = []
        finished_by_span: dict[int, dict[tuple[int, ...], float]] = {}

        for si_pos in range(S):
            s_lp = span_lps[si_pos]
            site_i = span_sites[si_pos]
            mode_i = span_modes[si_pos]
            lp0 = lp0_all[si_pos].clone()
            lp0[EOS_ID_V3] = -1e4

            if mode_i == 1:
                cur_cid = int(one_enc["draft_ids"][0, site_i].item())
                if 0 <= cur_cid < VOCAB_SIZE_V3:
                    lp0[cur_cid] = -1e4
                vals, ids = lp0.topk(min(cands_per_replace, VOCAB_SIZE_V3))
                for v, tid in zip(vals.tolist(), ids.tolist()):
                    if v > -100:
                        results.append((s_lp + v, site_i, 1, [tid]))
            else:
                finished_by_span[si_pos] = {}
                v0, i0 = lp0.topk(min(beam_size, VOCAB_SIZE_V3))
                for v, tid in zip(v0.tolist(), i0.tolist()):
                    if tid != PAD_ID_V3 and v > -100:
                        active_span_idx.append(si_pos)
                        active_scores.append(float(v))
                        active_seqs.append([int(tid)])
                        active_kv_src.append(si_pos)

        # 3. Batched incremental KV-cached beam search across all INSERT spans simultaneously
        if active_seqs:
            src_t = torch.tensor(active_kv_src, dtype=torch.long, device=dev)
            cur_kvs = [(k.index_select(0, src_t), v.index_select(0, src_t)) for k, v in kvs0]
            cur_z = z_spans.index_select(0, src_t)

            for step_idx in range(1, max_out_toks + 1):
                if not active_seqs:
                    break
                last_toks = torch.tensor([sq[-1] for sq in active_seqs], dtype=torch.long, device=dev)
                lg, next_kvs = self.ar_dec.forward_step(mem, cur_z, last_toks, step_idx=step_idx, self_kvs=cur_kvs)
                lp_last = F.log_softmax(lg, dim=-1)  # [N, V]
                top_v, top_i = lp_last.topk(min(beam_size + 1, VOCAB_SIZE_V3), dim=-1)

                # Group candidate expansions per insert span so each span keeps its own exact top-`beam_size`
                per_span_cands: dict[int, list[tuple[float, int, list[int]]]] = {}
                for bi in range(len(active_seqs)):
                    sp = active_span_idx[bi]
                    base_sc = active_scores[bi]
                    base_sq = active_seqs[bi]
                    s_lp = span_lps[sp]
                    fin = finished_by_span[sp]
                    for tv, ti in zip(top_v[bi].tolist(), top_i[bi].tolist()):
                        if tv < -100:
                            continue
                        nsc = base_sc + tv
                        if ti == EOS_ID_V3:
                            tok_seq = tuple(base_sq)
                            if tok_seq:
                                norm_sc = s_lp + nsc / (max(1, len(tok_seq)) ** len_penalty)
                                if tok_seq not in fin or norm_sc > fin[tok_seq]:
                                    fin[tok_seq] = norm_sc
                        else:
                            per_span_cands.setdefault(sp, []).append((nsc, bi, base_sq + [ti]))

                next_span_idx: list[int] = []
                next_scores: list[float] = []
                next_seqs: list[list[int]] = []
                keep_rows: list[int] = []
                for sp, cands in per_span_cands.items():
                    cands.sort(key=lambda x: -x[0])
                    for sc, parent_bi, sq in cands[:beam_size]:
                        next_span_idx.append(sp)
                        next_scores.append(sc)
                        next_seqs.append(sq)
                        keep_rows.append(parent_bi)

                active_span_idx = next_span_idx
                active_scores = next_scores
                active_seqs = next_seqs
                if keep_rows:
                    kr_t = torch.tensor(keep_rows, dtype=torch.long, device=dev)
                    cur_kvs = [(k.index_select(0, kr_t), v.index_select(0, kr_t)) for k, v in next_kvs]
                    cur_z = cur_z.index_select(0, kr_t)

            for sp, fin in finished_by_span.items():
                site_i = span_sites[sp]
                for seq_t, norm_sc in fin.items():
                    results.append((norm_sc, site_i, 0, list(seq_t)))

        results.sort(key=lambda x: -x[0])
        return results
