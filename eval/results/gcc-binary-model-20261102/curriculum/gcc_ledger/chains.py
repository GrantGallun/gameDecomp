"""Chains: tie every machine word back through everything GCC did to produce it.

For each word of each function:
  word -> assembly line             (KMC assembler listing of a noreorder copy; rtl.asm_words)
  line -> what printed it           (ledger asm records: final_scan_insn / output_asm_insn /
                                     function_prologue / function_epilogue byte ranges)
  insn -> its whole history         (birth, every recorded change with the GCC function and pass)
  birth -> what was being expanded  (expand_expr / expand_assignment / do_jump / expand_expr_stmt
                                     stack at the moment the uid was handed out)
  expansion -> source tokens        (the token the parser had reached when the tree node was made)

coverage() counts how many words have each link, so a gap is a number, not a guess.
rows() emits one record per word: the training-data view of the chain.

  wsl: python3 chains.py <unit dir> --cc1 <ledger cc1> --src <ledger build src>
"""
from __future__ import annotations

import argparse
import bisect
import collections
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent.parent / "gcc-understanding-20261030"))
import rtl  # noqa: E402

import ledger  # noqa: E402

ASM_WHAT = {0: ("final_scan_insn", 1), 1: ("final_scan_insn", 0), 2: ("output_asm_insn", 1), 3: ("output_asm_insn", 0),
            4: ("prologue", 1), 5: ("prologue", 0), 6: ("epilogue", 1), 7: ("epilogue", 0),
            8: ("variable", 1), 9: ("variable", 0)}
EXPAND_KIND = {0: "expand_expr", 1: "expand_assignment", 2: "do_jump", 3: "expand_expr_stmt"}


def code_names(src):
    """rtx and tree code numbers -> names, in definition order, from the build's own .def files."""
    rtx = re.findall(r'^DEF_RTL_EXPR\s*\(\s*\w+\s*,\s*"([^"]+)"', (Path(src) / "rtl.def").read_text(encoding="latin1"), re.M)
    tree = re.findall(r'^DEFTREECODE\s*\(\s*\w+\s*,\s*"([^"]+)"', (Path(src) / "tree.def").read_text(encoding="latin1"), re.M)
    return rtx, tree


class Function:
    def __init__(self, name):
        self.name = name
        self.births = {}          # uid -> birth record
        self.history = collections.defaultdict(list)
        self.intervals = []       # (start, end, kind, uid, text)
        self.final_text = {}      # uid -> last printed text
        self.renumber = {}        # pseudo -> hard reg (last)
        self.decisions = 0        # comparison records seen while compiling this function


def index(path, symbols):
    """One pass over a ledger: per-function births, histories and output ranges."""
    funcs, order = {}, []
    f = None
    gstack, estack, phases, open_asm = [], [], [], []
    tokens, nodes = {}, {}
    token_now = 0
    check_by, seq = None, 0
    for r in ledger.read(path):
        seq += 1
        t = r[0]
        if t == "pc":
            continue
        if t == "cmp" or t == "switch" or t == "cmpf":
            if f:
                f.decisions += 1
            continue
        if t == "enter":
            gstack.append(r[1])
        elif t == "exit":
            while gstack and gstack[-1] != r[1]:
                gstack.pop()
            if gstack:
                gstack.pop()
        elif t == "func":
            name = r[1]
            k = 2
            while name in funcs:
                name = "%s#%d" % (r[1], k)
                k += 1
            f = funcs[name] = Function(name)
            order.append(name)
        elif t == "filescope":
            f = None
        elif t == "token":
            token_now = r[1]
            tokens[r[1]] = {"code": r[2], "end": r[3], "line": r[4], "value": r[5], "directive": r[6]}
        elif t == "node":
            nodes[r[1]] = {"code": r[2], "copy": bool(r[3] & 1), "in_lexer": bool(r[3] & 2), "site": r[4], "from": r[5], "token": r[6]}
        elif t == "expand":
            node = nodes.get(r[2])
            estack.append({"kind": EXPAND_KIND[r[1]], "node": r[2], "code": r[3], "desc": r[6], "decl_rtl": r[7],
                           "node_token": node["token"] if node else None, "token": token_now, "ops": r[5]})
        elif t == "expanded":
            while estack and estack[-1]["node"] != r[2]:
                estack.pop()
            if estack:
                estack.pop()
        elif t == "phase":
            if r[3]:
                phases.append(r[1])
            elif phases:
                phases.pop()
        elif t == "birth" and f:
            top = estack[-1] if estack else None
            f.births[r[1]] = {"seq": seq, "code": r[2], "phase": phases[-1] if phases else "parse", "by": gstack[-1] if gstack else 0,
                              "token": token_now, "expand": dict(top) if top else None, "depth": len(estack)}
        elif t == "check":
            check_by = r[1]
        elif t == "insn" and f:
            f.history[r[1]].append({"seq": seq, "kind": r[2], "by": check_by, "phase": phases[-1] if phases else "parse"})
            if r[2] != 2:
                f.final_text[r[1]] = r[3]
        elif t == "renumber" and f:
            for pseudo, _, new in r[1]:
                f.renumber[pseudo] = new
        elif t == "asm" and f:
            kind, begin = ASM_WHAT[r[1]]
            if begin:
                open_asm.append((kind, r[2], r[3], r[4]))
            else:
                while open_asm and open_asm[-1][0] != kind:
                    open_asm.pop()
                if open_asm:
                    k, uid, start, text = open_asm.pop()
                    f.intervals.append((start, r[3], k, uid, text))
    return funcs, order, tokens


def owner_at(intervals, off):
    """The innermost recorded ranges around a byte of the assembly: the insn being output,
    the template being printed, or the prologue/epilogue."""
    insn = template = special = None
    best = {}
    for start, end, kind, uid, text in intervals:
        if start <= off < end:
            span = end - start
            if kind not in best or span < best[kind][0]:
                best[kind] = (span, uid, text)
    if "final_scan_insn" in best:
        insn = best["final_scan_insn"][1]
    if "output_asm_insn" in best:
        template = best["output_asm_insn"][2]
    for k in ("prologue", "epilogue"):
        if k in best:
            special = k
    return insn, template, special


def observed_words(unit, gas_path, as_symbols):
    """{function: [word entry]} from the assembler's own ledger: each .text word of
    the object, the input line whose instruction wrote it, whether the assembler
    inserted it, moved it, patched it with a fixup, or padded with it."""
    import gas_ledger
    import trace
    obj = Path(unit) / "u.o"
    text = trace.text_bytes(obj, Path(unit))
    words, addrs = trace.function_words(obj, text), trace.function_addresses(obj)
    hist = gas_ledger.word_history(gas_path)
    lmap = gas_ledger.line_map(gas_path, Path(unit) / "u.s")

    def src(n):
        """The .s line for a line the assembler counted, and why it has none."""
        return lmap.get(n, (None, "past the end"))

    out = {}
    for name, ws in words.items():
        rows = []
        for k, word in enumerate(ws):
            e = {"word": word, "line": None, "role": None}
            key = (".text", addrs[name] + 4 * k)
            g = hist.get(key)
            if g is None:
                e["role"] = "unrecorded"
                rows.append(e)
                continue
            e["gas_word_agrees"] = g["word"].upper() == word
            if g.get("fill"):
                e["role"] = "fill"
                e["fill"] = g["fill"]
                fl = (g["fill"]["line"] or {}).get("line") if g["fill"] else None
                e["line"] = src(fl)[0] if fl else None
                rows.append(e)
                continue
            during = [w for w in g["writes"] if not w["writing"]]
            content = [w for w in during if any(int(w["bytes"][j:j + 2], 16) for j in range(0, len(w["bytes"]), 2)) and w["line"]]
            first = during[0] if during else None
            reserved = (first or {}).get("line")
            mnemonic = ((first or {}).get("append") or {}).get("mnemonic")
            line = (content[-1]["line"] if content else reserved) or {}
            e["gas_line"] = line.get("line")
            mapped, why = src(line["line"]) if line else (None, "no line")
            if why == "vr4300_mulmul_fix":
                e["role"] = "inserted"
                e["inserted_by"] = "vr4300_mulmul_fix"
                nxt = next((src(n)[0] for n in range(line["line"] + 1, line["line"] + 4) if src(n)[0]), None)
                e["line"] = nxt              # the multiply it was put in front of
                e["inserted_while"] = {"reason": "read_asm inserted a nop between float multiplies", "before_line": nxt}
            elif why != "source":
                e["role"] = "unmapped_line"
                e["why"] = why
            elif content:
                e["line"] = mapped
                e["role"] = "insn"
                lines = sorted({src(w["line"]["line"])[0] for w in content})
                if len(lines) > 1:
                    e["role"] = "moved"
                    e["written_on_lines"] = lines
                elif g.get("copied_from") and g["copied_from"]["line"]:
                    # a delay-slot swap: the bytes were copied here from the
                    # instruction's first place while a later line was assembled
                    e["role"] = "moved_here"
                    e["copied_from_line"] = src(g["copied_from"]["line"]["line"])[0]
                    e["moved_while_line"] = mapped
                    e["line"] = e["copied_from_line"]
            elif word == "00000000" and reserved and ((mnemonic and mnemonic != "nop") or
                                                      (not mnemonic and reserved.get("kind") == "directive")):
                # A nop the assembler added: while appending another instruction
                # (delay slot, hazard), or while a directive flushed pending
                # delays (.set noreorder calls mips_emit_delays).
                e["role"] = "inserted"
                e["inserted_by"] = "append_insn" if mnemonic else "directive"
                e["line"] = mapped
                e["inserted_while"] = {"line": mapped, "text": reserved.get("text"), "appending": mnemonic,
                                       "macro": first.get("macro"),
                                       "stack": [as_symbols.function(a) for a in first.get("stack", [])]}
            else:
                e["line"] = mapped
                e["role"] = "insn"
            e["fixups"] = [w["fixup"] for w in g["writes"] if w.get("fixup")]
            e["macro"] = next((w["macro"] for w in during if w.get("macro")), None)
            rows.append(e)
        out[name] = rows
    return out


def analyse(unit, cc1, src, gas_path=None, as_bin=None):
    unit = Path(unit)
    symbols = ledger.Symbols(cc1)
    rtx_names, tree_names = code_names(src)
    funcs, order, tokens = index(unit / "l.bin" if (unit / "l.bin").exists() else unit / "l.bin.gz", symbols)
    assembly = (unit / "u.s").read_text(encoding="latin1")
    starts = [0]
    for line in assembly.split("\n"):
        starts.append(starts[-1] + len(line) + 1)
    heuristic = json.loads((unit / "words.json").read_text()) if (unit / "words.json").exists() else {}
    if gas_path:
        words = observed_words(unit, gas_path, ledger.Symbols(as_bin))
    else:
        words = heuristic
    ifile = (unit / "u.i").read_bytes() if (unit / "u.i").exists() else b""
    cov = collections.Counter()
    rows = []
    for name, ws in words.items():
        f = funcs.get(name)
        if f is None:
            cov["words_in_function_without_ledger"] += len(ws)
            continue
        hw = heuristic.get(name)
        for k, w in enumerate(ws):
            cov["words"] += 1
            row = {"function": name, "index": k, "word": w["word"], "asm_line": w.get("line"), "role": w.get("role")}
            if gas_path:
                cov["gas_role_" + str(w.get("role"))] += 1
                if w.get("gas_word_agrees") is False:
                    cov["gas_word_disagrees_with_object"] += 1
                for key in ("inserted_while", "inserted_by", "written_on_lines", "copied_from_line", "moved_while_line", "fill", "fixups", "macro", "why", "gas_line"):
                    if w.get(key):
                        row[key] = w[key]
                if hw is not None and len(hw) == len(ws):
                    h = hw[k]
                    if h.get("role") == "hazard":
                        cov["heuristic_hazard_observed_" + str(w.get("role"))] += 1
                    elif w.get("role") in ("insn", "moved", "moved_here"):
                        cov["heuristic_line_agrees" if h.get("line") == w.get("line") else "heuristic_line_disagrees"] += 1
                elif hw is not None:
                    cov["heuristic_length_differs"] += 1
                else:
                    cov["heuristic_unpaired_function_words"] += 1
            if w.get("role") == "hazard" or w.get("role") == "fill":
                cov["assembler_inserted" if w.get("role") == "hazard" else "alignment_fill"] += 1
                row["owner"] = "assembler"
                rows.append(row)
                continue
            if w.get("role") == "inserted":
                cov["assembler_inserted"] += 1
                row["owner"] = "assembler"
                # the instruction the assembler was appending when it inserted this word
                o_uid, o_template, o_special = owner_at(f.intervals, starts[w["line"] - 1])
                row["for_insn"] = o_uid
                row["for_owner"] = o_special or ("insn" if o_uid is not None else None)
                if o_uid is not None or o_special:
                    cov["assembler_inserted_with_cc1_owner"] += 1
                rows.append(row)
                continue
            if not w.get("line"):
                cov["no_asm_line"] += 1
                rows.append(row)
                continue
            cov["asm_line"] += 1
            off = starts[w["line"] - 1]
            uid, template, special = owner_at(f.intervals, off)
            row["asm_text"] = assembly.split("\n")[w["line"] - 1].strip()
            if special:
                cov["owner_" + special] += 1
                row["owner"] = special
                rows.append(row)
                continue
            if uid is None:
                cov["no_owner"] += 1
                rows.append(row)
                continue
            cov["owner_insn"] += 1
            row["owner"] = "insn"
            row["uid"] = uid
            row["template"] = template
            if w.get("uid") is not None:
                cov["dp_tag_agrees" if w["uid"] == uid else "dp_tag_disagrees"] += 1
            elif gas_path:
                tag = rtl.TAG.search(row["asm_text"])
                if tag:
                    cov["dp_tag_agrees" if int(tag.group(1)) == uid else "dp_tag_disagrees"] += 1
            row["final_rtl"] = f.final_text.get(uid)
            row["history"] = [{"phase": h["phase"], "kind": h["kind"], "by": symbols.function(h["by"]) if h["by"] else "rest_of_compilation"}
                              for h in f.history.get(uid, [])]
            b = f.births.get(uid)
            if b is None:
                cov["no_birth"] += 1
                rows.append(row)
                continue
            cov["birth"] += 1
            row["birth"] = {"phase": b["phase"], "by": symbols.function(b["by"]) if b["by"] else "?",
                            "rtx": rtx_names[b["code"]] if b["code"] < len(rtx_names) else b["code"]}
            tok = tokens.get(b["token"])
            if b["expand"]:
                e = b["expand"]
                cov["birth_in_expansion"] += 1
                row["birth"]["expansion"] = {"kind": e["kind"], "tree": tree_names[e["code"]] if 0 <= e["code"] < len(tree_names) else e["code"],
                                             "desc": e["desc"], "depth": b["depth"]}
                nt = tokens.get(e["node_token"]) if e["node_token"] else None
                if nt:
                    cov["expansion_has_tree_token"] += 1
                    row["birth"]["expansion"]["tree_token"] = {"index": e["node_token"], "end": nt["end"], "line": nt["line"],
                                                               "text": token_text(ifile, nt)}
                elif e["code"] >= 0 and tree_names[e["code"]].endswith("_decl"):
                    cov["expansion_is_decl"] += 1
            elif b["phase"] == "parse":
                cov["birth_in_statement"] += 1
            else:
                cov["birth_in_pass"] += 1
            if tok:
                cov["birth_has_parser_token"] += 1
                row["birth"]["parser_token"] = {"index": b["token"], "end": tok["end"], "line": tok["line"], "text": token_text(ifile, tok)}
            rows.append(row)
    funcs_summary = {n: {"births": len(funcs[n].births), "insns_with_history": len(funcs[n].history),
                         "asm_ranges": len(funcs[n].intervals), "decision_records": funcs[n].decisions} for n in order}
    return dict(cov), rows, funcs_summary


TOKEN_TAIL = re.compile(rb"([A-Za-z_][A-Za-z0-9_]*|0[xX][0-9A-Fa-f]+[uUlL]*|[0-9][0-9.eE+\-]*[uUlLfF]*|\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|"
                        rb"<<=|>>=|\.\.\.|->|\+\+|--|<<|>>|<=|>=|==|!=|&&|\|\||[-+*/%&|^!=<>]=|.)$")


def token_text(ifile, tok):
    """The token's text: the longest C token ending at its recorded end offset."""
    end = tok["end"]
    window = ifile[max(0, end - 200):end]
    m = TOKEN_TAIL.search(window)
    return m.group(1).decode("latin1") if m else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("unit", type=Path)
    ap.add_argument("--cc1", type=Path, required=True)
    ap.add_argument("--src", type=Path, required=True)
    ap.add_argument("--rows", action="store_true")
    a = ap.parse_args()
    cov, rows, funcs = analyse(a.unit, a.cc1, a.src)
    print(json.dumps({"coverage": cov, "functions": funcs}, indent=1))
    if a.rows:
        for r in rows:
            print(json.dumps(r))


if __name__ == "__main__":
    main()
