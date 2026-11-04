"""Tests for the GCC ledger tools.

Each check asserts the tool FIRES on the case it exists for, not only that it
declines on the wrong ones (CLAUDE.md, "the silent decline"):
  - replay reports a mismatch when one recorded change is missing
  - the dump-line map survives GCC's form feeds (the bug that made replay compare 0 dumps)
  - owner_at gives a template continuation line to the insn that printed it
  - wrap() rewrites exactly one definition and refuses anything else

  python3 -m unittest -q test_ledger        (pure Python; the last test needs WSL's ledger build)
"""
from __future__ import annotations

import os
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import build  # noqa: E402
import chains  # noqa: E402
import ledger  # noqa: E402
import replay  # noqa: E402


def s(text):
    b = text.encode("latin1")
    return struct.pack("<I", len(b)) + b


class Stream:
    """Writes ledger records the way ledger_rt.c does."""

    def __init__(self):
        self.b = bytearray(b"GCCLEDG2" + struct.pack("<II", 2, 68))

    def func(self, name, line=1):
        self.b += b"\x50" + s(name) + struct.pack("<I", line)

    def phase(self, name, line, begin):
        self.b += (b"\x40" if begin else b"\x41") + s(name) + struct.pack("<I", line)

    def check(self, fn=0):
        self.b += b"\x6f" + struct.pack("<I", fn)

    def insn(self, uid, kind, text):
        self.b += b"\x60" + struct.pack("<IB", uid, kind) + s(text)

    def order(self, uids):
        self.b += b"\x61" + struct.pack("<I%dI" % len(uids), len(uids), *uids)

    def save(self, path):
        Path(path).write_bytes(bytes(self.b))


INSN_A = '(insn 4 0 5 (set (reg:SI 72) (const_int 1)) -1 (nil) (nil))'
INSN_B = '(insn 5 4 0 (set (reg:SI 73) (reg:SI 72)) -1 (nil) (nil))'
INSN_B2 = '(insn 5 4 0 (set (reg:SI 73) (const_int 1)) -1 (nil) (nil))'
TOPLEV = "\n".join(["/* x */", "\x0c", "void f () {", "    TIMEVAR (dump_time,", "\t     {", "\t       print_rtl (cse_dump_file, insns);",
                    "\t     });", "}"])


class ReplayFires(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        (self.d / "toplev.c").write_text(TOPLEV, encoding="latin1")
        # GCC's dump after cse: insn 5 was rewritten.
        (self.d / "u.c.cse").write_text("\n;; Function f\n\n" + INSN_A + "\n\n" + INSN_B2 + "\n", encoding="latin1")

    def tearDown(self):
        self.tmp.cleanup()

    def ledger_with(self, record_rewrite):
        st = Stream()
        st.func("f")
        st.check()
        st.insn(4, 0, INSN_A)
        st.insn(5, 0, INSN_B)
        st.order([4, 5])
        if record_rewrite:
            st.check(0x1234)
            st.insn(5, 1, INSN_B2)
        st.phase("dump_time", 4, True)
        st.save(self.d / "l.bin")
        return replay.compare(replay.snapshots(self.d / "l.bin", replay.dump_lines(self.d / "toplev.c")), self.d)

    def test_dump_lines_survive_form_feeds(self):
        self.assertEqual(replay.dump_lines(self.d / "toplev.c"), {4: "cse"})

    def test_exact_when_every_change_is_recorded(self):
        rep = self.ledger_with(True)
        self.assertEqual((rep["dumps"], rep["full_equal"], rep["body_mismatch"]), (1, 1, 0))

    def test_fires_when_a_change_is_missing(self):
        rep = self.ledger_with(False)
        self.assertEqual(rep["dumps"], 1)
        self.assertEqual(rep["full_equal"], 0)
        self.assertEqual(rep["body_mismatch"], 1)
        self.assertEqual(rep["first_failures"][0]["uid"], 5)


class Reader(unittest.TestCase):
    def test_unknown_record_is_an_error(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "x.bin"
            p.write_bytes(b"GCCLEDG2" + struct.pack("<II", 2, 68) + b"\xee")
            with self.assertRaises(ValueError):
                list(ledger.read(p))

    def test_round_trip(self):
        st = Stream()
        st.func("f", 3)
        st.b += b"\x01" + struct.pack("<I", 0x8049000)
        st.b += b"\x12" + struct.pack("<III", 0x8049010, 7, 9)
        st.b += b"\x70" + struct.pack("<IIIII", 1, 258, 16, 1, 0xabc) + b"\x00"
        st.b += b"\x75" + struct.pack("<BII", 2, 0, 120) + s("move\t%0,%1")
        with tempfile.TemporaryDirectory() as t:
            st.save(Path(t) / "x.bin")
            got = list(ledger.read(Path(t) / "x.bin"))
        self.assertEqual([r[0] for r in got], ["header", "func", "pc", "cmp", "token", "asm"])
        self.assertEqual(got[3], ("cmp", 0x8049010, 7, 9, 4, False))
        self.assertEqual(got[5], ("asm", 2, 0, 120, "move\t%0,%1"))


class Owners(unittest.TestCase):
    def test_continuation_line_belongs_to_the_insn_that_printed_it(self):
        # insn 39 printed bytes 100-140; insn 33's two-line template printed 140-180.
        iv = [(100, 140, "final_scan_insn", 39, None), (102, 138, "output_asm_insn", 0, "jal\t%1"),
              (140, 180, "final_scan_insn", 33, None), (140, 179, "output_asm_insn", 0, "mtc1\t%1,%0%#\n\tcvt.s.w\t%0,%0"),
              (180, 220, "epilogue", 0, None)]
        self.assertEqual(chains.owner_at(iv, 160), (33, "mtc1\t%1,%0%#\n\tcvt.s.w\t%0,%0", None))
        self.assertEqual(chains.owner_at(iv, 110)[0], 39)
        self.assertEqual(chains.owner_at(iv, 200), (None, None, "epilogue"))
        self.assertEqual(chains.owner_at(iv, 50), (None, None, None))

    def test_token_text(self):
        src = b'# 1 "u.c"\nint g;\nint sum(int *p, int n)\n'
        self.assertEqual(chains.token_text(src, {"end": 13}), "int")
        self.assertEqual(chains.token_text(src, {"end": 15}), "g")
        self.assertEqual(chains.token_text(src, {"end": 16}), ";")
        self.assertEqual(chains.token_text(src, {"end": 30}), "*")


class Wrap(unittest.TestCase):
    SRC = "tree\nmake_node (code)\n     enum tree_code code;\n{\n  return 0;\n}\n"

    def test_fires(self):
        out = build.wrap(self.SRC, "tree", "make_node", "(code)\n     enum tree_code code;", "code", "", "hook (r);")
        self.assertIn("static tree gl_impl_make_node ();", out)
        self.assertIn("r = gl_impl_make_node (code);\n  hook (r);\n  return r;", out)
        self.assertIn("static tree\ngl_impl_make_node (code)\n     enum tree_code code;\n{\n  return 0;", out)

    def test_refuses_unknown_source(self):
        with self.assertRaises(ValueError):
            build.wrap(self.SRC.replace("make_node", "make_nodes"), "tree", "make_node", "(code)\n     enum tree_code code;", "code", "", "")
        with self.assertRaises(ValueError):
            build.wrap(self.SRC + self.SRC, "tree", "make_node", "(code)\n     enum tree_code code;", "code", "", "")


class GasStream:
    """Writes GAS ledger records the way gas_rt.c does."""

    def __init__(self):
        self.b = bytearray(b"GASLEDG1" + struct.pack("<I", 1))

    def line(self, kind, n, text=""):
        self.b += b"\x90" + struct.pack("<BIi", kind, n, n) + s(text) + struct.pack("<IQ", 0, 0)

    def check(self, fn=0):
        self.b += b"\x6f" + struct.pack("<I", fn)

    def frag(self, frag, total, runs, addr=0, fix=None, sec=".text"):
        fix = total if fix is None else fix
        self.b += b"\x80" + struct.pack("<QQ", frag, 0) + s(sec) + struct.pack("<IQIIIIQQII", 0, addr, fix, 0, 1, 0, 0, 0, len(runs), total)
        for start, data in runs:
            self.b += struct.pack("<II", start, len(data)) + data

    def input(self, text):
        self.b += b"\x91" + s("u.s") + struct.pack("<I", len(text)) + text

    def save(self, path):
        Path(path).write_bytes(bytes(self.b))


class Gas(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def swap(self, with_second_frag_record=True):
        """line 1 writes AAAA at 0; line 2 reserves 4..8, then in one check
        writes the branch BBBB at 0 and copies AAAA to 4 (a delay-slot swap)."""
        import gas_ledger
        g = GasStream()
        g.line(0, 1, "addu $sp,$sp,24")
        g.check()
        g.frag(1, 4, [(0, b"\xaa\xaa\xaa\xaa")])
        g.line(1, 1)
        g.line(0, 2, "j $31")
        g.check()
        g.frag(1, 8, [(4, b"\x00\x00\x00\x00")])
        if with_second_frag_record:
            g.check()
            g.frag(1, 8, [(0, b"\xbb\xbb\xbb\xbb\xaa\xaa\xaa\xaa")])
        g.line(1, 2)
        g.save(self.d / "g.bin")
        return gas_ledger

    def test_replay_rebuilds_the_bytes(self):
        gl = self.swap()
        self.assertEqual(gl.replay(self.d / "g.bin"), {".text": b"\xbb" * 4 + b"\xaa" * 4})

    def test_replay_fires_when_a_write_is_missing(self):
        gl = self.swap(with_second_frag_record=False)
        self.assertNotEqual(gl.replay(self.d / "g.bin"), {".text": b"\xbb" * 4 + b"\xaa" * 4})

    def test_copy_is_traced_to_its_first_line(self):
        gl = self.swap()
        h = gl.word_history(self.d / "g.bin")
        self.assertEqual(h[(".text", 4)]["copied_from"]["line"]["line"], 1)
        self.assertNotIn("copied_from", h[(".text", 0)])

    def test_line_map_names_the_mulmul_nop_and_refuses_anything_else(self):
        import gas_ledger
        (self.d / "u.s").write_text("\tmul.s\t$f0,$f2,$f4\n\tmul.s\t$f6,$f8,$f10\n", encoding="latin1")
        g = GasStream()
        g.input(b"\tmul.s\t$f0,$f2,$f4\n\tnop\n\tmul.s\t$f6,$f8,$f10\n")
        g.save(self.d / "g.bin")
        m = gas_ledger.line_map(self.d / "g.bin", self.d / "u.s")
        self.assertEqual((m[1], m[2], m[3]), ((1, "source"), (None, "vr4300_mulmul_fix"), (2, "source")))
        g = GasStream()
        g.input(b"\tmul.s\t$f0,$f2,$f4\n\tadd.s\t$f6,$f8,$f10\n")
        g.save(self.d / "g.bin")
        self.assertEqual(gas_ledger.line_map(self.d / "g.bin", self.d / "u.s")[2], (None, "unexplained"))


LEDGER_BIN = Path.home() / "decomp/experiments/gcc-ledger-v8/bin"
GAS_BIN = Path.home() / "decomp/experiments/gas-ledger-v4/bin/as"
STOCK_AS = Path.home() / "decomp/tools-src/gcc-glass/bin/as"


@unittest.skipUnless(GAS_BIN.exists() and STOCK_AS.exists(), "needs the WSL ledger assembler")
class GasEndToEnd(unittest.TestCase):
    """A real assembly: same object as stock, every content section rebuilt
    from the ledger, and the VR4300 fix's nop found and named."""

    def test_mulmul(self):
        import gas_ledger
        args = ["-G", "0", "-EB", "-mips3", "-O2", "-force-n64align", "-mabi=32"]
        src = "\t.text\n\t.globl\tf\n\t.ent\tf\nf:\n\tmul.s\t$f0,$f2,$f4\n\tmul.s\t$f6,$f8,$f10\n\tj\t$31\n\t.end\tf\n"
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            (d / "u.s").write_text(src, encoding="latin1")
            subprocess.run([str(STOCK_AS), *args, "-o", str(d / "s.o"), "u.s"], cwd=d, check=True)
            subprocess.run(["setarch", "-R", str(GAS_BIN), *args, "-o", str(d / "g.o"), "u.s"], cwd=d, check=True,
                           env={**os.environ, "GAS_LEDGER": str(d / "g.bin")})
            self.assertEqual((d / "g.o").read_bytes(), (d / "s.o").read_bytes())
            rep = gas_ledger.check(d / "g.bin", d / "s.o")
            self.assertEqual((rep["differ"], rep["not_from_frags"]), ([], []))
            self.assertEqual(rep["equal"], rep["sections"])
            m = gas_ledger.line_map(d / "g.bin", d / "u.s")
            self.assertIn((None, "vr4300_mulmul_fix"), m.values())
            # Every word written on a line read_asm inserted is a nop, and there is
            # at least one.  (Here read_asm put one before each mul.s, the first
            # included: its rule is wider than "between two multiplies".)
            h = gas_ledger.word_history(d / "g.bin")
            fixed = [g["word"] for k, g in h.items() if k[0] == ".text" and g["writes"]
                     and m[g["writes"][0]["line"]["line"]] == (None, "vr4300_mulmul_fix")]
            self.assertTrue(fixed)
            self.assertEqual(set(fixed), {"00000000"})


@unittest.skipUnless((LEDGER_BIN / "cc1").exists(), "needs the WSL ledger build")
class EndToEnd(unittest.TestCase):
    """A real compile: the ledger must rebuild all 13 dumps exactly, and give
    every word that comes from an assembly line an owner."""

    def test_probe(self):
        import harvest
        with tempfile.TemporaryDirectory() as t:
            out = Path(t)
            src = "int g;\nint sum(int *p, int n)\n{\n  int s = 0;\n  while (n-- > 0)\n    s += *p++ ^ g;\n  return s;\n}\n"
            r = harvest.one(("probe", src, LEDGER_BIN, out))
            self.assertEqual(r["verdict"], "ok", r)
            self.assertEqual(r["replay"]["dumps"], 13)
            self.assertEqual(r["replay"]["full_equal"], 13)
            c = r["coverage"]
            self.assertEqual(c["asm_line"], c.get("owner_insn", 0) + c.get("owner_prologue", 0) + c.get("owner_epilogue", 0))
            self.assertEqual(c["owner_insn"], c["birth"])
            self.assertEqual(c["birth_in_expansion"], c["expansion_has_tree_token"])
            # Inside start_sequence, get_insns () is the side sequence, so no
            # state check may run there (it made the whole function look as if
            # it left the chain and came back).  The scheduler really does
            # unlink a block and relink it in order, so leave-then-appear is
            # not itself an error; a check at start_sequence's exit is.
            sym = ledger.Symbols(LEDGER_BIN / "cc1")
            at = [sym.function(rec[1]) for rec in ledger.read(out / "probe" / "l.bin.gz") if rec[0] == "check" and rec[1]]
            self.assertIn("reemit_notes", at)          # checks do run inside the passes
            self.assertNotIn("start_sequence", at)


if __name__ == "__main__":
    unittest.main()
