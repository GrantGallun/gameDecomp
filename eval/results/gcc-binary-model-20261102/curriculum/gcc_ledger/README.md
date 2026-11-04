# GCC ledger: record everything GCC 2.7.2 and its assembler do that reaches the binary

The question (2026-11-04): the earlier "glass box" was 13 after-pass RTL
snapshots plus a line-note heuristic, with a gap at every stage
(`../decision_links/compiler_hooks.json`). Can we instead be present every
time the toolchain does something that affects the output, and turn that into
training data?

This directory builds a private cc1 and a private KMC assembler that record
their own execution. Each recording is proven complete against the tool's own
output, and every machine word is linked back through both.

## How it records

Both tools are rebuilt from source with every module compiled under
`-fsanitize-coverage=trace-pc,trace-cmp -finstrument-functions`, and a runtime
(`ledger_rt.c` for cc1, `gas_rt.c` for the assembler) receives the callbacks.
No compiler or assembler logic is changed. Two mechanisms are complete by
construction, not by choosing hook sites:

- **Control flow and decisions.** Every basic block executed, every
  comparison with both operand values, every switch value, every function
  entry and exit. A decision anywhere is a comparison, so it is recorded with
  the values that decided it. `decisions.py` (cc1) and
  `gas_ledger.py decisions` (assembler) resolve these to source lines.
- **State.** At every function exit, the runtime hashes everything that ends
  up in the output and records each difference. For cc1 that is the insn
  chain (pattern, flags, notes, log links, recognised pattern number),
  `reg_renumber`, `regs_ever_live` and the frame size, during the RTL passes.
  For the assembler it is every frag's bytes and layout, every fixup and
  every symbol. A change is attributed to the innermost function that had just
  returned.

Small source patches add what callbacks cannot see. For cc1: the TIMEVAR pass
and dump markers; token byte offsets; every tree node allocation
(`make_node`, `copy_node`, `build1`, `tree_cons`, `make_tree_vec`); expansion
entry and exit (`expand_expr`, `expand_assignment`, `do_jump`,
`expand_expr_stmt`); every uid assignment; exact assembly byte offsets around
`final_scan_insn`, `output_asm_insn`, the epilogue and `assemble_variable`.
For the assembler: each instruction line (`md_assemble`), directive, machine
instruction emitted (`append_insn`) and macro expansion, the input line, and
the text it really parses. The record formats are in [FORMAT.md](FORMAT.md).

The assembler is `decompals/mips-binutils-2.6` at tag v0.3 (commit `54514de`,
2024-01-21), the release the stock `as` came from. It is built from a clean
clone by [gas_build.py](gas_build.py) following that project's CI recipe.
Rebuilt unmodified, it produces objects identical to the stock binary.

## What was checked

All numbers are for 400 train-split units from `general-units-v2.jsonl`
(stride 41), compiled with the KMC `-O2` recipe: cc1 build v8, assembler build
v4.

| check | result |
|---|---|
| cc1 output identical to stock, recording off and on: assembly, all 13 dumps, object ([gate-receipt.json](gate-receipt.json)) | 397 of 397 compilable units; stock also rejects the other 3 (C99 flexible arrays) |
| Assembler rebuilt from source, then with recording on: whole object, listing and messages identical to stock `as`, in both modes the pipeline uses ([gas-gate-plain-receipt.json](gas-gate-plain-receipt.json), [gas-gate-ledger-receipt.json](gas-gate-ledger-receipt.json)) | 397 of 397, and 397 of 397 |
| cc1 replay: the recorded changes alone rebuild every dump, all printed fields ([harvest-summary.json](harvest-summary.json)) | 5,161 of 5,161 dumps, 199,065 RTL objects |
| Assembler replay: the recorded frag changes alone rebuild every content section of the object | 2,112 of 2,112 sections, 87,134 bytes; no content section came from anywhere else |
| Same input twice gives the same ledger, under `setarch -R` ([determinism-receipt.json](determinism-receipt.json)) | cc1 20 of 20, assembler 20 of 20; without it, heap addresses change GCC's hash-table paths (not its output) |
| Tests ([test_ledger.py](test_ledger.py)) | 15 of 15 pass in WSL, including a real compile and a real assembly |

Replay is the completeness check for each tool. If any change happened
without being recorded, a dump or a section would disagree with the replay.
The tests plant exactly that for both and assert replay fails. Replay
compared 0 dumps on its first run (a form-feed line-number bug); that case has
its own test now.

## What links to what (13,128 machine words, 397 units)

Every word's origin is now observed, not paired by alignment:

| what the assembler record says the word is | words | share |
|---|---|---|
| an instruction from an assembly line | 11,080 | 84.4% |
| a delay-slot swap: a branch moved to the earlier instruction's place, that instruction moved into the slot (both halves) | 1,042 | 7.9% |
| alignment padding between functions | 602 | 4.6% |
| a nop the assembler inserted | 404 | 3.1% |

Every one of the 12,122 words that come from an assembly line has a recorded
owner in cc1's ledger: an insn (10,500) or the epilogue text (1,622). Every one
of the 404 inserted nops is tied to the instruction or directive being
processed when it was inserted:

- 351 while appending another instruction: unfilled delay slots after
  `jal` (94), `beq` (75), `bne` (74), `j` (57) and other branches, and
  coprocessor hazards before `cvt.s.w` (25), `cvt.d.w`, `div.s` and others.
- 33 while a `.set` directive flushed pending delays.
- 20 from the VR4300 multiply fix. That fix is a text rewrite (`read_asm`)
  before parsing, so the assembler's line numbers count lines that are not in
  the `.s`. The ledger records the rewritten text and maps it back. In a test
  it put a nop before *each* `mul.s`, the first included, so its rule is wider
  than its comment ("between two multiplies").

Insn-owned words, traced back through cc1:

| birth of the insn | words | share |
|---|---|---|
| while an expression was being expanded | 7,664 | 73.0%, every one with its tree node's token |
| during statement expansion outside expand_expr | 1,009 | 9.6%, with the parser's position |
| inside the passes (prologue, reload, splits) | 1,827 | 17.4%, with the creating function and call stack |

Corrections to earlier numbers. The heuristic aligner called 1,006 words
(7.7%) "assembler hazards". Observed: 602 of them are alignment padding and
404 are inserted nops, and it could not say where any nop came from. On all
12,122 instruction words its line agrees with the observed one. The old `-dp`
tag carry-over (`rtl.roles`) gave 41 template continuation lines to the wrong
insn.

## Using it

```
wsl: python3 build.py --work ~/decomp/experiments/gcc-ledger-vN          # cc1 (fresh folder each time)
     python3 gas_build.py --mode ledger --work ~/decomp/experiments/gas-ledger-vN
     python3 gate.py --bin <cc1 work>/bin --limit 400                       # cc1 identity gate
     python3 gas_gate.py --as <gas work>/bin/as --units <harvest> --ledger  # assembler identity gate
     python3 harvest.py --bin <cc1 work>/bin --gas <gas work>/bin/as --out <dir> --limit 400
     python3 harvest.py --reanalyse ... --out <dir>                         # relink from stored ledgers
     python3 decisions.py <unit>/l.bin.gz --cc1 <cc1> --function f --uid 32
     python3 gas_ledger.py decisions <unit>/gas.bin.gz --as <as> --offset 0x18
     python3 -m unittest -q test_ledger
```

Each harvested unit keeps `u.c`, `u.i`, `u.s`, `u.o`, the 13 dumps,
`l.bin.gz` and `gas.bin.gz` (the full ledgers), `replay.json`,
`gas_replay.json`, `chains.json` and `rows.jsonl.gz`. The rows file has one
row per machine word: what the assembler did with it (line, macro, fixups,
insertion or swap), its owner, template, final RTL, full history, birth,
expansion and tokens. A unit counts only if both objects equal stock and both
replays are exact.

`decisions.py` gives the "why" for one insn. For a small probe's `xor`, it
shows CSE matching it to pattern 99 (`xorsi3`), combine twice substituting the
load into it and `undo_all` rejecting the result, reload's `alter_reg`
assigning `$v0` and `$a3`, and the scheduler's `insn_cost`. `gas_ledger.py
decisions` does the same for a word: for a delay slot it shows the slot
reserved, the branch written, and the swap at `append_insn`'s exit with the
comparisons that allowed it.

## Gaps, measured or named

- **The preprocessor is not observed.** Token offsets are in the `.i` that cc1
  read, not the `.c`.
- **Token anchors are not spans.** A node's token is the one the parser had
  reached when it built the node, often the following token or the
  statement's `;`. Expression starts are not recorded yet.
- **Pass-born insns have no derivation edge.** A reload or split insn records
  its creating function and decision window, but not which insn it serves or
  replaces.
- **The ELF writer's own choices are traced, not diffed.** BFD is
  instrumented for blocks and comparisons, but its symbol table and relocation
  order are not tracked as state. Section bytes are proven by replay; the
  symbol and relocation sections are not compared. Fixups are attached to the
  words they patch.
- **Data sections are proven but not linked to C.** `.data` and `.rodata`
  bytes replay exactly; `chains.py` links `.text` words only.
- **Identical writes are invisible.** A write that leaves bytes unchanged is
  not a state change (a zero written over freshly reserved zeros shows only as
  the reservation). The decision to write it is still in the comparison trace.
- **Attribution is per returning function.** Where inside that function the
  write happened is narrowed by the block trace but not pinned to a store.
- **Size.** cc1 ledgers are about 7.7 MB raw (median), assembler ledgers
  about 2.2 MB; a unit is about 1 MB compressed with its dumps. 98% of the
  cc1 bytes are block, comparison and call records. For the 336,923-file
  corpus, keep state and provenance for every unit and full traces for a
  sample. Since ledgers are deterministic, any full trace can be regenerated.
- **The linker is not observed.** Everything here ends at the relocatable
  object.

No model has been trained on these rows. Whether they improve byte-exact
recovery on fresh projects is untested.
