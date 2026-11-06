# Failure-site permuter: results

Compile the candidate, diff its bytes against the target, map the wrong words back to the
source lines that produced them, and permute only there. **No model.**

## Clean test: fresh panel v4 (untouched)

32 new projects, frozen by `panel_v4.py` with every earlier panel excluded (0 project
overlap; 0 literal-source, tokenized-body, exact or relocation-masked binary collisions
against 923 source keys and 322 earlier frozen functions). The permuter code was frozen by
hash before v3 and verified unchanged; the run was registered (`protocol-v4.json`) before
any v4 compile, and no v4 source, diff or residual was read before the results.

| v4: 24 repairable functions (release: 7 exact, 1 no candidate) | blind 16-option pool | failure-site permuter |
|---|---:|---:|
| new strict byte-exact | 0 | **3** |
| improved over the release candidate | 10 | **22** |
| release + repairs, all 32 | 7/32 | **10/32** |
| aligned word errors left (start 335) | 305 | **256** |
| compiles | 408 | 3,872 |

Paired by function, the permuter's best is closer than the blind pool's on 17, equal on 7,
farther on 0. All three exacts are permuter-only (`hook3`: one statement move, 4 compiles;
`szl_list_proc_index`: one move, 2 compiles; `createDiagnosticDataJson`: declaration
binding then if/else inversion, 74 compiles), each re-confirmed by the grader's
independent GNU reader (`results/fresh-v4/audit-exact.json`). Four more end one word off:
`little_endian_to_native` (8 -> 1), `pbuf_memcmp` (3 -> 1), `convert_RGB_to_YCoCg` (8 -> 1),
`read_all` (12 -> 1). Ten searches were still improving at the 300-compile cap.

**How strong is this?** One panel, one deterministic run: 3 of 3 discordant functions favour
the permuter, a one-sided sign test of p = 0.125 on v4 alone. Across all three sets the
discordant pairs are 6 of 6 for the permuter (p = 0.016), but two of those sets are
development sets, so that pooled figure is not a clean test. The registered rule asked for
both counts and their difference with no significance claim: **3 vs 0 on the clean panel.**

On v4 the families that never improved on TRAIN again never improved: `decl_order` 0/648,
`swap` 0/181, `frame_size` 0/99, `register` 0/77 -- 26% of all compiles. `move` gave 153
of 195 improvements, `decl_bind` 28.

## Second front end: relocation-aware disassembly + m2c (15 of 25 recovered)

For functions the pinned release decompiler refuses, a binary-only second front end:

- `fp_disasm.py` -- one function of a relocatable KMC object, from `objdump -drz`, as m2c
  input: calls by name (static callees resolved from `.text` relocations), data as
  `%hi/%lo(D<section>_<offset>)` with the REL addend recombined from each HI16/LO16 pair (the
  release's own naming, so the context linker binds it), branch targets as labels. It
  round-trips: `test_fp_disasm.py` reassembles the output with the KMC assembler and gets the
  original bytes back (relocated fields masked) on one function from every refusal class. Two
  bugs the round trip and the census caught: the old KMC assembler types a bare global label in
  `.text` as OBJECT, and objdump folds runs of zero words into `...` without `-z`.
- `fp_m2c.py` -- m2c `--target mips-gcc-c --valid-syntax`; `solver/m2c_placeholders` for `?`;
  a macro prelude (`M2C_FIELD`, `M2C_BITWISE` via a GCC statement expression, `NULL`);
  unattributed `saved_reg_*`/`subroutine_arg*` as function locals (locals create no data, which
  the context linker refuses); then compiled locally with up to 6 deterministic error-driven
  repairs (`inf`, arity mismatches -> unprototyped declaration, `second half of` placeholders);
  then respelled with plain C types (`s32` -> `int`...) only when the object bytes are
  identical, so the permuter's declaration families can see m2c's declarations.

TRAIN no-candidate functions (25), after the link fix and the m2c fallback
(`train-r2/recovered-m2c4.receipt.json`):

| | count | functions |
|---|---:|---|
| byte-exact with no permutation | **3** | `poly`, `RandomInteger` (link fix), `perf_cipher_metrics` (m2c, 2 repairs) |
| now linked, permutable | 12 | 5 via the link fix, 7 via m2c (`main`, `lisp0_intern_`, `tor_log_err`, `_log_msg_fmt`, `l_timer_getFPS`, `dpiRowid_getStringValue`, `quat_dim2_lattice_contains`) |
| jump tables: m2c gives no output without the table data | 7 | |
| other | 3 | `rlibm_log` (another half-of-a-double placeholder), `scaled` (compiles, not linked), `isAlphaNum` / `js_dtoa_max_len` (symbol outside its section, negative data offset) |

v4 at 1,000 compiles on the 12 permutable: 0 exact, 7 improved (`main` 24 -> 18 words after
the plain-types respelling let `target_reg_bind` see its declarations). TRAIN total exact is now
release 186 + 3 recovered + 22 permuted = **211 of 352 (60%)**.

### Jump tables (done) and the final count

- `fp_disasm` now emits every jump table a `jr` dispatches through (consecutive `.rel.rodata`
  R_MIPS_32 entries into the function, values read with `readelf -x` so non-ALLOC sections work)
  as `.word .L<case>` under a `jtbl_` label, which m2c requires before it will write a `switch`.
- `fp_jumptables.py` wraps `Linker.check` in-process and acts only when the original refused
  for data: it accepts a candidate whose only extra data is a `.rodata` of jump-table entries
  into the function, decodes the TARGET's dispatch (`lui`/`addu`/`addiu`/`lw` feeding each `jr`)
  to the table address it reads, places the candidate `.rodata` so every table lands there (one
  consistent placement or refuse), and compares the placed table words with the reference's.
  Identical dispatch code with a different case-to-label mapping is not a match: the permuter's
  `Case` reports exact only when the tables are equal too. Tests: the dispatch decode, a real
  switch made exact with its 6-entry table, and a candidate with string data still refused.
- Also fixed: `M2C_UNALIGNED32` (lwl/lwr) as a packed-field access; a `--gotos-only` retry when
  m2c's structured C does not compile; small negative data addends (`Ddata_fffffff8` = .data - 8)
  resolved to the address the reference link used; readelf's hex symbol sizes.

All 35 no-candidate functions (25 TRAIN, 10 across the spent panels):

| | TRAIN | panels |
|---|---:|---:|
| **byte-exact with no permutation** | **6** -- `poly`, `RandomInteger` (link fix), `perf_cipher_metrics` (m2c), `dncp_trust_verdict_to_string`, `AudioChansToStr`, `ld_elf_riscv_relax_result_string` (jump tables, tables equal) | 0 |
| now linked, permutable | 15 | 8 |
| still no candidate | 4 (`isAlphaNum`, `rlibm_log`, `get_pdflags`: m2c puts `case` labels outside the switch even with `--gotos-only`, `scaled`) | 2 |

v4 at 1,000 compiles on the 23 permutable recovered functions: 0 exact, 16 improved (`hash`
138 -> 66 words, a `main` 28 -> 13): m2c's starting points are usually far from the target.
TRAIN total exact is now release 186 + 6 recovered + 22 permuted = **214 of 352 (61%)**.

## "No usable candidate": diagnosed, the link bucket fixed

25 of 352 TRAIN functions (and 10 across the fresh panels) never reach the permuter: the
release decompiler leaves no same-address linked candidate. Every one has a specific cause
(`recover_candidates.py`, receipts `train-r2/recovered.receipt.json`, `results/recover-panel-*.receipt.json`):

| cause | TRAIN | panels |
|---|---:|---:|
| link: `unknown binary address: Drodata_*` (C compiles, constant data cannot be placed) | 8 | 1 |
| generation refused: jump table (`switch`) | 6 | 1 |
| generation refused: stack address taken | 3 | 3 |
| generation refused: reads the caller's outgoing area (variadic) | 3 | 2 |
| generation refused: writes `$31` / reads `$29` | 2 | 1 |
| real compile error | 2 | 1 |
| link: negative data offset / symbol outside its section | 2 | 1 |

**The link bucket was an infrastructure bug, not a decompilation failure.** The KMC
assembler emits `.rodata` with flags `W` but no ALLOC, so in the linked reference image it
sits at address 0 outside every load segment -- and the target function's own constant
references were resolved against that address. `context_link.bindings_for` searched only
ALLOC sections. `fp_linkfix.py` resolves a `D<section>_<offset>` name that the original
declined, only when that section exists once, is non-ALLOC PROGBITS and covers the offset,
to section address + offset -- exactly what the reference link did. It wraps the function
in-process (the file is pinned by `verify_release`); everything that linked before is
unchanged, and `test_fp_linkfix.py` checks it fires on the motivating image and still
declines unknown sections and out-of-range offsets.

Result: of the 9 functions refused for this reason, **2 are byte-exact as the decompiler
wrote them** (`poly`, `RandomInteger`: the C was right, the linker could not place its
constants), **6 become permutable** (5 TRAIN, 1 in v5s), 1 correctly still declines
(`Ddata_fffffff8`, a negative offset). v4 at 1,000 compiles on the 5 TRAIN ones: 0 exact,
3 improved (`vert` stays one word off; nothing single helps).

**The other 27 are refusals inside the release decompiler**, which `verify_release` pins.
A second front end is the route: the existing m2c harness (`gcc-understanding-20261030/m2c_base.py`)
feeds m2c a normalized disassembly that drops relocations and data sections, so m2c cannot
rebuild a jump table and would see relocated addresses as zeros. That needs a
relocation- and data-aware disassembly -- the "own disassembly front end" already noted as
needed for transfer to new games.

## Are we permuting enough, in the right spots? (TRAIN forensics of stalled near misses)

68 TRAIN functions where v4 (300 compiles) stalled within 6 words of the target (15 at one
word, 19 at two; 52 stopped because nothing improved). From each stalled state
`broad_probe.py` compiled a far wider single-edit neighbourhood: every family on every line
(not just the implicated ones), every declared variable bound to every register $2-$25, and
every variable read near the implicated lines replaced by every other variable. 29,577 edits.

**Spots: mostly right.** 156 of 208 improving edits (75%) sit on or next to a line the diff
implicated; 28 are more than 3 lines away (and for register bindings the declaration is far
from its uses by construction).

**Kind: two gaps found by the probe.**

| family | improving / tried | best single edit in |
|---|---:|---:|
| var_subst -- read a different variable (any, not just across a copy) | **122 / 2,857** | 7 functions |
| bind_grid -- any variable to any register | 26 / 10,586 | 7 |
| long_move / copy_subst / move / rematerialize | 22 / 15 / 10 / 7 | 1-2 each |
| v4's target_reg_bind (diff-guided registers) | **0 / 10** | -- |
| decl_order, swap, temp_extract, register, invert_if, frame_size | 0 | -- |

v4's copy-only substitution and its destination-register hints are far too narrow; the
general versions are where single-edit improvements are.

**Four stalled functions had a single-edit exact fix:** two were edits v4 can already make
but its 300-compile budget ran out first (`silk_decoder_set_fs`, rematerialize;
`TIO_Open_State`, long move), one was 5 lines from any implicated line (`ddr_io_set_lights_hdxs_panel`,
a spot miss), one needed binding `r1001` to `$8` (`main`, a kind miss).

**43 of 68 (63%): no single edit helps at all.** Ten of the 1-2 word cases, read against
their original TRAIN source (`forensics.py`, `results/broad2/forensics.json`):

| target shows | change actually needed | family? |
|---|---|---|
| `andi ..,0xff` vs `0xfe` (`_tst_map_get`); `bgtz` vs `bgez` (`getRow`) | the constant the target instruction states (254 -> 255; `< 0` -> `< 1`) | **no** -- constant and comparison edits exist only in the root's frozen 16 |
| branch sense flipped, delay slot filled (`listTail`) | early return `if (x == 0) return 0;` instead of a nested if | **no** |
| `sltu`+`and`, no branch (`WebPGrabDecBuffer`) | `if (a && b)` instead of two nested ifs | **no** |
| epilogue load scheduled after the last store (`coreaudio_audio_init`) | a struct assignment instead of word stores | **no** |
| a load or argument copy scheduled earlier (`bench_parse`, `get_stackv2`, BitVMX `main`) | extract a temporary AND move it, or `volatile` | two edits |
| stack buffer at 24 vs 8 (cyanurus `main`) | local frame layout | no |

**The pattern: the permuter reads the diff only for WHERE, never for WHAT.** The target
instruction often states the fix outright: its immediate is the right constant, its
register field the right register, its branch sense the right condition shape. Size of the
constant case alone: 42 of 125 unsolved TRAIN functions have a non-frame immediate-only
mismatch (17 of 72 near misses; 4 near misses have nothing else wrong); branch-type
mismatches appear in 24 (12 near misses).

**For a learned stage** this is the training signal the earlier ranker lacked: pairs of
(mismatch class at a site, source edit at that line) -- immediate diff -> constant edit,
destination-register diff -> binding, branch-type diff -> condition/structure edit -- each
verified by the compiler. The probe already holds 208 verified improving and ~29,000
non-improving edits from the same stalled states (`results/broad2/part*.jsonl`).

## Confirmation (sixth clean panel v9): v4 at 1,000 compiles confirmed

Registered in `protocol-v9.json` as the test of v8's adoption, before any v9 compile, with
v1's and v4's code verified unchanged. Rule: confirmed only if v4 has at least v1's exacts,
no more word errors left, and is closer on more functions than farther.

**The dev pool is nearly exhausted.** Only 188 unused dev-only projects remain, and just 5-6
still contain large functions, so the usual stratum quotas could not be met (the inherited
selector reported an incomplete cohort; `pool_census.py`). By user decision the quotas were
relaxed (`panel_v9.relaxed_take`): every stratum took what still exists in the same salted
order, and the 4 missing large-function slots went to small functions (strata 6/5/3/10/5/3
instead of 6/5/5/6/5/5). Everything else as before: 0 collisions against 1,471 source keys,
no project overlap with any earlier panel.

| v9: 18 repairable (release 13 exact, 1 no candidate) | blind | v1 @1,000 | **v4 @1,000** | v4 @2,000 (exploratory) |
|---|---:|---:|---:|---:|
| new strict byte-exact | 0 | 1 | 1 | 1 |
| improved | 11 | 16 | **18** | 18 |
| aligned word errors left (start 329) | 308 | 207 | **195** | 192 |
| compiles | 306 | 6,869 | 11,629 | 16,686 |

v4 vs v1 at 1,000: **closer on 10, equal on 6, farther on 2** (`sortBoxesEfficient` 5 -> 9,
`uptime` 42 -> 47). All three conditions hold: **confirmed.** The one exact
(`usb_tx_handler`) is found by every search arm and re-confirmed by the independent reader.
v4 reached near misses v1 did not (`worker_function` 4 -> 1, `monero_apdu_derive_view_key`
3 -> 1). Doubling the budget again adds little (2,000 vs 1,000: closer on 3, never farther).

**v8 + v9 together, v4 vs v1 at 1,000:** closer on 19 functions, equal on 16, farther on 2;
word errors left 437 vs 462; exacts 3 vs 3. The coverage families make candidates closer,
consistently, but on these two panels they have not yet converted that into extra exact
matches.

## Budget x families (fifth clean panel v8): v4 at 1,000 compiles adopted

Question: was the 300-compile budget what kept v4's families from paying off on v7? A 2 x 2
on one untouched panel, everything but the budget held fixed (beam 3, depth 4, all code
verified unchanged), registered in `protocol-v8.json` before any v8 compile:

| v8: 19 repairable (release 11 exact, 2 no candidate) | blind | v1 @300 | v4 @300 | v1 @1,000 | **v4 @1,000** |
|---|---:|---:|---:|---:|---:|
| new strict byte-exact | 0 | 2 | 2 | 2 | 2 |
| improved | 8 | 14 | 15 | 14 | 15 |
| aligned word errors left (start 330) | 316 | 255 | 251 | 255 | **242** |
| compiles | 323 | 3,400 | 4,120 | 5,293 | 9,958 |

- **v1 gains nothing from budget:** identical best state at 300 and 1,000 on all 19 functions.
  Its searches end on "no candidate improves" -- v1 is limited by what its moves can express.
- **v4 at 1,000 vs v1 at 1,000: closer on 9 functions, equal on 10, farther on 0.** By the
  registered rule (exacts >= v1 and word errors left <= v1) **v4 becomes the default at
  budget 1,000.** Budget alone is not adopted (v1's word errors did not drop).
- The gain is closeness, not exact matches: both find the same two exacts (`url_decode`,
  `WebRtcAgc_ZeroCtrl`), re-confirmed in every arm by the independent GNU reader.
- On the functions where v4 beat v1, its best paths used `copy_subst` 9 times, `move` 6,
  `decl_bind` 4, `long_move` 2. (v4 = v1's families + v2's long moves + the four new families.)
- All registered predictions held: v4 ~ v1 at 300 (251 vs 255; closer 4, farther 2); v4
  ahead at 1,000; v1 not improved by budget alone.

This resolves v7: the families were crowded out by the budget, not useless. One panel and
no exact difference, so this is a closeness result; the next clean panel should run v4 at
1,000 (7 of its searches were still improving at the cap) against v1.

**Disk incident (recorded, not hidden).** A pre-run of both arms at 1,000 on all 141 TRAIN
functions (6 processes) drove C: from about 11 GB to 0 bytes in roughly 20 minutes and WSL
stopped with I/O errors; it was aborted and none of its data is used. Inside the guest the
disk looked half empty, so the guest's free space gave no warning. Recovery: 12.6 GB of
inactive, already-gzipped KalshiTest backups moved to `D:\KalshiTest-relocated\backups`
(SHA-256 verified, junction at the original path); ext4 replayed its journal cleanly. Every
v8 arm then ran under `disk_guard.py` (kills the run if C: < 5 GiB; lowest seen 10.0 GiB).

## Coverage families (permuter v4, fourth clean panel v7): no gain at 300 compiles

**What the moves could not reach (TRAIN census, `coverage_census.py`).** Of 141 TRAIN
functions v1 left 125 unsolved; 91 of those searches ended because no candidate improved,
not on budget. Every residual word of v1's best states, decoded:

| residual class | words | functions |
|---|---:|---:|
| register-only (same instruction, different register) | 132 | 47 |
| branch offset only (a length difference in between) | 104 | 38 |
| missing ALU / store / load / move | 85 / 48 / 48 / 33 | 46 / 26 / 24 / 23 |
| prologue/epilogue immediates (frame layout) | 83 | |
| immediate only | 76 | 51 |
| ALU vs move, either way | 68 | 33 |

Pure reordering -- what the move families were built for -- is rare: 12 of 701 mismatch
regions, 15 of 125 functions. Reading about a dozen TRAIN residuals (`coverage_view.py`)
confirmed the moves were generated and tried where a swap looked like the fix (no silent
decline) and showed what was missing: GCC choosing between two equal values (`dtree_get`
passes `r1006` before `r1006 = r1000`), a value the target reloads or recomputes instead of
reusing, and a variable allocated to a different register than the target's.

**Four new families (`fp4_moves.py`, firing tests in `test_fp4_moves.py`):** `copy_subst`
(swap the two sides of a copy in one use), `target_reg_bind` (bind the variable assigned
on a line to the target's destination register, read from the target bytes, or swap
bindings), `rematerialize` (inline a call-free definition into one use), `temp_extract`
(pull a memory load into a new temporary). `fp4_search.py` keeps v1's search loop and
acceptance unchanged.

| | TRAIN v1 | TRAIN v4 | v7 blind | v7 v1 | v7 v4 |
|---|---:|---:|---:|---:|---:|
| new strict byte-exact | 16 | **20** | 0 | 0 | 0 |
| improved | 103 | 110 | 8 | 17 | 18 |
| word errors left | 1,370 | 1,335 | 355 | **287** | 288 |
| compiles | 19,147 | 22,521 | 374 | 4,577 | 5,161 |

TRAIN is the development set the families were designed on (4 new exacts, none lost). The
registered v7 prediction (v4 below v1 on word errors left) failed: 288 vs 287, and paired v4
ends closer on 3 functions, farther on 7. No arm found an exact on v7. **v4 is not adopted.**

The families do fire on fresh code (`copy_subst` improved 32 of 345 tries, taking
`ssd1306_Polyline` from 13 to 6 words; `rematerialize` and `temp_extract` improved others;
`target_reg_bind` 0 of 64). They lost where the 300-compile budget binds: under v1's
try-everything policy the extra candidates took compiles the large functions needed for
ordinary moves (`rangeElementToString` 11 -> 13 words left, `parse_host_port` 21 -> 23), the
same mechanism as v2's long moves. Coverage and budget allocation are coupled: new families
pay off only with a policy that spends the budget where they help -- which is the ranker's
job, and the ranker's "improves" label was itself the problem on v6.

**v1 against the blind pool, four clean panels (v4, v5s, v6, v7):** 7 vs 2 exact, 69 vs 35
improved, never farther on any function (55 closer); discordant exacts 5 of 5 for v1.

## Learned move ranker (third clean panel, v6): not adopted; v1 stays the default

Trained on the 16,371 shuffled TRAIN attempts (`ranker_data.py`; label = the move made its
state strictly closer). Folds are the exploration shards, disjoint by function. Selection
rule, cap rule and v6 decision rule were registered before each result
(`results/ranker/protocol.json`, `protocol-v6.json`).

**Offline, held out by function (`results/ranker/cv.json`).** 163 states contain an
improving move:

| | random | family prior (= v2 order) | feature model (logistic) | 360M reader |
|---|---:|---:|---:|---:|
| first improving move in top 20 | 125.2 | 129 | **148** | 121 |
| first improving move in top 10 | 86.3 | 93 | **127** | 90 |
| folds beating the prior | | | **3/3** | 1/3 |
| AUC | | 0.66 | **0.73-0.77** | 0.60-0.65 |

The feature model qualified; its weights are stable across folds (`decl_order` -1.1,
`decl_bind` +0.7, later search level -0.6, moving a statement later +0.4, edit on or next
to an implicated line +0.2-0.5). The 360M reader, fine-tuned once per fold on a text
window of the edit, is below random on the primary metric: **null**, the same failure as the
repair-choice model at a similar number of functions (141).

**Live, out of fold on TRAIN (141 functions).** `fp3_search.py` ranks each state's
candidates, tries the top `cap` of every frontier state per round, and advances as soon as
a round improves anything:

| | v1 (try everything) | prior, cap 20 | features, cap 10 | features, cap 20 |
|---|---:|---:|---:|---:|
| exact | **16** | 15 | 13 | 15 |
| word errors left (start 1,861) | **1,370** | 1,425 | 1,414 | 1,385 |
| compiles | 19,147 | 18,312 | **15,151** | 17,785 |

The ranker beats the prior inside the capped search (closer on 20 functions, farther on 8),
but the capped search as a whole does not beat v1; cap 20 was chosen by the registered rule.

**Clean test, v6** (32 new projects excluding every earlier panel and all TRAIN; release 8
exact, 21 repairable, 3 no candidate):

| | blind pool | v1 | prior, cap 20 | features, cap 20 |
|---|---:|---:|---:|---:|
| new strict byte-exact | 1 | **2** | **2** | 1 |
| improved | 8 | 15 | 15 | 15 |
| word errors left (start 331) | 315 | 279 | **274** | 276 |
| compiles | 346 | 3,328 | 3,386 | 3,223 |

All five exacts re-confirmed by the independent GNU reader. The ranker missed `MD5Update`,
which v1 and the prior both solved; both registered adoption rules require at least equal
exacts, so **neither the ranker nor the capped search is adopted.** One function is no
evidence either way; with TRAIN (15 vs 16) the learned ranker is at best level with v1.

**Why, from the MD5Update logs:** v1's exact path starts with an if/else inversion, then two
hard-register unbindings. `invert_if` rarely improves (7 of 420 TRAIN tries) but 2 of those 7
were exact; a ranker trained on "improves" places it low, and with a cap the first round
finds a small gain elsewhere and the level advances without it. The label rewards frequent
small gains, not the decisive step. At budget 300 most searches end because no candidate
improves, not because the budget runs out, so order buys compiles, not matches.

**v1 against the blind pool, all three clean panels (v4, v5s, v6):** 7 vs 2 exact, 52 vs 27
improved, never farther; every discordant exact favours v1 (5 of 5, one-sided sign test
p = 0.031).

## Permuter v2 on a second clean panel (v5s): v1 stays the default

v2 = v1's families plus long statement moves (4-16 positions), tried in a family order
learned from TRAIN only. The order came from a shuffled exploration of 141 TRAIN functions
(below); the rule (rate = (improved+1)/(tried+2)) was fixed in `fp2_order.py` before the
data. Registered in `protocol-v5.json` before any v5s compile, with v1's hashes re-verified.

| v5s: 20 repairable (release: 10 exact, 2 no candidate) | blind pool | v1 | v2 |
|---|---:|---:|---:|
| new strict byte-exact | 1 | **2** | **2** |
| improved over the release candidate | 9 | 15 | 15 |
| aligned word errors left (start 255) | 223 | **170** | 174 |
| compiles | 340 | 3,387 | 3,626 |

v1 and v2 found the same two exacts (`XXH32_digest`, one statement move in 2 compiles;
`_find_escape_sequences`, which the blind pool also finds), both re-confirmed by the
independent GNU reader (`results/v{1,2}-v5s/audit-exact.json`). Paired, v2 ends closer than
v1 on 2 functions and farther on 3. The registered rule (v2 becomes default only if exacts
>= v1 AND word errors left <= v1) is not met: **v1 stays the default.**

v1 against the blind pool repeats v4 on a second untouched panel: +1 exact, 15 vs 9 improved,
never farther (closer on 13, equal on 7). Across both clean panels: 5 vs 1 exact, 37 vs 19
improved; every discordant exact (4 of 4) favours the permuter, a one-sided sign test of
p = 0.0625 -- consistent, still short of conventional significance.

**Why the order did not help, read from the v2 log (not tuned on):** the search tries every
candidate of a state before moving on, so an order only changes what comes first; it prunes
nothing. v2 still spent 538 compiles on `decl_order` (last in its order, 0 improvements in
2,422 TRAIN tries), and long moves added ~1,140 candidates that competed for the same
budget. Ordering can only pay off with a cutoff -- drop or cap families per state -- and
that has to be tested on a new panel; v5s is now spent too.

### TRAIN-scale data (`train_panel.py`, `train-r2/`)

352 functions from 352 train-only corpus projects (`dataset.jsonl` use = train, so the
copyleft/decomp/dedupe guards apply), screened against every fresh panel. The release
decompiler matched 186, left 141 repairable and 25 without a candidate; TRAIN skews to small
functions (no strata quotas). The shuffled exploration (`results/train-explore-s{0,1,2}`,
budget 200) made 16,512 compiled attempts: 16 exact, 103 of 141 improved. Every attempt row
holds the parent hash and distance, the move, the localized lines, full source and outcome
-- the training set for a learned ranker. TRAIN family rates (improved / tried):
label_move 24/218, long_move 434/4504, decl_bind 104/1148, move 390/4833, frozen pool 61/1665,
invert_if 7/420 (2 of the 7 exact), frame_size 3/242, register 0/250, swap 1/669,
decl_order 0/2422.

### Construction record

- TRAIN round 1 (`train/`) stopped at b03 on a unit whose source is not UTF-8 (the inherited
  compiler wrapper hashes `source.encode()` strictly); kept as a record. Round 2 rejects such
  units at selection (2 of 453).
- TRAIN batch b10 is excluded: the inherited `repair_choice/freeze_panel.fixtures` raises
  KeyError when a batch's first row collides on a key kind (it reads `seen[kind]` before
  creating it). The collision itself was detected; `train-r2/b10/fixtures-failed.json`.
- v5 attempt 1 (`panel/v5`) failed fixtures on a non-UTF-8 unit (`showHuffTab`). `panel/v5r`
  also excluded that row's binary keys, which are coarse enough to drop two unrelated
  functions; kept as a record. `panel/v5s` excludes only the project. The inherited selector
  (one function per project, no shared key) then displaced 2 more rows by cascade -- its own
  deterministic output for that exclusion, recorded in `panel/v5s/revision.json`. No
  candidate or permuter outcome existed at any of these steps.

## Development sets

Both beat the blind 16-option pool, mainly through statement moves:

| | blind 16-option pool | failure-site permuter (<= 300 compiles) |
|---|---:|---:|
| 14 natural TRAIN residuals: exact | 2 | **4** |
| 14 natural TRAIN residuals: improved | | 10 |
| 20 fresh v3 repairable: exact | 1 | **2** |
| 20 fresh v3 repairable: improved | 7 | **15** |
| fresh v3 panel, release + repairs | 11/32 | **12/32** |

**v3 is a development set, not a held-out test.** I read the source and diffs of six v3
functions while choosing the move families (`protocol.json` records which). v4 above is
the untouched test.

Exacts the blind pool lacks: `mbedtls_sha1_update` (TRAIN, declaration binding),
`hkm_delete` (TRAIN, one statement move, 2 compiles), `do_exit` (fresh, one statement
move, 16 compiles). Found by both: `list_sort`, `gm_i_bn_mul` (TRAIN) and `save_report`
(fresh). Near misses left at one word: fresh `heap_push` (7 -> 1) and `char_int`
(4 -> 1, if/else inversion); TRAIN `processReceive` (1, unchanged).

## How it works

- `fp_localize.py`: word -> insn uid -> source line from `gcc-understanding-20261030/trace.py`
  (traced build must equal the plain build; `-g` line table joined only when its first RTL
  matches, because `-g` changes code on GCC 2.7.2). The traced words must also equal the
  graded object's words; the only accepted difference is the trailing `.text` alignment
  padding, zero words that trace labels `hazard`. Branches that differ from the target
  only in their 16-bit offset are reported separately: their label is misplaced.
- `fp_moves.py`: families aimed at the implicated lines (statement move +-1..3 within a
  straight-line segment, hard-register bind/unbind, declaration order, `register`,
  if/else inversion, commutative swap, frame resize, label move), plus the frozen pool in
  round 0 so this pool always contains the blind one.
- `fp_search.py`: beam 3, depth 4, children kept only when strictly closer on
  (word distance, byte distance); every compile graded by the release runtime's
  `full_grade`, exactly as `repair_choice/grade_panel.py` grades.

## Localization accuracy (TRAIN, planted corruptions with known lines)

`results/localize-train.json`, all 171 TRAIN-bank rows localized (0 refused):

| corruption family | corrupted line among sites | first site |
|---|---:|---:|
| literal | 33/40 | 24 |
| comparison | 42/47 | 30 |
| arithmetic | 22/25 | 13 |
| hardreg (a declaration) | 0/19 | |
| signedness (a declaration) | 1/11 | 1 |

Declarations emit no instruction, so they are reached through the variables used on a
failing line instead. The first version refused every row: trace's extent includes the
section padding. That was a silent decline in the making and is now modeled exactly.

## Where improvements came from

| family | TRAIN tried / improved | fresh tried / improved |
|---|---:|---:|
| move | 468 / 37 | 1213 / 120 |
| decl_bind | 52 / 3 | 303 / 15 |
| invert_if | 45 / 0 | 81 / 5 |
| frozen pool (5 families) | 155 / 8 | 224 / 7 |
| label_move | 18 / 1 | 42 / 1 |
| frame_size | 24 / 2 | 31 / 0 |
| decl_order | 193 / 0 | 690 / 0 |
| swap | 84 / 0 | 137 / 0 |
| register | 63 / 0 | 76 / 0 |

99% of permutations compile and link (1094/1102 TRAIN, 2787/2797 fresh), against 4-5/19
for whole-function model rewrites. Three families improved nothing on TRAIN and spend
about 30% of the budget; that is TRAIN evidence for reordering them.

## Known gaps (from reading residuals, not yet built)

- Moves are limited to +-3 statements; `packet_handler` needs one statement moved about 13.
- No expression rewrites: `test_vec_prepend` needs a different address expression.
- `label_move` fired on its motivating case (`processReceive`) but the label it moved was
  not the cause; the two missing words are elsewhere.
- Six fresh searches were still improving at 300 compiles.

## Data for a learned stage

`results/*/attempts.jsonl` logs every attempt: parent source hash and distance, the move,
the localized lines, full source, and the compiled outcome. TRAIN so far: 1,102 attempts,
51 improving, from 14 functions -- too few to train on. Fresh-panel attempts must never
be used for training.
