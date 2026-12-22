"""Compact Bit-Fished Lock-and-Key Resolver + Training-Only Cross-Relational Similarity Head.

Design principles:
- Zero next-token autoregressive decoding: scores all legal candidates (visible C identifiers,
  core C ops/types/signedness, and exact fished numeric/relocation candidates) in parallel
  via cross-attention over ONLY the fished XOR bit-slices and local C context.
- Zero variable-name memorization: encodes identifiers by parameter/declaration slot & role
  rather than fixed spelling IDs, so parameter permutations transfer zero-shot.
- Training-only CrossRelationalHead: attends across examples in the batch to enforce
  (1) same-draft / different-bits separation (kills draft shortcuts) and
  (2) different-draft / same-bits alignment (forces draft invariance), and diagnoses failures
  into {shortcut_collision, coverage_hole, bit_aliasing} for the AdversarialPermuter.
  Never connected to the scorer/decoder -> zero inference cost and zero crutch collapse.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import re
import struct
from typing import Sequence

import torch
import torch.nn as nn
import torch.nn.functional as F

from eval.bitfish.fovea import BitFovea, decode_word

CORE_VOCAB = (
    "<PAD>", "<UNK>", "<IDENT>", "<CONST>", "<RELOC>",
    "+", "-", "*", "/", "%", "&", "|", "^", "<<", ">>",
    "<", "<=", ">", ">=", "==", "!=", "&&", "||", "!", "~",
    "=", "+=", "-=", "&=", "|=", "^=", "++", "--",
    "char", "short", "int", "long", "float", "double", "void",
    "signed", "unsigned", "const", "return", "if", "else", "for", "while",
    "(", ")", "[", "]", "{", "}", ",", ";", ".", "->", "?", ":",
    "s8", "u8", "s16", "u16", "s32", "u32", "f32",
)
CORE2ID = {tok: i for i, tok in enumerate(CORE_VOCAB)}
_IDENT_RE = re.compile(r"^[A-Za-z_]\w*$")
_PARAM_DECL_RE = re.compile(r"\(([^)]*)\)")

MAX_DIFFS = 8
MAX_DRAFT_TOKS = 48
BIT_SLICE_DIM = 32 + 32 + 32 + 8 + 3 + 32  # xor32 + cur32 + tgt32 + flags8 + meta3 + c32_xor32 = 139
CAND_FEAT_DIM = 32 + 32 + 16 + 14          # val_bits32 + bit_match32 + param_slot16 + flags14 = 94
DRAFT_FEAT_DIM = 16 + 8                    # param_slot16 + local_flags8 = 24


def parse_param_slots(draft_src: str) -> dict[str, int]:
    """Extract parameter names -> ABI argument index (0..7) from function signature."""
    first_line = draft_src.split("{", 1)[0]
    m = _PARAM_DECL_RE.search(first_line)
    if not m:
        return {}
    params_str = m.group(1).strip()
    if not params_str or params_str == "void":
        return {}
    slots: dict[str, int] = {}
    for idx, part in enumerate(params_str.split(",")):
        ids = re.findall(r"[A-Za-z_]\w*", part)
        if ids:
            slots[ids[-1]] = idx
    return slots


def parse_local_var_slots(draft_src: str, param_slots: dict[str, int]) -> dict[str, int]:
    """Assign deterministic declaration-order slots to non-parameter visible identifiers."""
    slots: dict[str, int] = {}
    next_id = 0
    for tok in re.findall(r"[A-Za-z_]\w*", draft_src):
        if tok in CORE2ID or tok in param_slots or tok in slots:
            continue
        slots[tok] = next_id
        next_id += 1
    return slots


def parse_c_number(tok: str) -> tuple[int | None, float | None]:
    """Parse C integer or float literal -> (u32_bits_or_int, float_val_or_None)."""
    s = tok.strip()
    if not s:
        return None, None
    # Strip C integer suffixes (U, L, UL, etc.)
    clean = re.sub(r"[uUlL]+$", "", s)
    try:
        if clean.lower().startswith("0x"):
            return int(clean, 16) & 0xFFFFFFFF, None
        if clean.startswith(("0", "-0")) and len(clean) > 1 and clean.lstrip("-").isdigit() and not clean.startswith("0."):
            return int(clean, 8) & 0xFFFFFFFF, None
        if re.match(r"^-?\d+$", clean):
            return int(clean, 10) & 0xFFFFFFFF, None
    except ValueError:
        pass
    # Float literal
    if s.endswith(("f", "F")) or "." in s:
        try:
            fv = float(s.rstrip("fF"))
            bits = struct.unpack(">I", struct.pack(">f", fv))[0]
            return bits, fv
        except (ValueError, OverflowError):
            pass
    return None, None


def _bits32_f(v: int) -> list[float]:
    return [float((v >> k) & 1) for k in range(32)]


def _onehot(idx: int, size: int) -> list[float]:
    out = [0.0] * size
    if 0 <= idx < size:
        out[idx] = 1.0
    return out


def featurize_fovea(fovea: BitFovea, max_diffs: int = MAX_DIFFS) -> tuple[list[list[float]], list[bool]]:
    """Convert sparse BitFovea aligned mismatches (and insertion hooks) into [K, BIT_SLICE_DIM]."""
    rows: list[list[float]] = []
    mask: list[bool] = []
    for d in fovea.aligned_diffs[:max_diffs]:
        vec: list[float] = []
        vec.extend(float(b) for b in d.xor_bits())
        vec.extend(float(b) for b in d.cur_bits())
        vec.extend(float(b) for b in d.tgt_bits())
        vec.extend(
            float(d.field_flags[name])
            for name in ("opcode", "rs", "rt", "rd", "shamt", "funct", "imm16", "reloc")
        )
        vec.append(1.0 if d.is_first_divergence else 0.0)
        vec.append(1.0 if d.is_pure_reg_rename else 0.0)
        vec.append(float(d.tgt_idx) / max(1.0, float(fovea.n_tgt)))
        if d.const32_pair is not None:
            vec.extend(_bits32_f(d.const32_pair[0] ^ d.const32_pair[1]))
        else:
            vec.extend([0.0] * 32)
        rows.append(vec)
        mask.append(True)

    # If no aligned diffs (pure insertion), encode first few inserted words + live-in/out hooks!
    if not rows and fovea.insert_blocks:
        for blk in fovea.insert_blocks:
            for w in blk.words:
                if len(rows) >= max_diffs:
                    break
                vec = [1.0] * 32  # xor = all active
                vec.extend([0.0] * 32)
                vec.extend(_bits32_f(w))
                vec.extend([1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0 if blk.relocs else 0.0])
                vec.extend([1.0, 0.0, float(blk.tgt_start) / max(1.0, float(fovea.n_tgt))])
                # Encode live-in/live-out register bitmask in the extra 32 dims
                hook_mask = 0
                for r in (*blk.live_in_regs, *blk.live_out_regs):
                    if 0 <= r < 32:
                        hook_mask |= (1 << r)
                vec.extend(_bits32_f(hook_mask))
                rows.append(vec)
                mask.append(True)

    while len(rows) < max_diffs:
        rows.append([0.0] * BIT_SLICE_DIM)
        mask.append(False)
    return rows, mask


def featurize_draft(
    draft_src: str,
    draft_tokens: Sequence[str],
    site_idx: int,
    max_len: int = MAX_DRAFT_TOKS,
) -> tuple[list[int], list[list[float]], list[bool], int]:
    """Encode a window of C draft tokens around `site_idx` with parameter-slot awareness."""
    param_slots = parse_param_slots(draft_src)
    local_slots = parse_local_var_slots(draft_src, param_slots)
    n = len(draft_tokens)
    half = max_len // 2
    start = max(0, min(site_idx - half, max(0, n - max_len)))
    end = min(n, start + max_len)
    win = draft_tokens[start:end]
    rel_site = max(0, min(len(win) - 1, site_idx - start)) if win else 0

    tok_ids: list[int] = []
    feats: list[list[float]] = []
    mask: list[bool] = []
    for i, tok in enumerate(win):
        abs_i = start + i
        if tok in CORE2ID:
            tid = CORE2ID[tok]
            is_ident = False
        elif _IDENT_RE.match(tok):
            tid = CORE2ID["<IDENT>"]
            is_ident = True
        else:
            num_bits, _ = parse_c_number(tok)
            tid = CORE2ID["<CONST>"] if num_bits is not None else CORE2ID["<UNK>"]
            is_ident = False
        p_slot = param_slots.get(tok, -1)
        l_slot = local_slots.get(tok, -1)
        slot_oh = _onehot(p_slot, 8) + _onehot(l_slot, 8)
        rel_dist = (abs_i - site_idx) / max(1.0, float(max_len))
        num_bits, fv = parse_c_number(tok)
        flags = [
            1.0 if abs_i == site_idx else 0.0,
            1.0 if abs_i == site_idx - 1 else 0.0,
            1.0 if abs_i == site_idx + 1 else 0.0,
            rel_dist,
            1.0 if is_ident else 0.0,
            1.0 if p_slot >= 0 else 0.0,
            1.0 if num_bits is not None else 0.0,
            1.0 if fv is not None else 0.0,
        ]
        tok_ids.append(tid)
        feats.append(slot_oh + flags)
        mask.append(True)

    while len(tok_ids) < max_len:
        tok_ids.append(0)
        feats.append([0.0] * DRAFT_FEAT_DIM)
        mask.append(False)
    return tok_ids, feats, mask, rel_site


def featurize_candidates(
    draft_src: str,
    draft_tokens: Sequence[str],
    site_idx: int,
    candidates: Sequence[str],
    fovea: BitFovea,
) -> tuple[list[int], list[list[float]]]:
    """Encode every candidate token with exact fished-bit compatibility & ABI param-slot alignment."""
    param_slots = parse_param_slots(draft_src)
    local_slots = parse_local_var_slots(draft_src, param_slots)
    cur_tok = draft_tokens[site_idx] if 0 <= site_idx < len(draft_tokens) else ""

    # Collect fished numeric values by kind and exact ABI register bits present in target diff words
    fished_by_kind: dict[str, set[int]] = {}
    fished_relocs: set[str] = set()
    fished_all_u32: list[int] = []
    for fc in fovea.fished_constants:
        if fc.kind == "reloc_sym":
            fished_relocs.add(str(fc.value))
        elif isinstance(fc.value, int):
            u = fc.value & 0xFFFFFFFF
            fished_by_kind.setdefault(fc.kind, set()).add(u)
            fished_all_u32.append(u)
        elif fc.kind == "f32" and isinstance(fc.value, float):
            fbits = struct.unpack(">I", struct.pack(">f", fc.value))[0]
            fished_by_kind.setdefault("f32", set()).add(fbits)
            fished_all_u32.append(fbits)

    # Check which MIPS ABI arg registers ($a0=4..$a3=7) appear in the fished target vs draft diff words!
    tgt_abi_regs: set[int] = set()
    cur_abi_regs: set[int] = set()
    for d in fovea.aligned_diffs:
        td = decode_word(d.tgt_word)
        cd = decode_word(d.cur_word)
        for field_name in ("rs", "rt", "rd"):
            if d.field_flags.get(field_name, False):
                if 4 <= td[field_name] <= 7:
                    tgt_abi_regs.add(td[field_name] - 4)
                if 4 <= cd[field_name] <= 7:
                    cur_abi_regs.add(cd[field_name] - 4)

    c_ids: list[int] = []
    c_feats: list[list[float]] = []
    for cand in candidates:
        num_bits, fv = parse_c_number(cand)
        is_reloc = cand in fished_relocs
        if cand in CORE2ID:
            tid = CORE2ID[cand]
        elif is_reloc:
            tid = CORE2ID["<RELOC>"]
        elif num_bits is not None:
            tid = CORE2ID["<CONST>"]
        elif _IDENT_RE.match(cand):
            tid = CORE2ID["<IDENT>"]
        else:
            tid = CORE2ID["<UNK>"]

        p_slot = param_slots.get(cand, -1)
        l_slot = local_slots.get(cand, -1)
        slot_oh = _onehot(p_slot, 8) + _onehot(l_slot, 8)

        val_bits = _bits32_f(num_bits) if num_bits is not None else [0.0] * 32
        # Bitwise agreement with closest fished constant value (directly exposes 1-bit precision!)
        if num_bits is not None and fished_all_u32:
            best_u = min(fished_all_u32, key=lambda u: ((u ^ num_bits) & 0xFFFFFFFF).bit_count())
            match_bits = [1.0 - float(((best_u ^ num_bits) >> k) & 1) for k in range(32)]
            exact_u32 = float(num_bits in fished_by_kind.get("u32", ()))
            exact_s16 = float(num_bits in fished_by_kind.get("s16", ()) or num_bits in fished_by_kind.get("u16", ()))
            exact_idx2 = float(num_bits in fished_by_kind.get("idx_div2", ()))
            exact_idx4 = float(num_bits in fished_by_kind.get("idx_div4", ()))
            exact_idx8 = float(num_bits in fished_by_kind.get("idx_div8", ()))
            exact_f32 = float(num_bits in fished_by_kind.get("f32", ()))
            exact_sh = float(num_bits in fished_by_kind.get("shamt", ()))
        else:
            match_bits = [0.0] * 32
            exact_u32 = exact_s16 = exact_idx2 = exact_idx4 = exact_idx8 = exact_f32 = exact_sh = 0.0

        flags = [
            1.0 if cand == cur_tok else 0.0,
            1.0 if p_slot >= 0 else 0.0,
            1.0 if p_slot in tgt_abi_regs else 0.0,
            1.0 if p_slot in cur_abi_regs else 0.0,
            1.0 if is_reloc else 0.0,
            1.0 if num_bits is not None else 0.0,
            1.0 if fv is not None else 0.0,
            exact_u32,
            exact_s16,
            exact_idx2,
            exact_idx4,
            exact_idx8,
            exact_f32,
            exact_sh,
        ]
        c_ids.append(tid)
        c_feats.append(val_bits + match_bits + slot_oh + flags)
    return c_ids, c_feats


class CrossRelationalHead(nn.Module):
    """Training-only cross-example attention & contrastive regularizer (never wired to decoder!).

    Enforces:
    1. Same-draft / different-target-bits -> push edit representations apart (kills draft shortcuts).
    2. Different-draft / same-target-bits -> pull edit representations together (forces draft invariance).
    Also provides failure triage (`shortcut_collision`, `coverage_hole`, `bit_aliasing`) for the
    AdversarialPermuter.
    """

    def __init__(self, d_model: int, d_proj: int = 128, temperature: float = 0.12):
        super().__init__()
        self.edit_proj = nn.Sequential(
            nn.LayerNorm(d_model),
            nn.Linear(d_model, d_proj),
            nn.GELU(),
            nn.Linear(d_proj, d_proj),
        )
        self.bit_key = nn.Linear(d_model, d_proj, bias=False)
        self.draft_key = nn.Linear(d_model, d_proj, bias=False)
        self.temperature = temperature

    def forward_loss(
        self,
        z_edit: torch.Tensor,
        z_bit: torch.Tensor,
        z_draft: torch.Tensor,
        draft_group_ids: torch.Tensor,
        bit_group_ids: torch.Tensor,
        target_tok_ids: torch.Tensor,
    ) -> tuple[torch.Tensor, dict[str, float]]:
        """Compute cross-batch contrastive/invariance loss purely from cross-example similarity."""
        B = z_edit.size(0)
        if B < 2:
            zero = z_edit.sum() * 0.0
            return zero, {"push": 0.0, "pull": 0.0}

        e = F.normalize(self.edit_proj(z_edit), dim=-1)  # [B, P]
        sim = torch.matmul(e, e.transpose(0, 1))         # [B, B]
        eye = torch.eye(B, device=z_edit.device, dtype=torch.bool)

        same_draft = (draft_group_ids.unsqueeze(1) == draft_group_ids.unsqueeze(0)) & ~eye
        diff_tgt = (target_tok_ids.unsqueeze(1) != target_tok_ids.unsqueeze(0))
        same_bit = (bit_group_ids.unsqueeze(1) == bit_group_ids.unsqueeze(0)) & ~eye
        diff_draft = (draft_group_ids.unsqueeze(1) != draft_group_ids.unsqueeze(0))

        # 1. Hard negative push: same draft, different target bit-change -> push cosine sim <= 0
        hard_neg_mask = same_draft & diff_tgt
        if hard_neg_mask.any():
            push_loss = F.relu(sim[hard_neg_mask] + 0.1).pow(2).mean()
        else:
            push_loss = z_edit.sum() * 0.0

        # 2. Invariance pull: different draft, same target bit-change -> pull cosine sim -> 1
        inv_pos_mask = diff_draft & same_bit
        if inv_pos_mask.any():
            pull_loss = (1.0 - sim[inv_pos_mask]).pow(2).mean()
        else:
            pull_loss = z_edit.sum() * 0.0

        # 3. Cross-batch InfoNCE on bit-conditioned keys (pulls same-bit neighbors above same-draft distractors)
        if inv_pos_mask.any() and hard_neg_mask.any():
            logits = sim / self.temperature
            logits = logits.masked_fill(eye, -1e4)
            log_p = F.log_softmax(logits, dim=-1)
            has_pos = inv_pos_mask.any(dim=-1)
            pos_logp = (log_p * inv_pos_mask.float()).sum(dim=-1) / inv_pos_mask.float().sum(dim=-1).clamp(min=1.0)
            nce_loss = -pos_logp[has_pos].mean()
        else:
            nce_loss = z_edit.sum() * 0.0

        total = push_loss + pull_loss + 0.5 * nce_loss
        return total, {
            "push": float(push_loss.detach()),
            "pull": float(pull_loss.detach()),
            "nce": float(nce_loss.detach()),
        }

    @torch.no_grad()
    def diagnose_failures(
        self,
        fail_z_bit: torch.Tensor,
        fail_z_draft: torch.Tensor,
        bank_z_bit: torch.Tensor,
        bank_z_draft: torch.Tensor,
        fail_targets: Sequence[str],
        bank_targets: Sequence[str],
    ) -> list[str]:
        """Classify each failure into {shortcut_collision, coverage_hole, bit_aliasing}."""
        if bank_z_bit.size(0) == 0 or fail_z_bit.size(0) == 0:
            return ["coverage_hole"] * fail_z_bit.size(0)
        fb = F.normalize(self.bit_key(fail_z_bit), dim=-1)
        bb = F.normalize(self.bit_key(bank_z_bit), dim=-1)
        fd = F.normalize(self.draft_key(fail_z_draft), dim=-1)
        bd = F.normalize(self.draft_key(bank_z_draft), dim=-1)

        sim_b = torch.matmul(fb, bb.transpose(0, 1))
        sim_d = torch.matmul(fd, bd.transpose(0, 1))
        max_b, best_j = sim_b.max(dim=-1)

        diagnoses: list[str] = []
        for i in range(fail_z_bit.size(0)):
            j = int(best_j[i].item())
            sb = float(max_b[i].item())
            sd = float(sim_d[i, j].item())
            if sb < 0.65:
                diagnoses.append("coverage_hole")
            elif sd > 0.92 and fail_targets[i] != bank_targets[j]:
                diagnoses.append("bit_aliasing")
            else:
                diagnoses.append("shortcut_collision")
        return diagnoses


class BitFishedResolver(nn.Module):
    """Small (~1.2M param) parallel lock-and-key scorer over fished XOR bit-slices + C context."""

    def __init__(self, d_model: int = 192, n_heads: int = 6, dropout: float = 0.05):
        super().__init__()
        self.d_model = d_model
        self.tok_emb = nn.Embedding(len(CORE_VOCAB), d_model, padding_idx=0)
        self.bit_in = nn.Sequential(
            nn.Linear(BIT_SLICE_DIM, d_model),
            nn.LayerNorm(d_model),
            nn.GELU(),
            nn.Linear(d_model, d_model),
        )
        self.draft_in = nn.Linear(DRAFT_FEAT_DIM, d_model, bias=False)
        self.cand_in = nn.Sequential(
            nn.Linear(CAND_FEAT_DIM, d_model),
            nn.LayerNorm(d_model),
            nn.GELU(),
            nn.Linear(d_model, d_model),
        )

        enc_layer = nn.TransformerEncoderLayer(
            d_model=d_model, nhead=n_heads, dim_feedforward=d_model * 3,
            dropout=dropout, activation="gelu", batch_first=True, norm_first=True,
        )
        self.bit_enc = nn.TransformerEncoder(enc_layer, num_layers=2)
        draft_layer = nn.TransformerEncoderLayer(
            d_model=d_model, nhead=n_heads, dim_feedforward=d_model * 3,
            dropout=dropout, activation="gelu", batch_first=True, norm_first=True,
        )
        self.draft_enc = nn.TransformerEncoder(draft_layer, num_layers=2)

        # Cross-attention: site-centered C state reads fished bit-slices -> edit state z_edit
        self.site_bit_attn = nn.MultiheadAttention(d_model, n_heads, dropout=dropout, batch_first=True)
        self.site_bit_ln = nn.LayerNorm(d_model)

        # Lock-and-key candidate cross-attention into fished bit-slices and C draft context
        self.cand_bit_attn = nn.MultiheadAttention(d_model, n_heads, dropout=dropout, batch_first=True)
        self.cand_draft_attn = nn.MultiheadAttention(d_model, n_heads, dropout=dropout, batch_first=True)
        self.cand_ln1 = nn.LayerNorm(d_model)
        self.cand_ln2 = nn.LayerNorm(d_model)
        self.score_head = nn.Sequential(
            nn.LayerNorm(d_model * 3),
            nn.Linear(d_model * 3, d_model),
            nn.GELU(),
            nn.Linear(d_model, 1),
        )

        # Training-only cross-relational similarity head (detached from inference path)
        self.cross_rel = CrossRelationalHead(d_model=d_model, d_proj=128)

    def forward(
        self,
        bit_feats: torch.Tensor,     # [B, K, BIT_SLICE_DIM]
        bit_mask: torch.Tensor,      # [B, K] bool (True=valid)
        draft_ids: torch.Tensor,     # [B, L]
        draft_feats: torch.Tensor,   # [B, L, DRAFT_FEAT_DIM]
        draft_mask: torch.Tensor,    # [B, L] bool (True=valid)
        site_rel: torch.Tensor,      # [B] int
        cand_ids: torch.Tensor,      # [B, M]
        cand_feats: torch.Tensor,    # [B, M, CAND_FEAT_DIM]
        cand_mask: torch.Tensor,     # [B, M] bool (True=valid)
    ) -> dict[str, torch.Tensor]:
        B, M = cand_ids.shape
        bit_pad = ~bit_mask
        # Guard against any all-False row in SDPA
        safe_bit_pad = bit_pad.clone()
        safe_bit_pad[safe_bit_pad.all(dim=1), 0] = False
        draft_pad = ~draft_mask
        safe_draft_pad = draft_pad.clone()
        safe_draft_pad[safe_draft_pad.all(dim=1), 0] = False

        h_bit = self.bit_enc(self.bit_in(bit_feats), src_key_padding_mask=safe_bit_pad)
        h_draft = self.draft_enc(
            self.tok_emb(draft_ids) + self.draft_in(draft_feats),
            src_key_padding_mask=safe_draft_pad,
        )

        # Site query reads fished bits -> compact bit-conditioned edit vector z_edit
        h_site = h_draft[torch.arange(B, device=h_draft.device), site_rel].unsqueeze(1)  # [B, 1, D]
        site_read, _ = self.site_bit_attn(h_site, h_bit, h_bit, key_padding_mask=safe_bit_pad, need_weights=False)
        z_edit = self.site_bit_ln(h_site + site_read).squeeze(1)  # [B, D]

        # Pooled bit and draft summaries for training-only cross-relational router
        bm = bit_mask.float().unsqueeze(-1)
        z_bit = (h_bit * bm).sum(dim=1) / bm.sum(dim=1).clamp(min=1.0)
        dm = draft_mask.float().unsqueeze(-1)
        z_draft = (h_draft * dm).sum(dim=1) / dm.sum(dim=1).clamp(min=1.0)

        # Parallel lock-and-key candidate scoring
        h_cand = self.tok_emb(cand_ids) + self.cand_in(cand_feats)  # [B, M, D]
        cb, _ = self.cand_bit_attn(h_cand, h_bit, h_bit, key_padding_mask=safe_bit_pad, need_weights=False)
        h_cand = self.cand_ln1(h_cand + cb)
        cd, _ = self.cand_draft_attn(h_cand, h_draft, h_draft, key_padding_mask=safe_draft_pad, need_weights=False)
        h_cand = self.cand_ln2(h_cand + cd)

        z_edit_exp = z_edit.unsqueeze(1).expand(-1, M, -1)
        joint = torch.cat([h_cand, z_edit_exp, h_cand * z_edit_exp], dim=-1)
        logits = self.score_head(joint).squeeze(-1).masked_fill(~cand_mask, -1e4)
        return {
            "logits": logits,
            "z_edit": z_edit,
            "z_bit": z_bit,
            "z_draft": z_draft,
        }


def collate_samples(
    samples: Sequence[dict],
    device: torch.device,
) -> dict[str, torch.Tensor]:
    """Collate featurized sample dicts into a padded GPU batch."""
    B = len(samples)
    max_m = max(len(s["cand_ids"]) for s in samples)
    bit_feats = torch.tensor([s["bit_feats"] for s in samples], dtype=torch.float32, device=device)
    bit_mask = torch.tensor([s["bit_mask"] for s in samples], dtype=torch.bool, device=device)
    draft_ids = torch.tensor([s["draft_ids"] for s in samples], dtype=torch.long, device=device)
    draft_feats = torch.tensor([s["draft_feats"] for s in samples], dtype=torch.float32, device=device)
    draft_mask = torch.tensor([s["draft_mask"] for s in samples], dtype=torch.bool, device=device)
    site_rel = torch.tensor([s["site_rel"] for s in samples], dtype=torch.long, device=device)

    cand_ids = torch.zeros((B, max_m), dtype=torch.long, device=device)
    cand_feats = torch.zeros((B, max_m, CAND_FEAT_DIM), dtype=torch.float32, device=device)
    cand_mask = torch.zeros((B, max_m), dtype=torch.bool, device=device)
    targets = torch.full((B,), -1, dtype=torch.long, device=device)

    for i, s in enumerate(samples):
        m = len(s["cand_ids"])
        cand_ids[i, :m] = torch.tensor(s["cand_ids"], dtype=torch.long, device=device)
        cand_feats[i, :m] = torch.tensor(s["cand_feats"], dtype=torch.float32, device=device)
        cand_mask[i, :m] = True
        if "target_idx" in s:
            targets[i] = s["target_idx"]

    out = {
        "bit_feats": bit_feats,
        "bit_mask": bit_mask,
        "draft_ids": draft_ids,
        "draft_feats": draft_feats,
        "draft_mask": draft_mask,
        "site_rel": site_rel,
        "cand_ids": cand_ids,
        "cand_feats": cand_feats,
        "cand_mask": cand_mask,
        "targets": targets,
    }
    if "draft_gid" in samples[0]:
        out["draft_gids"] = torch.tensor([s["draft_gid"] for s in samples], dtype=torch.long, device=device)
        out["bit_gids"] = torch.tensor([s["bit_gid"] for s in samples], dtype=torch.long, device=device)
        out["tok_gids"] = torch.tensor([s["tok_gid"] for s in samples], dtype=torch.long, device=device)
    return out
