"""Unit tests for lossless MIPS ELF32 extraction and raw binary corpus builder."""
from __future__ import annotations

import struct
import subprocess
import sys
from pathlib import Path

import pytest

from tools.raw_binary_units import (
    ELF_MAGIC,
    ELFCLASS32,
    ELFDATA2MSB,
    EM_MIPS,
    SHT_PROGBITS,
    SHT_REL,
    SHT_SYMTAB,
    STT_SECTION,
    extract_elf_function,
)


def _build_synthetic_mips_elf(
    fn_name: str,
    words: list[int],
    relocs: list[tuple[int, int, str, int]] = (),
    rodata: bytes = b"",
    *,
    omit_fn_size: bool = False,
) -> bytes:
    """Construct a valid minimal big-endian MIPS ELF32 .o in pure Python for offline testing."""
    # Sections:
    # 0: NULL
    # 1: .text
    # 2: .rodata
    # 3: .rel.text
    # 4: .symtab
    # 5: .strtab
    # 6: .shstrtab
    shstr_names = [b"", b".text", b".rodata", b".rel.text", b".symtab", b".strtab", b".shstrtab"]
    shstr = bytearray()
    sh_name_offs = []
    for nm in shstr_names:
        sh_name_offs.append(len(shstr))
        shstr.extend(nm + b"\x00")

    text_bytes = b"".join(struct.pack(">I", w) for w in words)

    # Build .strtab and .symtab
    strtab = bytearray(b"\x00")
    syms = [
        # 0: STN_UNDEF
        (0, 0, 0, 0, 0, 0),
    ]
    # 1: .rodata section symbol
    syms.append((0, 0, 0, (0 << 4) | STT_SECTION, 0, 2))
    # 2: fn_name symbol in .text
    fn_name_off = len(strtab)
    strtab.extend(fn_name.encode("utf-8") + b"\x00")
    fn_size = 0 if omit_fn_size else len(text_bytes)
    syms.append((fn_name_off, 0, fn_size, (1 << 4) | 2, 0, 1))  # STB_GLOBAL, STT_FUNC

    sym_lookup: dict[str, int] = {".rodata": 1, fn_name: 2}
    rel_entries = bytearray()
    for off, rtype, sym_name, sym_val in relocs:
        if sym_name not in sym_lookup:
            s_off = len(strtab)
            strtab.extend(sym_name.encode("utf-8") + b"\x00")
            shndx = 2 if sym_name.startswith("$LC") else 0
            sym_lookup[sym_name] = len(syms)
            syms.append((s_off, sym_val, 0, (1 << 4) | 0, 0, shndx))
        s_idx = sym_lookup[sym_name]
        rel_entries.extend(struct.pack(">II", off, (s_idx << 8) | rtype))

    symtab_bytes = b"".join(struct.pack(">IIIBBH", *s) for s in syms)

    def pad4(b: bytes) -> bytes:
        rem = len(b) % 4
        return b if rem == 0 else b + b"\x00" * (4 - rem)

    body = bytearray(52)  # reserve ELF header
    sec_blobs = [b"", text_bytes, rodata, bytes(rel_entries), symtab_bytes, bytes(strtab), bytes(shstr)]
    sec_offs = [0]
    for blob in sec_blobs[1:]:
        while len(body) % 4 != 0:
            body.append(0)
        sec_offs.append(len(body))
        body.extend(blob)

    while len(body) % 4 != 0:
        body.append(0)
    e_shoff = len(body)

    sh_specs = [
        (sh_name_offs[0], 0, 0, 0, 0, 0, 0, 0, 0, 0),
        (sh_name_offs[1], SHT_PROGBITS, 6, 0, sec_offs[1], len(text_bytes), 0, 0, 4, 0),
        (sh_name_offs[2], SHT_PROGBITS, 2, 0, sec_offs[2], len(rodata), 0, 0, 4, 0),
        (sh_name_offs[3], SHT_REL, 0, 0, sec_offs[3], len(rel_entries), 4, 1, 4, 8),
        (sh_name_offs[4], SHT_SYMTAB, 0, 0, sec_offs[4], len(symtab_bytes), 5, 2, 4, 16),
        (sh_name_offs[5], 3, 0, 0, sec_offs[5], len(strtab), 0, 0, 1, 0),
        (sh_name_offs[6], 3, 0, 0, sec_offs[6], len(shstr), 0, 0, 1, 0),
    ]
    for sp in sh_specs:
        body.extend(struct.pack(">10I", *sp))

    ident = ELF_MAGIC + bytes([ELFCLASS32, ELFDATA2MSB, 1]) + b"\x00" * 9
    ehdr = struct.pack(">16sHHIIIIIHHHHHH", ident, 1, EM_MIPS, 1, 0, 0, e_shoff, 0, 52, 0, 0, 40, len(sh_specs), 6)
    body[:52] = ehdr
    return bytes(body)


def test_extract_elf_function_words_relocs_rodata():
    words = [0x27BDFFE8, 0xAFBF0010, 0x0C000000, 0x3C010000, 0xC4200000, 0x03E00008, 0x27BD0018]
    rodata = struct.pack(">f", 1.5)  # 0x3fc00000
    elf = _build_synthetic_mips_elf(
        "compute_step",
        words,
        relocs=[(8, 4, "helper_fn", 0), (12, 5, ".rodata", 0), (16, 6, ".rodata", 0)],
        rodata=rodata,
    )
    rec = extract_elf_function(elf, "compute_step")
    assert rec is not None
    assert rec["words"] == words
    assert len(rec["relocs"]) == 3
    assert rec["relocs"][0]["sym"] == "helper_fn"
    assert rec["relocs"][0]["rname"] == "R_MIPS_26"
    assert rec["relocs"][0]["off"] == 8
    assert rec["rodata"] == [{"section": ".rodata", "size": 4, "hex": "3fc00000"}]
    assert not rec["rodata_truncated"]
    assert len(rec["byte_sig"]) == 24


def test_extract_elf_function_omitted_st_size_and_single_bit_sensitivity():
    w1 = [0x24020001, 0x03E00008, 0x00000000]
    w2 = [0x24020003, 0x03E00008, 0x00000000]  # 1-bit flip
    r1 = extract_elf_function(_build_synthetic_mips_elf("tiny", w1, omit_fn_size=True), "tiny")
    r2 = extract_elf_function(_build_synthetic_mips_elf("tiny", w2, omit_fn_size=True), "tiny")
    assert r1 is not None and r2 is not None
    assert r1["words"] == w1
    assert r2["words"] == w2
    assert r1["byte_sig"] != r2["byte_sig"]


def test_extract_elf_missing_function_returns_none():
    elf = _build_synthetic_mips_elf("alpha", [0x03E00008, 0x00000000])
    assert extract_elf_function(elf, "beta") is None


def test_section_bytes_and_relocation_order_matter():
    raw = _build_synthetic_mips_elf("probe", [1, 2], [(4, 5, ".rodata", 0), (0, 6, ".rodata", 0)],
                                    b"abcd").replace(b".rodata\0", b".data\0\0\0")
    a = extract_elf_function(raw, "probe")
    b = extract_elf_function(raw.replace(b"abcd", b"abce"), "probe")
    assert [r["off"] for r in a["relocs"]] == [4, 0]
    assert a["words"] == b["words"] and a["byte_sig"] != b["byte_sig"]


def test_reject_non_executable_function():
    raw = bytearray(_build_synthetic_mips_elf("probe", [1]))
    headers = struct.unpack_from(">I", raw, 32)[0]
    struct.pack_into(">I", raw, headers + 40 + 8, 2)
    assert extract_elf_function(raw, "probe") is None



def test_kmc_static_initializer_and_pointer_table(tmp_path):
    from tools.compiler_recipes import available
    from tools.raw_binary_units import compile_and_extract_unit
    if not available("kmc-O2"):
        pytest.skip("requires WSL KMC compiler")

    def probe(definition, i):
        rec = compile_and_extract_unit("kmc-O2", "", definition, "probe", tmp_path, f"p{i}")
        assert rec and not rec["rodata_truncated"]
        return rec

    src = "int probe(int i){static int a[3]={1,2,3};return a[i];}"
    a = probe(src, 1)
    b = probe(src.replace("2,3", "2,4"), 2)
    assert a["words"] == b["words"] and a["byte_sig"] != b["byte_sig"]
    assert ".data" in {d["section"] for d in a["rodata"]}
    ptr = "extern int x,y; int *probe(int i){static int *p[2]={&x,&y};return p[i];}"
    a = probe(ptr, 3)
    b = probe(ptr.replace("&x,&y", "&y,&x"), 4)
    assert a["words"] == b["words"] and a["rodata"] == b["rodata"]
    assert any(r["src"] == ".data" for r in a["relocs"])
    assert a["byte_sig"] != b["byte_sig"]

