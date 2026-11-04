# GCC ledger stream format

`ledger_rt.c` writes one binary file per cc1 run to `$GCC_LEDGER`. All
integers are little-endian. A *string* is a u32 length followed by that many
bytes (latin-1). `ledger.py read()` decodes every record type below and raises
on an unknown tag, so a format change cannot pass silently.

Header: the 8 bytes `GCCLEDG2`, then u32 format version (2) and u32
`FIRST_PSEUDO_REGISTER` (68 for this MIPS build). Version 1 files (`GCCLEDG1`)
have no header fields and none of tags 0x70-0x75.

Recording is on only when `GCC_LEDGER` is set. With `GCC_LEDGER_STATE=1` the
state records (0x60-0x64, 0x6f) are written too.

| tag | name | payload | meaning |
|---|---|---|---|
| 0x01 | pc | u32 pc | a basic block of cc1 ran; pc is the return address of its coverage callback (`addr2line` on pc-1) |
| 0x10-0x17 | cmp | u32 pc, a, b | a comparison and both operand values; size 1/2/4/8 bytes is `tag & 3`, `tag & 4` = one side is a constant |
| 0x18 / 0x19 | cmpf / cmpd | u32 pc, float a, b / double a, b | a floating-point comparison |
| 0x20 | switch | u32 pc, u64 value, u32 table | a switch and its value; `table` is the address of the static case table in cc1 |
| 0x30 | enter | u32 function, u32 call site | a cc1 function was entered |
| 0x31 | exit | u32 function | it returned |
| 0x40 / 0x41 | phase begin / end | string name, u32 line | a `TIMEVAR` in toplev.c (name is the timing variable, line says which pass or dump), or `rest_of_compilation` itself (line 0) |
| 0x50 | func | string name, u32 line | the function cc1 is now compiling (`current_function_decl` changed) |
| 0x51 | filescope | — | cc1 is between functions |
| 0x6f | check | u32 function | the state changed; the following 0x60-0x64 records were found at the exit of this cc1 function (0 = a phase boundary in rest_of_compilation's own body) |
| 0x60 | insn | u32 uid, u8 kind, string text | kind 0 appeared in the chain, 1 pattern or flags changed, 2 left the chain (empty text), 3 notes, log links or recognised pattern number changed; text is the whole object as the dumps print it |
| 0x61 | order | u32 n, n × u32 uid | the chain's order changed: every object in order |
| 0x62 | renumber | u32 n, n × (u32 pseudo, i32 old, i32 new) | `reg_renumber` changed: pseudo to hard register (-1 none, -2 not yet seen) |
| 0x63 | live | FIRST_PSEUDO_REGISTER bytes | `regs_ever_live` changed (decides which registers the prologue saves) |
| 0x64 | frame | i32 size | `get_frame_size()` changed |
| 0x70 | token | u32 index, u32 code, u32 end, u32 line, u32 value, u8 nested | yylex returned a token; end is the offset just past it in the preprocessed input; value is the identifier or constant node; nested = read by `check_newline` inside another yylex |
| 0x71 | node | u32 node, u32 tree code, u8 flags, u32 site, u32 from, u32 tokens | a tree node was made (make_node, build1, tree_cons, make_tree_vec) or copied (copy_node, flags & 1; from = original); flags & 2 = made inside yylex; site = caller; tokens = tokens returned so far |
| 0x72 | expand | u8 kind, u32 node, i32 code, u32 from, u8 n, n × u32 operand, string description, string DECL_RTL | entry to expand_expr (0), expand_assignment (1, node = lhs, from = rhs), do_jump (2), expand_expr_stmt (3) |
| 0x73 | expanded | u8 kind, u32 node, string rtx | the matching exit, with the rtx expand_expr returned |
| 0x74 | birth | u32 uid, u32 rtx code | an insn, note, label or barrier was given its uid (all 12 sites in emit-rtl.c) |
| 0x75 | asm | u8 what, u32 uid, u32 offset, string text | assembly output position, exact (the stream is flushed first): 0/1 final_scan_insn begin/end for insn uid, 2/3 output_asm_insn (text = template), 4/5 function_prologue, 6/7 function_epilogue, 8/9 assemble_variable (text = name) |
| 0x7f | trunc | u32 function, u32 count | state tracking gave up for this function (chain too long or not an insn); later state records are absent and replay will say so |

## GAS ledger (the assembler)

`gas_rt.c` writes one file per `as` run to `$GAS_LEDGER`: the 8 bytes
`GASLEDG1`, then u32 version (1). `gas_ledger.py read()` decodes it and raises
on an unknown tag. The trace records (0x01, 0x10-0x19, 0x20, 0x30, 0x31) are
encoded as in the cc1 ledger, for the 64-bit `as` (code addresses fit in 32
bits; 0x9f flags one that would not). State checks run at every function exit
unless `GAS_LEDGER_STATE=0`, and stop when `write_object_file` ends.

| tag | name | payload | meaning |
|---|---|---|---|
| 0x6f | check | u32 function | the state changed; the following 0x80-0x83 records were found at this function's exit (0 = a phase boundary) |
| 0x80 | frag | u64 frag, u64 next, string section, u32 subseg, u64 address, u32 fix, u32 var, u32 type, u32 subtype, u64 offset, u64 symbol, u32 n, u32 total, n × (u32 start, u32 length, bytes) | a frag's layout, and the runs of its bytes (fixed part and variable tail, `total` long) that differ from what was last recorded |
| 0x81 | fix | u64 fix, u64 frag, u32 where, u8 size, u8 flags, u64 add symbol, u64 sub symbol, u64 offset, u32 reloc type, u64 addnumber, string symbol name | a fixup (a future relocation) appeared or changed; flags 1 pcrel, 2 done, 4 plt, 8 no overflow |
| 0x82 | sym | u64 symbol, string name, u32 X_op, u64 X_add_number, u64 X_add_symbol, u64 frag, string section, u32 flags, u64 value | a symbol appeared or changed |
| 0x83 | gone | u8 what (0 frag, 1 fix, 2 sym), u64 pointer | it is no longer reachable |
| 0x84 | phase | u8 begin, string name | `write_object_file` begins (frags are final from here) or ends |
| 0x90 | line | u8 kind, u32 physical line, i32 logical line, string text, u32 opcode, u64 place | 0/1 `md_assemble` begin/end (text = the instruction), 2/3 a directive (text = its name), 4/5 `append_insn` (text = mnemonic, opcode = the word before fixups, place = where, 0 = at the end), 6/7 `macro` (text = the macro) |
| 0x91 | input | string file, u32 n, n bytes | the text the assembler actually parses: `read_asm` (KMC's VR4300 multiply fix) rewrites the `.s` first, so line numbers in 0x90 count lines of this text, not of the `.s`; `gas_ledger.line_map` maps them back |
| 0x9f | wide | u64 address | a code address did not fit in 32 bits |

A write that leaves bytes unchanged is not a state change, so writing zero
over freshly reserved zero bytes shows only as the reservation. `addr2line`
reports `tc-mips.c` as `targ-cpu.c` (the build links it under that name), one
line later than the original source because of the hook declaration on line 1.

## What a record does not say

- Tree node and rtx pointers are addresses inside cc1. GCC frees and reuses
  storage, so an address names an object only from its latest 0x71 record (or
  birth) onward.
- Insn uids restart for every function. A uid identifies an object only
  within one function's records.
- State changes are found at function exits, so a change is attributed to the
  innermost cc1 function that had returned when it was seen. The pc and cmp
  records between two checks give the exact code path that ran.
- While `start_sequence` is open, `get_insns()` is the side sequence, so
  state checks wait until it closes.
- The first two tokens of a file (`# 1 "u.c"`) are read by `lang_init`
  outside yylex nesting, so their nested flag is 0; they sit on a line that
  begins with `#`.
