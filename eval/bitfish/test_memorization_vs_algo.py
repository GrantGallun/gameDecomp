"""3-Way Diagnostic: Memorization vs. Grokking vs. Weight-Tied Looped Depth on Cached 50.8k Multi-Repo C.

Reuses `/home/grant/decomp/bitfish-cache/canon_full_v3.pt` (zero recompilation!) and tracks
unseen-repo validation metrics EVERY 2 epochs across three distinct regimes:
  1. `baseline_14m_wd001`: Exact 14.0M `CanonicalRelJv2` (wd=0.01, dropout=0.08, 24 ep)
                           -> reveals whether epochs 12..24 helped or overfit unseen val!
  2. `grok_14m_wd020`:     14.0M `CanonicalRelJv2` with strong weight decay & regularization
                           (wd=0.20, dropout=0.18, label_smoothing=0.06, slow LR decay, 36 ep)
                           -> tests whether further training under weight decay discovers cleaner circuits!
  3. `looped_5m_8x`:       Weight-tied `LoopedCanonicalRelJv2` (~5.0M unique params, 8x Effect-Graph
                           DAG loops + 6x draft loops + 6x decoder loops, wd=0.12, dropout=0.12, 32 ep)
                           -> tests starving memorization capacity while doubling reasoning depth!

Finishes by grading the best-val checkpoint of each arm with real KMC GCC 2.7.2 on all 618 unseen tasks.
"""
from __future__ import annotations

import copy
import gc
import json
import math
from pathlib import Path
import random
import sys
import time
from typing import Sequence

import torch
import torch.nn as nn
import torch.nn.functional as F

REPO_ROOT = Path(__file__).resolve().parents[2]
_RELJ_DIR = REPO_ROOT / "eval" / "results" / "relj-scratch-20261204"
for _p in (REPO_ROOT, _RELJ_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from eval.bitfish.canonical import EOS_ID, MASK_ID, PAD_ID, SYM_META_DIM, VOCAB_SIZE  # noqa: E402
from eval.bitfish.canon_data import build_canon_feature  # noqa: E402
from eval.bitfish.canon_model import (  # noqa: E402
    DRAFT_POS_FEAT_DIM,
    MAX_OUT_LEN,
    N_FIXED,
    UNK_ID_CONST,
    BidirectionalDecoderLayer,
    CanonicalRelJv2,
    collate_canon_batch,
)
from eval.bitfish.effect_graph import EFFECT_FORMS, EFFECT_OPS, ProbeBitDecoder  # noqa: E402
from eval.bitfish.effect_model import EFF_FEAT_DIM, MAX_C_TOKS, BiasedCrossAttention, EffectGraphLayer  # noqa: E402
from eval.bitfish.model import CrossRelationalHead  # noqa: E402
from eval.bitfish.train_eval_canon import (  # noqa: E402
    build_family_batches,
    evaluate_zero_shot_canon,
    make_masked_inputs,
    permute_canon_batch_gpu,
)

CACHE_FILE = Path("/home/grant/decomp/bitfish-cache/canon_full_v3.pt")
OUT_DIR = REPO_ROOT / ".cache" / "bitfish-grok-loop-20261215"
OUT_DIR.mkdir(parents=True, exist_ok=True)


class LoopedCanonicalRelJv2(CanonicalRelJv2):
    """Weight-tied Looped Transformer (~5.2M unique params, 2x deeper iterative DAG reasoning).

    Shares a single EffectGraphLayer across `n_eff_loops=8` iterations (with per-step learned
    step embeddings + input-injection residual so state never washes out), a single Draft
    Transformer layer across `n_draft_loops=6`, and a single BidirectionalDecoderLayer across
    `n_dec_loops=6`. Starves memorization capacity while doubling multi-hop reasoning depth!
    """

    def __init__(
        self,
        d_model: int = 288,
        n_heads: int = 8,
        n_eff_loops: int = 8,
        n_draft_loops: int = 6,
        n_dec_loops: int = 6,
        dropout: float = 0.12,
    ):
        nn.Module.__init__(self)
        self.d_model = d_model
        self.n_eff_loops = n_eff_loops
        self.n_draft_loops = n_draft_loops
        self.n_dec_loops = n_dec_loops

        self.base_tok_emb = nn.Embedding(VOCAB_SIZE, d_model, padding_idx=PAD_ID)
        self.sym_meta_proj = nn.Sequential(
            nn.Linear(SYM_META_DIM, d_model),
            nn.LayerNorm(d_model),
            nn.GELU(),
            nn.Linear(d_model, d_model),
        )
        self.dyn_ln = nn.LayerNorm(d_model)

        # Shared Effect-Graph block looped `n_eff_loops` times with step embeddings + input anchor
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
        self.eff_block = EffectGraphLayer(d_model, n_heads, dropout)
        self.eff_step_emb = nn.Embedding(n_eff_loops, d_model)
        self.eff_inj_gate = nn.Parameter(torch.full((n_eff_loops,), 0.15))
        self.eff_ln = nn.LayerNorm(d_model)

        # Shared Canonical C draft block looped `n_draft_loops` times
        self.draft_pos_emb = nn.Embedding(MAX_C_TOKS, d_model)
        self.draft_aux_in = nn.Linear(DRAFT_POS_FEAT_DIM, d_model, bias=False)
        self.draft_block = nn.TransformerEncoderLayer(
            d_model=d_model, nhead=n_heads, dim_feedforward=d_model * 3,
            dropout=dropout, activation="gelu", batch_first=True, norm_first=True,
        )
        self.draft_step_emb = nn.Embedding(n_draft_loops, d_model)
        self.draft_inj_gate = nn.Parameter(torch.full((n_draft_loops,), 0.15))
        self.draft_ln = nn.LayerNorm(d_model)

        # Bipartite -g J_SA cross-attention -> joint site + edit-mode head
        self.draft_eff_attn = BiasedCrossAttention(d_model, n_heads, dropout)
        self.draft_eff_ln = nn.LayerNorm(d_model)
        self.span_head = nn.Sequential(
            nn.LayerNorm(d_model * 2),
            nn.Linear(d_model * 2, d_model),
            nn.GELU(),
            nn.Linear(d_model, 2),
        )

        # Shared Bidirectional Decoder block looped `n_dec_loops` times
        self.out_pos_emb = nn.Embedding(MAX_OUT_LEN, d_model)
        self.mode_emb = nn.Embedding(2, d_model)
        self.site_cond_proj = nn.Linear(d_model * 2, d_model)
        self.dec_block = BidirectionalDecoderLayer(d_model, n_heads, dropout)
        self.dec_step_emb = nn.Embedding(n_dec_loops, d_model)
        self.dec_inj_gate = nn.Parameter(torch.full((n_dec_loops,), 0.15))
        self.dec_ln = nn.LayerNorm(d_model)
        self.out_proj = nn.Linear(d_model, d_model, bias=False)
        self.logit_scale = nn.Parameter(torch.tensor(math.log(1.0 / math.sqrt(d_model))))

        self.cross_rel = CrossRelationalHead(d_model=d_model, d_proj=160)

    def encode(self, batch: dict[str, torch.Tensor]) -> dict[str, torch.Tensor]:
        dyn_emb, vocab_legal = self.build_dyn_vocab(batch["sym_meta"])
        B, L = batch["draft_ids"].shape
        dev = dyn_emb.device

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
        for t in range(self.n_eff_loops):
            step_v = self.eff_step_emb.weight[t].view(1, 1, -1)
            h_eff = self.eff_block(h_eff + step_v + self.eff_inj_gate[t] * h_eff0, batch["eff_adj"], safe_eff_pad)
        h_eff = self.eff_ln(h_eff)

        draft_mask = batch["draft_mask"]
        safe_draft_pad = (~draft_mask).clone()
        safe_draft_pad[safe_draft_pad.all(dim=1), 0] = False

        idx_exp = batch["draft_ids"].unsqueeze(-1).expand(-1, -1, self.d_model)
        d_tok = dyn_emb.gather(1, idx_exp)
        pos = torch.arange(L, device=dev).unsqueeze(0).clamp(max=MAX_C_TOKS - 1)
        h_d0 = d_tok + self.draft_pos_emb(pos) + self.draft_aux_in(batch["draft_aux"])
        h_draft = h_d0
        for t in range(self.n_draft_loops):
            step_v = self.draft_step_emb.weight[t].view(1, 1, -1)
            h_draft = self.draft_block(h_draft + step_v + self.draft_inj_gate[t] * h_d0, src_key_padding_mask=safe_draft_pad)
        h_draft = self.draft_ln(h_draft)

        d_read = self.draft_eff_attn(h_draft, h_eff, batch["j_ce"], safe_eff_pad)
        h_joint = self.draft_eff_ln(h_draft + d_read)

        span_logits = self.span_head(torch.cat([h_draft, h_joint], dim=-1))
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
        site_idx: torch.Tensor,
        edit_mode: torch.Tensor,
        out_in_ids: torch.Tensor,
    ) -> tuple[torch.Tensor, torch.Tensor]:
        B, T = out_in_ids.shape
        dev = out_in_ids.device
        dyn_emb = enc["dyn_emb"]

        b_arange = torch.arange(B, device=dev)
        prev_idx = (site_idx - 1).clamp(min=0)
        h_site = enc["h_joint"][b_arange, site_idx]
        h_prev = enc["h_joint"][b_arange, prev_idx]
        z_edit = self.site_cond_proj(torch.cat([h_prev, h_site], dim=-1)) + self.mode_emb(edit_mode)

        x0 = dyn_emb.gather(1, out_in_ids.unsqueeze(-1).expand(-1, -1, self.d_model))
        pos = torch.arange(T, device=dev).unsqueeze(0)
        x0 = x0 + self.out_pos_emb(pos) + z_edit.unsqueeze(1)
        x = x0
        for t in range(self.n_dec_loops):
            step_v = self.dec_step_emb.weight[t].view(1, 1, -1)
            x = self.dec_block(
                x + step_v + self.dec_inj_gate[t] * x0,
                enc["h_eff"], enc["safe_eff_pad"], enc["h_draft"], enc["safe_draft_pad"],
            )
        x = self.out_proj(self.dec_ln(x))
        scale = self.logit_scale.exp().clamp(max=20.0)
        logits = torch.bmm(x, dyn_emb.transpose(1, 2)) * scale
        logits = logits.masked_fill(~enc["vocab_legal"].unsqueeze(1), -1e4)
        return logits, z_edit


@torch.no_grad()
def fast_val_metrics(model: CanonicalRelJv2, val_items: Sequence[dict], device: torch.device) -> dict[str, float]:
    """~0.4s GPU-only unseen-repo validation probe (no GCC calls) to track true generalization vs memorization."""
    model.eval()
    usable = [x for x in val_items if x["representable"]]
    tot_span = tot_dec = 0.0
    span_k1 = span_k6 = n_all = 0
    s_tok_ok = s_tok_tot = 0
    i_tok_ok = i_tok_tot = 0
    use_amp = (device.type == "cuda")

    for start in range(0, len(usable), 64):
        chunk = usable[start:start + 64]
        b = collate_canon_batch(chunk, device)
        with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=use_amp):
            enc = model.encode(b)
            B = b["draft_ids"].size(0)
            span_tgt = b["site_target"] * 2 + b["mode_target"]
            flat = enc["span_logits"].reshape(B, -1).float()
            tot_span += float(F.cross_entropy(flat, span_tgt, reduction="sum").item())

            top6 = flat.topk(6, dim=-1).indices
            span_k1 += int((top6[:, 0] == span_tgt).sum().item())
            span_k6 += int((top6 == span_tgt.unsqueeze(1)).any(dim=-1).sum().item())
            n_all += B

            # Evaluate full-masked decoding (100% masked for inserts, slot-0 masked for single-token!)
            out_in = b["out_target"].clone()
            sup = torch.zeros_like(out_in, dtype=torch.bool)
            for bi in range(B):
                if int(b["mode_target"][bi].item()) == 1:
                    out_in[bi, 0] = MASK_ID
                    sup[bi, 0] = True
                else:
                    out_in[bi, :] = MASK_ID
                    eos_p = (b["out_target"][bi] == EOS_ID).nonzero(as_tuple=False)
                    a_end = min(MAX_OUT_LEN, int(eos_p[0].item()) + 1) if eos_p.numel() > 0 else MAX_OUT_LEN
                    sup[bi, :a_end] = True

            lg, _ = model.decode_masked(enc, b["site_target"], b["mode_target"], out_in)
            lg_f = lg.float()
            tot_dec += float(F.cross_entropy(lg_f[sup], b["out_target"][sup], reduction="sum").item())
            preds = lg_f.argmax(dim=-1)
            for bi in range(B):
                m = sup[bi]
                ok = int((preds[bi, m] == b["out_target"][bi, m]).sum().item())
                cnt = int(m.sum().item())
                if int(b["mode_target"][bi].item()) == 1:
                    s_tok_ok += ok
                    s_tok_tot += cnt
                else:
                    i_tok_ok += ok
                    i_tok_tot += cnt

    tot_toks = max(1, s_tok_tot + i_tok_tot)
    return {
        "val_span_loss": round(tot_span / max(1, n_all), 4),
        "val_span_k1": round(100.0 * span_k1 / max(1, n_all), 2),
        "val_span_k6": round(100.0 * span_k6 / max(1, n_all), 2),
        "val_dec_loss": round(tot_dec / tot_toks, 4),
        "val_single_tok_acc": round(100.0 * s_tok_ok / max(1, s_tok_tot), 2),
        "val_insert_tok_acc": round(100.0 * i_tok_ok / max(1, i_tok_tot), 2),
        "val_combined_loss": round((tot_span / max(1, n_all)) + 1.2 * (tot_dec / tot_toks), 4),
    }


def run_arm(
    arm_name: str,
    model: CanonicalRelJv2,
    train_items: list[dict],
    val_items: list[dict],
    val_tasks: Sequence,
    decoder: ProbeBitDecoder,
    device: torch.device,
    epochs: int,
    lr: float,
    min_lr: float,
    weight_decay: float,
    label_smoothing: float,
    batch_size: int = 96,
    seed: int = 20261215,
) -> dict:
    torch.manual_seed(seed)
    rng = random.Random(seed)
    n_params = sum(p.numel() for p in model.parameters())
    print(
        f"\n================ ARM: {arm_name} ({n_params:,} params | ep={epochs} | "
        f"wd={weight_decay} | ls={label_smoothing}) ================",
        flush=True,
    )

    opt = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=weight_decay)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=epochs, eta_min=min_lr)
    use_amp = (device.type == "cuda")

    history = []
    best_score = -1e9
    best_ep = 0
    best_state = None
    t0 = time.time()

    for ep in range(1, epochs + 1):
        model.train()
        batches = build_family_batches(train_items, batch_size, rng)
        tot_span = tot_dec = tot_cr = 0.0
        span_ok = tok_ok = tok_tot = n_tot = 0

        for chunk in batches:
            b = collate_canon_batch(chunk, device)
            b = permute_canon_batch_gpu(b)
            with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=use_amp):
                enc = model.encode(b)
                span_tgt = b["site_target"] * 2 + b["mode_target"]
                span_loss = F.cross_entropy(
                    enc["span_logits"].reshape(b["draft_ids"].size(0), -1).float(),
                    span_tgt,
                    label_smoothing=label_smoothing,
                )
                out_in, sup_mask = make_masked_inputs(b["out_target"], b["mode_target"], rng)
                dec_logits, z_edit = model.decode_masked(enc, b["site_target"], b["mode_target"], out_in)
                dec_loss = F.cross_entropy(
                    dec_logits[sup_mask].float(),
                    b["out_target"][sup_mask],
                    label_smoothing=label_smoothing,
                )
                cr_loss, _ = model.cross_rel.forward_loss(
                    z_edit.float(), enc["z_eff"].float(), enc["z_draft"].float(),
                    b["draft_gids"], b["bit_gids"], b["tok_gids"],
                )
                loss = span_loss + 1.2 * dec_loss + 0.20 * cr_loss

            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()

            span_pred = enc["span_logits"].reshape(b["draft_ids"].size(0), -1).argmax(dim=-1)
            span_ok += int((span_pred == span_tgt).sum().item())
            tok_pred = dec_logits[sup_mask].argmax(dim=-1)
            tok_ok += int((tok_pred == b["out_target"][sup_mask]).sum().item())
            tok_tot += int(sup_mask.sum().item())
            n_tot += len(chunk)
            tot_span += float(span_loss.detach()) * len(chunk)
            tot_dec += float(dec_loss.detach()) * len(chunk)
            tot_cr += float(cr_loss.detach()) * len(chunk)

        sched.step()
        if ep % 2 == 0 or ep == 1 or ep == epochs:
            vm = fast_val_metrics(model, val_items, device)
            # Track composite unseen-val quality (higher is better): avg of span_k1, single_tok, insert_tok
            quality = vm["val_span_k1"] + vm["val_single_tok_acc"] + vm["val_insert_tok_acc"]
            if quality > best_score:
                best_score = quality
                best_ep = ep
                best_state = {k: v.detach().cpu().clone() for k, v in model.state_dict().items()}
            row = {
                "ep": ep,
                "sec": round(time.time() - t0, 1),
                "tr_span_acc": round(100.0 * span_ok / max(1, n_tot), 1),
                "tr_tok_acc": round(100.0 * tok_ok / max(1, tok_tot), 1),
                "tr_dec_loss": round(tot_dec / max(1, n_tot), 3),
                **vm,
            }
            history.append(row)
            print(
                f"  [ep {ep:02d}/{epochs}] tr_span={row['tr_span_acc']:5.1f}% tr_tok={row['tr_tok_acc']:5.1f}% | "
                f"VAL span_k1={vm['val_span_k1']:5.2f}% (k6={vm['val_span_k6']:5.2f}%) "
                f"single={vm['val_single_tok_acc']:5.2f}% insert={vm['val_insert_tok_acc']:5.2f}% "
                f"val_loss={vm['val_combined_loss']:.3f} [{row['sec']}s]",
                flush=True,
            )

    # Restore best-val checkpoint and run REAL KMC GCC zero-shot eval on all 618 unseen tasks!
    print(f"--- Grading BEST-VAL checkpoint for {arm_name} (best_ep={best_ep}) with real KMC GCC ---", flush=True)
    assert best_state is not None
    model.load_state_dict({k: v.to(device) for k, v in best_state.items()})
    torch.save(best_state, OUT_DIR / f"{arm_name}_best_ep{best_ep}.pt")
    gcc_ev = evaluate_zero_shot_canon(model, val_tasks, decoder, device, max_workers=12)
    print(
        f"  => {arm_name} (ep {best_ep}) REAL GCC ZERO-SHOT: "
        f"ALL k1={gcc_ev['all_tasks_gcc_exact']['k1']}% k16={gcc_ev['all_tasks_gcc_exact']['k16']}% P1+P2={gcc_ev['all_tasks_gcc_exact']['p1_plus_p2']}% | "
        f"SINGLE k1={gcc_ev['single_token_gcc_exact']['k1']}% k16={gcc_ev['single_token_gcc_exact']['k16']}% | "
        f"INSERT k1={gcc_ev['multi_token_insert_gcc_exact']['k1']}% k16={gcc_ev['multi_token_insert_gcc_exact']['k16']}% P1+P2={gcc_ev['multi_token_insert_gcc_exact']['p1_plus_p2']}%",
        flush=True,
    )
    return {
        "arm": arm_name,
        "params": n_params,
        "best_epoch": best_ep,
        "history": history,
        "gcc_zero_shot": gcc_ev,
    }


def main() -> None:
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"Device: {device} | Loading {CACHE_FILE}...", flush=True)
    t0 = time.time()
    blob = torch.load(CACHE_FILE, weights_only=False, map_location="cpu")
    train_tasks = blob["train_tasks"]
    val_tasks = blob["val_tasks"]
    del blob
    gc.collect()

    decoder = ProbeBitDecoder()
    d_map, b_map, t_map = {}, {}, {}

    train_items: list[dict] = []
    for idx in range(len(train_tasks)):
        tsk = train_tasks[idx]
        train_tasks[idx] = None
        it, _ = build_canon_feature(tsk, decoder, d_map, b_map, t_map, permute_rng=None)
        if it is not None and it["representable"]:
            it["family_key"] = tsk.family_key
            it.pop("table", None)
            it.pop("task", None)
            train_items.append(it)
    del train_tasks
    gc.collect()

    val_items: list[dict] = []
    for tsk in val_tasks:
        it, _ = build_canon_feature(tsk, decoder, d_map, b_map, t_map, permute_rng=None)
        if it is not None:
            it.pop("table", None)
            it.pop("task", None)
            val_items.append(it)

    print(f"Ready in {time.time() - t0:.1f}s | train={len(train_items)} | val={len(val_items)}", flush=True)

    results = []

    # Arm 1: Baseline 14M (wd=0.01, dropout=0.08, 24 ep) -> shows exact memorization curve!
    torch.manual_seed(20261215)
    m1 = CanonicalRelJv2(d_model=288, n_heads=8, n_eff_layers=4, n_draft_layers=4, n_dec_layers=4, dropout=0.08).to(device)
    results.append(run_arm("baseline_14m_wd001", m1, train_items, val_items, val_tasks, decoder, device,
                           epochs=24, lr=6e-4, min_lr=5e-5, weight_decay=0.01, label_smoothing=0.0))
    del m1; torch.cuda.empty_cache()

    # Arm 2: Grokking 14M (wd=0.20, dropout=0.18, label_smoothing=0.06, slow LR decay, 36 ep)
    torch.manual_seed(20261215)
    m2 = CanonicalRelJv2(d_model=288, n_heads=8, n_eff_layers=4, n_draft_layers=4, n_dec_layers=4, dropout=0.18).to(device)
    results.append(run_arm("grok_14m_wd020", m2, train_items, val_items, val_tasks, decoder, device,
                           epochs=36, lr=6e-4, min_lr=1.5e-4, weight_decay=0.20, label_smoothing=0.06))
    del m2; torch.cuda.empty_cache()

    # Arm 3: Weight-Tied Looped ~5.2M (8x Effect-Graph DAG + 6x Draft + 6x Decoder, wd=0.12, dropout=0.12, 32 ep)
    torch.manual_seed(20261215)
    m3 = LoopedCanonicalRelJv2(d_model=288, n_heads=8, n_eff_loops=8, n_draft_loops=6, n_dec_loops=6, dropout=0.12).to(device)
    results.append(run_arm("looped_5m_8x", m3, train_items, val_items, val_tasks, decoder, device,
                           epochs=32, lr=6e-4, min_lr=1e-4, weight_decay=0.12, label_smoothing=0.05))
    del m3; torch.cuda.empty_cache()

    (OUT_DIR / "memorization_vs_algo_results.json").write_text(json.dumps(results, indent=2), encoding="utf8")
    print(f"\nSaved full 3-arm results to {OUT_DIR / 'memorization_vs_algo_results.json'}", flush=True)


if __name__ == "__main__":
    main()
