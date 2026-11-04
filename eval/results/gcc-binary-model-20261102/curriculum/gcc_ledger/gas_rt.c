/* GAS ledger runtime: records everything the KMC assembler (GNU as 2.6) does.

   Linked into a private as.new whose gas, bfd and opcodes objects are built
   with -fsanitize-coverage=trace-pc,trace-cmp and -finstrument-functions
   (libiberty stays plain).  This file is compiled WITHOUT those flags.  It
   only reads assembler state; gas_gate.py proves the objects unchanged.

   Records go to $GAS_LEDGER (format in FORMAT.md, "GAS ledger"):
     every basic block, comparison, switch, function entry and exit; every
     instruction line (md_assemble), directive, machine instruction emitted
     (append_insn) and macro expansion, with the input line; and, at every
     function exit (GAS_LEDGER_STATE=0 turns this off), every change to the
     frags (section bytes and layout), the fixups (future relocations) and
     the symbols, attributed to the function that had just returned.  */

#include "as.h"
#include "subsegs.h"
#include "struc-symbol.h"
#include <errno.h>
#include <string.h>
#include <stdlib.h>

typedef unsigned char u8;
typedef unsigned int u32;
typedef unsigned long long u64;

enum {
  T_PC = 0x01, T_CMP = 0x10, T_CMPF = 0x18, T_CMPD = 0x19, T_SWITCH = 0x20,
  T_ENTER = 0x30, T_EXIT = 0x31, T_CHECK = 0x6f,
  T_FRAG = 0x80, T_FIX = 0x81, T_SYM = 0x82, T_GONE = 0x83, T_PHASE = 0x84,
  T_LINE = 0x90, T_INPUT = 0x91, T_WIDE = 0x9f
};

extern void gl_where ();        /* added to input-scrub.c: physical file, line, logical line */

static FILE *out;
static int state, busy, want_state = 1, writing, checks_off;
static u8 *buf;
static size_t used;
#define CAP (1 << 22)

static void flush (void) { if (used && out) fwrite (buf, 1, used, out); used = 0; }

static void
put (const void *p, size_t n)
{
  if (used + n > CAP)
    flush ();
  if (n > CAP)
    {
      fwrite (p, 1, n, out);
      return;
    }
  memcpy (buf + used, p, n);
  used += n;
}

static void put8 (u8 v) { put (&v, 1); }
static void put32 (u32 v) { put (&v, 4); }
static void put64 (u64 v) { put (&v, 8); }
static void putstr (const char *s) { u32 n = s ? strlen (s) : 0; put32 (n); if (n) put (s, n); }

static void check (void *fn);

static void
finish (void)
{
  if (out && want_state && !checks_off)
    {
      busy = 1;
      check ((void *) 0);
      busy = 0;
    }
  flush ();
  if (out)
    fclose (out);
  out = 0;
}

static int
init (void)
{
  char *p = getenv ("GAS_LEDGER");
  if (!p)
    return state = -1;
  out = fopen (p, "wb");
  if (!out)
    {
      perror (p);
      exit (1);
    }
  buf = (u8 *) malloc (CAP);
  if (getenv ("GAS_LEDGER_STATE") && atoi (getenv ("GAS_LEDGER_STATE")) == 0)
    want_state = 0;
  atexit (finish);
  put ("GASLEDG1", 8);
  put32 (1);
  return state = 1;
}

static int
gate (void)
{
  if (busy)
    return 0;
  if (state == 0)
    init ();
  return state > 0;
}

/* Code addresses of a static, non-PIE x86-64 binary fit in 32 bits; if one
   ever does not, a T_WIDE record says so instead of silently truncating.  */
static u32
pc32 (void *p)
{
  u64 v = (u64) p;
  if (v >> 32)
    {
      put8 (T_WIDE);
      put64 (v);
    }
  return (u32) v;
}

#define RET (pc32 (__builtin_return_address (0)))

void
__sanitizer_cov_trace_pc (void)
{
  int e = errno;
  if (gate ())
    {
      u8 r[5];
      u32 pc = RET;
      r[0] = T_PC;
      memcpy (r + 1, &pc, 4);
      put (r, 5);
    }
  errno = e;
}

#define CMP(NAME, TYPE, IDX)                                   \
void NAME (TYPE a, TYPE b)                                      \
{                                                               \
  int e = errno;                                                \
  if (gate ())                                                  \
    {                                                           \
      u8 r[5 + 2 * sizeof (TYPE)];                              \
      u32 pc = RET;                                             \
      r[0] = T_CMP + (IDX);                                     \
      memcpy (r + 1, &pc, 4);                                   \
      memcpy (r + 5, &a, sizeof (TYPE));                        \
      memcpy (r + 5 + sizeof (TYPE), &b, sizeof (TYPE));        \
      put (r, sizeof r);                                        \
    }                                                           \
  errno = e;                                                    \
}

CMP (__sanitizer_cov_trace_cmp1, unsigned char, 0)
CMP (__sanitizer_cov_trace_cmp2, unsigned short, 1)
CMP (__sanitizer_cov_trace_cmp4, u32, 2)
CMP (__sanitizer_cov_trace_cmp8, u64, 3)
CMP (__sanitizer_cov_trace_const_cmp1, unsigned char, 4)
CMP (__sanitizer_cov_trace_const_cmp2, unsigned short, 5)
CMP (__sanitizer_cov_trace_const_cmp4, u32, 6)
CMP (__sanitizer_cov_trace_const_cmp8, u64, 7)

void
__sanitizer_cov_trace_cmpf (float a, float b)
{
  int e = errno;
  if (gate ())
    {
      put8 (T_CMPF);
      put32 (RET);
      put (&a, 4);
      put (&b, 4);
    }
  errno = e;
}

void
__sanitizer_cov_trace_cmpd (double a, double b)
{
  int e = errno;
  if (gate ())
    {
      put8 (T_CMPD);
      put32 (RET);
      put (&a, 8);
      put (&b, 8);
    }
  errno = e;
}

void
__sanitizer_cov_trace_switch (u64 val, u64 *cases)
{
  int e = errno;
  if (gate ())
    {
      put8 (T_SWITCH);
      put32 (RET);
      put64 (val);
      put32 (pc32 (cases));
    }
  errno = e;
}

/* ---- pointer-keyed tables of what was last seen ---- */

struct entry {
  void *key;
  u32 hash;
  int stamp;
  u8 *bytes;          /* frags: copy of the bytes last seen */
  u32 nbytes, cap;
};

struct table {
  struct entry *e;
  u32 cap, n;
  u32 live;     /* entries seen at some check and not gone */
  u32 seen;     /* of those, how many this check saw */
};

static struct table frags, fixes, syms;
static int stamp;                /* one per check */

/* Mark an entry as seen by this check; returns nonzero if this check had already seen it. */
static int
mark (struct table *t, struct entry *x)
{
  if (x->stamp == stamp)
    return 1;
  if (x->bytes)
    t->seen++;
  x->stamp = stamp;
  return 0;
}

static void
keep (struct table *t, struct entry *x, u32 n)
{
  if (!x->bytes)
    {
      t->live++;
      x->bytes = (u8 *) malloc (n > 16 ? n : 16);
      x->cap = n > 16 ? n : 16;
    }
}

static struct entry *
lookup (struct table *t, void *key)
{
  u32 i;
  if (t->n * 10 >= t->cap * 7)
    {
      struct table old = *t;
      u32 k;
      t->cap = old.cap ? old.cap * 2 : 4096;
      t->e = (struct entry *) calloc (t->cap, sizeof (struct entry));
      t->n = 0;
      for (k = 0; k < old.cap; k++)
        if (old.e[k].key)
          {
            struct entry *x = lookup (t, old.e[k].key);
            *x = old.e[k];
          }
      free (old.e);
    }
  i = (u32) (((u64) key >> 3) * 2654435761u) & (t->cap - 1);
  while (t->e[i].key && t->e[i].key != key)
    i = (i + 1) & (t->cap - 1);
  if (!t->e[i].key)
    {
      t->e[i].key = key;
      t->e[i].stamp = -1;
      t->n++;
    }
  return &t->e[i];
}

static u32
mix (u32 h, u64 v)
{
  h ^= (u32) v + 0x9e3779b9u + (h << 6) + (h >> 2);
  h ^= (u32) (v >> 32) + 0x9e3779b9u + (h << 6) + (h >> 2);
  return h;
}

static u32
hash_bytes (u32 h, const u8 *p, u32 n)
{
  u32 i;
  for (i = 0; i < n; i++)
    h = (h ^ p[i]) * 16777619u;
  return h;
}

static int changed;

static void
header (void *fn)
{
  if (!changed++)
    {
      put8 (T_CHECK);
      put32 (pc32 (fn));
    }
}

static const char *
secname (asection *s)
{
  return s && s->name ? s->name : "";
}

/* One frag: its layout and its bytes (fixed part plus variable tail).  */
static void
see_frag (void *fn, frchainS *fc, fragS *f, fragS *cur)
{
  struct entry *x = lookup (&frags, f);
  long size = f->fr_fix, var = f->fr_var;
  u32 h, total, k, runs;
  /* The frag being filled: its bytes are everything allocated on the
     frchain's obstack after its header, fixed and variable alike.  This
     stays right while frag_var/frag_new close it, when fr_fix is not yet
     set; once closed it is no longer the current frag and fr_fix + fr_var
     give the same extent.  */
  if (f == cur)
    {
      size = (char *) obstack_next_free (&fc->frch_obstack) - f->fr_literal;
      var = 0;
    }
  if (size < 0 || size > (1 << 24) || var < 0 || var > (1 << 20))
    return;
  total = size + var;
  mark (&frags, x);
  h = mix (mix (mix (mix (0, f->fr_address), size), var), f->fr_type);
  h = mix (mix (mix (mix (h, f->fr_subtype), f->fr_offset), (u64) f->fr_symbol), (u64) f->fr_next);
  h = hash_bytes (h, (u8 *) f->fr_literal, total);
  if (x->hash == h && x->bytes)
    return;
  header (fn);
  put8 (T_FRAG);
  put64 ((u64) f);
  put64 ((u64) f->fr_next);
  putstr (secname (fc->frch_seg));
  put32 (fc->frch_subseg);
  put64 (f->fr_address);
  put32 (size);
  put32 (var);
  put32 (f->fr_type);
  put32 (f->fr_subtype);
  put64 ((u64) f->fr_offset);
  put64 ((u64) f->fr_symbol);
  /* the bytes that differ from what was last seen, as runs */
  runs = 0;
  for (k = 0; k < total; k++)
    if (k >= x->nbytes || x->bytes[k] != (u8) f->fr_literal[k])
      {
        while (k < total && (k >= x->nbytes || x->bytes[k] != (u8) f->fr_literal[k]))
          k++;
        runs++;
      }
  put32 (runs);
  put32 (total);
  for (k = 0; k < total; k++)
    if (k >= x->nbytes || x->bytes[k] != (u8) f->fr_literal[k])
      {
        u32 start = k;
        while (k < total && (k >= x->nbytes || x->bytes[k] != (u8) f->fr_literal[k]))
          k++;
        put32 (start);
        put32 (k - start);
        put (f->fr_literal + start, k - start);
      }
  keep (&frags, x, total + 256);
  if (x->cap < total)
    {
      x->cap = total + 256;
      x->bytes = (u8 *) realloc (x->bytes, x->cap);
    }
  memcpy (x->bytes, f->fr_literal, total);
  x->nbytes = total;
  x->hash = h;
}

static void
see_fix (void *fn, fixS *p)
{
  struct entry *x = lookup (&fixes, p);
  u32 h;
  u8 flags = (p->fx_pcrel ? 1 : 0) | (p->fx_done ? 2 : 0) | (p->fx_plt ? 4 : 0) | (p->fx_no_overflow ? 8 : 0);
  if (mark (&fixes, x))
    return;
  h = mix (mix (mix (mix (0, (u64) p->fx_frag), p->fx_where), p->fx_size), flags);
  h = mix (mix (mix (mix (h, (u64) p->fx_addsy), (u64) p->fx_subsy), (u64) p->fx_offset), p->fx_r_type);
  h = mix (h, (u64) p->fx_addnumber);
  if (x->hash == h && x->bytes)
    return;
  header (fn);
  put8 (T_FIX);
  put64 ((u64) p);
  put64 ((u64) p->fx_frag);
  put32 (p->fx_where);
  put8 (p->fx_size);
  put8 (flags);
  put64 ((u64) p->fx_addsy);
  put64 ((u64) p->fx_subsy);
  put64 ((u64) p->fx_offset);
  put32 (p->fx_r_type);
  put64 ((u64) p->fx_addnumber);
  putstr (p->fx_addsy && p->fx_addsy->bsym ? p->fx_addsy->bsym->name : "");
  x->hash = h;
  keep (&fixes, x, 1);
}

static void
see_sym (void *fn, symbolS *s)
{
  struct entry *x = lookup (&syms, s);
  u32 h;
  asymbol *b = s->bsym;
  if (mark (&syms, x))
    return;
  h = mix (mix (mix (0, s->sy_value.X_op), (u64) s->sy_value.X_add_number), (u64) s->sy_value.X_add_symbol);
  h = mix (mix (h, (u64) s->sy_frag), (u64) b);
  if (b)
    {
      h = mix (mix (mix (h, (u64) b->section), b->flags), (u64) b->value);
      h = hash_bytes (h, (const u8 *) (b->name ? b->name : ""), b->name ? strlen (b->name) : 0);
    }
  if (x->hash == h && x->bytes)
    return;
  header (fn);
  put8 (T_SYM);
  put64 ((u64) s);
  putstr (b && b->name ? b->name : "");
  put32 (s->sy_value.X_op);
  put64 ((u64) s->sy_value.X_add_number);
  put64 ((u64) s->sy_value.X_add_symbol);
  put64 ((u64) s->sy_frag);
  putstr (b ? secname (b->section) : "");
  put32 (b ? b->flags : 0);
  put64 (b ? (u64) b->value : 0);
  x->hash = h;
  keep (&syms, x, 1);
}

static void
gone (struct table *t, int what, void *fn)
{
  u32 k;
  if (t->seen == t->live)
    return;
  for (k = 0; k < t->cap; k++)
    if (t->e[k].key && t->e[k].bytes && t->e[k].stamp != stamp && t->e[k].stamp != -2)
      {
        header (fn);
        put8 (T_GONE);
        put8 (what);
        put64 ((u64) t->e[k].key);
        t->e[k].stamp = -2;
        t->e[k].hash = 0;
        free (t->e[k].bytes);
        t->e[k].bytes = 0;
        t->e[k].nbytes = t->e[k].cap = 0;
        t->live--;
      }
}

static void
check (void *fn)
{
  frchainS *fc;
  symbolS *s;
  asection *sec;
  stamp++;
  changed = 0;
  frags.seen = fixes.seen = syms.seen = 0;
  for (fc = frchain_root; fc; fc = fc->frch_next)
    {
      fragS *f, *cur = fc == frchain_now ? frag_now : fc->frch_frag_now;
      fixS *p;
      int steps = 0;
      for (f = fc->frch_root; f && steps < (1 << 20); f = f->fr_next, steps++)
        {
          struct entry *x = lookup (&frags, f);
          if (x->stamp == stamp)
            break;              /* chains run together while writing */
          see_frag (fn, fc, f, cur);
        }
      for (p = fc->fix_root; p; p = p->fx_next)
        see_fix (fn, p);
    }
  if (stdoutput)
    for (sec = stdoutput->sections; sec; sec = sec->next)
      {
        segment_info_type *si = seg_info (sec);
        fixS *p;
        if (si)
          for (p = si->fix_root; p; p = p->fx_next)
            see_fix (fn, p);
      }
  for (s = symbol_rootP; s; s = s->sy_next)
    see_sym (fn, s);
  /* Frags are never freed while assembling; one missing from every chain
     was unlinked.  Fixups and symbols likewise. */
  gone (&frags, 0, fn);
  gone (&fixes, 1, fn);
  gone (&syms, 2, fn);
}

void
__cyg_profile_func_enter (void *fn, void *site)
{
  int e = errno;
  if (gate ())
    {
      u8 r[9];
      u32 a = pc32 (fn), b = pc32 (site);
      r[0] = T_ENTER;
      memcpy (r + 1, &a, 4);
      memcpy (r + 5, &b, 4);
      put (r, 9);
    }
  errno = e;
}

void
__cyg_profile_func_exit (void *fn, void *site)
{
  int e = errno;
  if (gate ())
    {
      u8 r[5];
      u32 a = pc32 (fn);
      r[0] = T_EXIT;
      memcpy (r + 1, &a, 4);
      put (r, 5);
      if (want_state && !checks_off)
        {
          busy = 1;
          check (fn);
          busy = 0;
        }
    }
  errno = e;
}

/* An input line or a step inside one.  KIND: 0/1 md_assemble begin/end
   (TEXT = the instruction as md_assemble received it), 2/3 directive
   begin/end (TEXT = its name), 4/5 append_insn begin/end (TEXT = mnemonic,
   OPCODE = the instruction word before fixups, PLACE = where it goes, 0 =
   at the end of the current frag), 6/7 macro begin/end (TEXT = the macro).  */
void
gl_gas_line (int kind, const char *text, unsigned long opcode, char *place)
{
  int e = errno;
  if (gate ())
    {
      char *file = 0;
      unsigned int pline = 0;
      int lline = 0;
      busy = 1;
      gl_where (&file, &pline, &lline);
      busy = 0;
      put8 (T_LINE);
      put8 (kind);
      put32 (pline);
      put32 ((u32) lline);
      putstr (text);
      put32 ((u32) opcode);
      put64 ((u64) place);
    }
  errno = e;
}

/* write_object_file begins (1) or ends (0).  From its start every frag's
   fr_fix is final; after it ends nothing more changes in the frags.  */
void
gl_gas_phase (int begin, const char *name)
{
  int e = errno;
  if (gate ())
    {
      if (want_state && !checks_off)
        {
          busy = 1;
          check ((void *) 0);
          busy = 0;
        }
      put8 (T_PHASE);
      put8 (begin);
      putstr (name);
      if (begin)
        writing = 1;
      else
        checks_off = 1;
    }
  errno = e;
}

/* The text the assembler really reads.  KMC's VR4300 multiply fix
   (read_asm in input-file.c) rewrites the source before parsing: it drops
   C comments and CRs and inserts "nop" lines between float multiplies.
   Line numbers in T_LINE records count lines of this text.  */
void
gl_gas_input (const char *name, const char *text, size_t n)
{
  int e = errno;
  if (gate ())
    {
      put8 (T_INPUT);
      putstr (name);
      put32 ((u32) n);
      put (text, n);
    }
  errno = e;
}
