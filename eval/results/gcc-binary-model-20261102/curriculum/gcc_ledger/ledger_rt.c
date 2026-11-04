/* GCC ledger runtime: records everything cc1 does while it compiles.

   Linked into a private copy of GCC 2.7.2's cc1 whose other modules are built
   with -fsanitize-coverage=trace-pc,trace-cmp and -finstrument-functions.
   This file is compiled WITHOUT those flags.  It only reads compiler state;
   it never writes any.  build.py gates every output against the stock cc1.

   Records go to $GCC_LEDGER as a binary stream (format in FORMAT.md):
     every basic block cc1 executes, every comparison with both operand
     values, every switch with its value, every function entry and exit,
     every TIMEVAR phase, the function being compiled, and -- during the RTL
     passes, when GCC_LEDGER_STATE=1 -- every change to the insn chain,
     the pseudo->hard register map, regs_ever_live and the frame size,
     detected at function exits and attributed to the function that exited.

   Nothing is recorded unless GCC_LEDGER is set.  */

#include <stdlib.h>
#include <string.h>
#include <errno.h>

/* Private copy of the RTL printer, so printing never touches the statics
   that the compiler's own dumps use.  It also brings config.h, stdio.h and
   rtl.h, which have no include guards.  (regs.h is not included: print-rtl.c
   keeps its own static reg_names.)  */
#define spaces gl_spaces
#define debug_rtx gl_debug_rtx
#define debug_rtx_count gl_debug_rtx_count
#define debug_rtx_list gl_debug_rtx_list
#define debug_rtx_find gl_debug_rtx_find
#define print_rtl gl_print_rtl
#include "print-rtl.c"
#undef spaces
#undef debug_rtx
#undef debug_rtx_count
#undef debug_rtx_list
#undef debug_rtx_find
#undef print_rtl
#include "tree.h"

extern tree current_function_decl;
extern short *reg_renumber;                          /* regs.h */
extern char regs_ever_live[FIRST_PSEUDO_REGISTER];   /* regs.h */
extern struct sequence_stack *sequence_stack;        /* emit-rtl.c: nonzero inside start_sequence */
extern int get_frame_size ();
extern void rest_of_compilation ();

typedef unsigned char u8;
typedef unsigned short u16;
typedef unsigned int u32;
typedef unsigned long long u64;

enum {
  T_PC = 0x01,
  T_CMP = 0x10,          /* + size index (0..3 for 1,2,4,8 bytes), +4 if one side constant */
  T_CMPF = 0x18, T_CMPD = 0x19,
  T_SWITCH = 0x20,
  T_ENTER = 0x30, T_EXIT = 0x31,
  T_PHASE_BEGIN = 0x40, T_PHASE_END = 0x41,
  T_FUNC = 0x50, T_FILESCOPE = 0x51,
  T_INSN = 0x60, T_ORDER = 0x61, T_RENUMBER = 0x62, T_LIVE = 0x63, T_FRAME = 0x64,
  T_CHECK = 0x6f,
  T_TOKEN = 0x70, T_NODE = 0x71, T_EXPAND_BEGIN = 0x72, T_EXPAND_END = 0x73,
  T_BIRTH = 0x74, T_ASMPOS = 0x75,
  T_TRUNC = 0x7f
};

#define LEDGER_VERSION 2

static FILE *out;
static int state;              /* 0 = not yet initialised, 1 = recording, -1 = off */
static int busy;               /* reentrancy guard: our own calls are not recorded */
static int want_state;
static int in_passes;          /* depth inside rest_of_compilation */
static int checking;           /* state checks on: inside the passes, before storage is freed */
static tree last_fn;
static u8 *buf;
static size_t used;
#define CAP (1 << 22)

static void
flush (void)
{
  if (used && out)
    fwrite (buf, 1, used, out);
  used = 0;
}

static void
finish (void)
{
  flush ();
  if (out)
    fclose (out);
  out = 0;
}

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

static void
putstr (const char *s, u32 n)
{
  put32 (n);
  put (s, n);
}

static int
init (void)
{
  char *p = getenv ("GCC_LEDGER");
  if (!p)
    return state = -1;
  out = fopen (p, "wb");
  if (!out)
    {
      perror (p);
      exit (1);
    }
  buf = (u8 *) malloc (CAP);
  want_state = getenv ("GCC_LEDGER_STATE") && atoi (getenv ("GCC_LEDGER_STATE")) > 0;
  atexit (finish);
  put ("GCCLEDG2", 8);
  put32 (LEDGER_VERSION);
  put32 (FIRST_PSEUDO_REGISTER);
  return state = 1;
}

/* Called at the top of every callback.  Returns nonzero when this event
   should be recorded.  Writes a function marker when the function being
   compiled changes.  */
static int
gate (void)
{
  if (busy)
    return 0;
  if (state == 0)
    init ();
  if (state < 0)
    return 0;
  if (current_function_decl != last_fn)
    {
      busy = 1;
      last_fn = current_function_decl;
      if (last_fn)
        {
          char *name = DECL_NAME (last_fn) ? IDENTIFIER_POINTER (DECL_NAME (last_fn)) : "";
          put8 (T_FUNC);
          putstr (name, strlen (name));
          put32 (DECL_SOURCE_LINE (last_fn));
        }
      else
        put8 (T_FILESCOPE);
      busy = 0;
    }
  return 1;
}

#define RET ((u32) __builtin_return_address (0))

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

CMP (__sanitizer_cov_trace_cmp1, u8, 0)
CMP (__sanitizer_cov_trace_cmp2, u16, 1)
CMP (__sanitizer_cov_trace_cmp4, u32, 2)
CMP (__sanitizer_cov_trace_cmp8, u64, 3)
CMP (__sanitizer_cov_trace_const_cmp1, u8, 4)
CMP (__sanitizer_cov_trace_const_cmp2, u16, 5)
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

/* cases[0] = number of case values, cases[1] = operand width in bits,
   cases[2..] = the values.  The table is static, so its address names it;
   the reader recovers the values from the ELF.  */
void
__sanitizer_cov_trace_switch (u64 val, u64 *cases)
{
  int e = errno;
  if (gate ())
    {
      put8 (T_SWITCH);
      put32 (RET);
      put64 (val);
      put32 ((u32) cases);
    }
  errno = e;
}

/* ---- state tracking during the RTL passes ---- */

#define MAXI 65536
static u32 h_pat[MAXI], h_note[MAXI];
static u8 h_live[MAXI];          /* 1 = in the chain at the last check */
static int h_stamp_of[MAXI];     /* check stamp at which the uid was last seen */
static int h_stamp;
static int *h_list, *h_list2;    /* uids in the chain at the last check, and scratch */
static int h_nlist;
static u32 h_order;
static short *h_ren;             /* copy of reg_renumber at the last check */
static int h_nren;
static char h_regs_live[FIRST_PSEUDO_REGISTER];
static int h_frame;
static int h_valid;
static int h_overflow;

static u32
mix (u32 h, u32 v)
{
  h ^= v + 0x9e3779b9u + (h << 6) + (h >> 2);
  return h;
}

static u32
hash_rtx (rtx x, int depth)
{
  u32 h;
  char *fmt;
  int i, j;
  if (x == 0)
    return 0x51ed270bu;
  if (depth > 200)
    return 0xdeadu;
  h = mix (0, GET_CODE (x));
  h = mix (h, GET_MODE (x));
  h = mix (h, (x->jump << 0) | (x->call << 1) | (x->unchanging << 2) | (x->volatil << 3)
           | (x->in_struct << 4) | (x->integrated << 5));
  fmt = GET_RTX_FORMAT (GET_CODE (x));
  for (i = 0; i < GET_RTX_LENGTH (GET_CODE (x)); i++)
    switch (fmt[i])
      {
      case 'e':
        h = mix (h, hash_rtx (XEXP (x, i), depth + 1));
        break;
      case 'E':
      case 'V':
        if (XVEC (x, i) == 0)
          h = mix (h, 7);
        else
          {
            h = mix (h, XVECLEN (x, i));
            for (j = 0; j < XVECLEN (x, i); j++)
              h = mix (h, hash_rtx (XVECEXP (x, i, j), depth + 1));
          }
        break;
      case 'i':
      case 'n':
        h = mix (h, XINT (x, i));
        break;
      case 'w':
        h = mix (h, (u32) XWINT (x, i));
        h = mix (h, (u32) ((u64) XWINT (x, i) >> 32));
        break;
      case 's':
      case 'S':
        if (XSTR (x, i))
          {
            char *s = XSTR (x, i);
            while (*s)
              h = mix (h, *s++);
          }
        break;
      case 'u':
        h = mix (h, XEXP (x, i) ? INSN_UID (XEXP (x, i)) : -1);
        break;
      default:
        break;
      }
  return h;
}

static int
is_insn (rtx x)
{
  enum rtx_code c = GET_CODE (x);
  return c == INSN || c == JUMP_INSN || c == CALL_INSN || c == NOTE || c == CODE_LABEL || c == BARRIER;
}

static int
is_real (rtx x)
{
  enum rtx_code c = GET_CODE (x);
  return c == INSN || c == JUMP_INSN || c == CALL_INSN;
}

/* What an insn says, without its chain links, cached recog code or flow's
   log links.  Notes are hashed separately.  */
static u32
insn_hash (rtx x)
{
  u32 h = mix (0, GET_CODE (x));
  switch (GET_CODE (x))
    {
    case INSN:
    case JUMP_INSN:
    case CALL_INSN:
      h = mix (h, hash_rtx (PATTERN (x), 0));
      h = mix (h, x->volatil);         /* INSN_DELETED_P */
      h = mix (h, x->unchanging);      /* INSN_ANNULLED_BRANCH_P */
      h = mix (h, x->in_struct);       /* INSN_FROM_TARGET_P */
      if (GET_CODE (x) == JUMP_INSN && JUMP_LABEL (x))
        h = mix (h, INSN_UID (JUMP_LABEL (x)));
      if (GET_CODE (x) == CALL_INSN)
        h = mix (h, hash_rtx (CALL_INSN_FUNCTION_USAGE (x), 0));
      break;
    case NOTE:
      h = mix (h, NOTE_LINE_NUMBER (x));
      break;
    case CODE_LABEL:
      h = mix (h, CODE_LABEL_NUMBER (x));
      break;
    default:
      break;
    }
  return h;
}

static void
print_insn (rtx x)
{
  char *text = 0;
  size_t n = 0;
  FILE *m = open_memstream (&text, &n);
  outfile = m;
  sawclose = 0;
  print_rtx (x);
  fclose (m);
  putstr (text, n);
  free (text);
}

static int changed;

static void
header (void *fn)
{
  if (!changed++)
    {
      put8 (T_CHECK);
      put32 ((u32) fn);
    }
}

static void
check_state (void *fn)
{
  rtx x;
  int count = 0, i, nren, *tmp;
  u32 order = 0x1234567u;
  short *ren = reg_renumber;
  /* Inside start_sequence ... end_sequence, get_insns () is the side
     sequence being built, not the function: wait until it is closed.  The
     next check outside sees every change made meanwhile.  */
  if (sequence_stack)
    return;
  changed = 0;
  h_stamp++;
  for (x = get_insns (); x; x = NEXT_INSN (x))
    {
      int uid;
      u32 hp, hn;
      if (count >= 4 * MAXI || !is_insn (x) || (uid = INSN_UID (x)) < 0 || uid >= MAXI)
        {
          put8 (T_TRUNC);
          put32 ((u32) fn);
          put32 (count);
          h_overflow = 1;
          return;
        }
      h_list2[count++] = uid;
      order = mix (order, uid);
      h_stamp_of[uid] = h_stamp;
      hp = insn_hash (x);
      /* Everything else the dumps print about an insn: notes, flow's log
         links and the recognised pattern number (which template final uses).  */
      hn = is_real (x)
        ? mix (mix (hash_rtx (REG_NOTES (x), 0), hash_rtx (LOG_LINKS (x), 0)), INSN_CODE (x))
        : 0;
      if (!h_live[uid] || h_pat[uid] != hp || h_note[uid] != hn)
        {
          header (fn);
          put8 (T_INSN);
          put32 (uid);
          put8 (!h_live[uid] ? 0 : h_pat[uid] != hp ? 1 : 3);
          print_insn (x);
          h_pat[uid] = hp;
          h_note[uid] = hn;
          h_live[uid] = 1;
        }
    }
  for (i = 0; i < h_nlist; i++)
    if (h_stamp_of[h_list[i]] != h_stamp && h_live[h_list[i]])
      {
        header (fn);
        put8 (T_INSN);
        put32 (h_list[i]);
        put8 (2);
        put32 (0);
        h_live[h_list[i]] = 0;
      }
  tmp = h_list;
  h_list = h_list2;
  h_list2 = tmp;
  h_nlist = count;
  if (!h_valid || order != h_order)
    {
      header (fn);
      put8 (T_ORDER);
      put32 (count);
      for (i = 0; i < count; i++)
        put32 (h_list[i]);
      h_order = order;
    }
  nren = ren ? max_reg_num () : 0;
  if (ren)
    {
      int diffs = 0;
      if (h_nren < nren)
        {
          h_ren = (short *) realloc (h_ren, nren * sizeof (short));
          for (i = h_nren; i < nren; i++)
            h_ren[i] = -2;
          h_nren = nren;
        }
      for (i = 0; i < nren; i++)
        if (h_ren[i] != ren[i])
          diffs++;
      if (diffs)
        {
          header (fn);
          put8 (T_RENUMBER);
          put32 (diffs);
          for (i = 0; i < nren; i++)
            if (h_ren[i] != ren[i])
              {
                put32 (i);
                put32 ((u32) (int) h_ren[i]);
                put32 ((u32) (int) ren[i]);
                h_ren[i] = ren[i];
              }
        }
    }
  if (!h_valid || memcmp (h_regs_live, regs_ever_live, FIRST_PSEUDO_REGISTER))
    {
      header (fn);
      put8 (T_LIVE);
      put (regs_ever_live, FIRST_PSEUDO_REGISTER);
      memcpy (h_regs_live, regs_ever_live, FIRST_PSEUDO_REGISTER);
    }
  i = get_frame_size ();
  if (!h_valid || i != h_frame)
    {
      header (fn);
      put8 (T_FRAME);
      put32 (i);
      h_frame = i;
    }
  h_valid = 1;
}

static void
reset_state (void)
{
  int i;
  for (i = 0; i < h_nlist; i++)
    h_live[h_list[i]] = 0;
  memset (h_live, 0, sizeof h_live);
  if (!h_list)
    {
      h_list = (int *) malloc (4 * MAXI * sizeof (int));
      h_list2 = (int *) malloc (4 * MAXI * sizeof (int));
    }
  h_nlist = 0;
  h_valid = 0;
  h_overflow = 0;
  free (h_ren);
  h_ren = 0;
  h_nren = 0;
}

void
__cyg_profile_func_enter (void *fn, void *site)
{
  int e = errno;
  if (gate ())
    {
      u8 r[9];
      u32 a = (u32) fn, b = (u32) site;
      r[0] = T_ENTER;
      memcpy (r + 1, &a, 4);
      memcpy (r + 5, &b, 4);
      put (r, 9);
      if (fn == (void *) rest_of_compilation && in_passes++ == 0)
        {
          put8 (T_PHASE_BEGIN);
          putstr ("rest_of_compilation", 19);
          put32 (0);
          if (want_state)
            {
              busy = 1;
              reset_state ();
              checking = 1;
              check_state (fn);
              busy = 0;
            }
        }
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
      u32 a = (u32) fn;
      r[0] = T_EXIT;
      memcpy (r + 1, &a, 4);
      put (r, 5);
      if (checking && !h_overflow)
        {
          busy = 1;
          check_state (fn);
          busy = 0;
        }
      if (fn == (void *) rest_of_compilation && --in_passes == 0)
        {
          checking = 0;
          put8 (T_PHASE_END);
          putstr ("rest_of_compilation", 19);
          put32 (0);
        }
    }
  errno = e;
}

/* TIMEVAR phases in toplev.c: the variable name and the source line say
   which pass or which dump.  The state is checked at every phase boundary
   first (fn 0 = code in rest_of_compilation's own body), so a phase record
   always follows the state it begins or ends with.  State checks stop when
   final ends, because rest_of_compilation releases the function's storage
   after that.  */
void
gl_phase (char *name, int line, int begin)
{
  int e = errno;
  if (gate ())
    {
      if (checking && !h_overflow)
        {
          busy = 1;
          check_state ((void *) 0);
          busy = 0;
        }
      put8 (begin ? T_PHASE_BEGIN : T_PHASE_END);
      putstr (name, strlen (name));
      put32 (line);
      if (!begin && checking && !strcmp (name, "final_time"))
        checking = 0;
    }
  errno = e;
}

/* ---- source provenance: lexer, trees, expansion, insn births ---- */

extern FILE *finput;
static u32 lex_off;            /* bytes of finput consumed, net of ungetc */
static u32 lex_tokens;         /* tokens returned so far */
static int lex_depth;          /* inside yylex: nodes made now belong to the token being read */

int
gl_getc (FILE *f)
{
  int c = getc (f);
  if (f == finput && c != EOF)
    lex_off++;
  return c;
}

int
gl_ungetc (int c, FILE *f)
{
  if (f == finput && c != EOF)
    lex_off--;
  return ungetc (c, f);
}

void
gl_lexing (int begin)
{
  lex_depth += begin ? 1 : -1;
}

/* A token just returned by yylex.  END is the offset in the preprocessed
   input just past the token (a character held back in c-lex.c's nextchar
   is not consumed yet).  VALUE is the IDENTIFIER_NODE or constant node for
   identifiers, type names, constants and strings.  */
void
gl_token (int code, int held, int line, char *value)
{
  int e = errno;
  lex_tokens++;
  if (gate ())
    {
      put8 (T_TOKEN);
      put32 (lex_tokens);
      put32 (code);
      put32 (lex_off - (held ? 1 : 0));
      put32 (line);
      put32 ((u32) value);
      put8 (lex_depth > 0);      /* read by check_newline inside another yylex: a # directive */
    }
  errno = e;
}

/* Every tree node, when it is made or copied: which token the lexer had
   reached, whether the lexer itself made it, and who asked.  */
void
gl_node (tree t, int code, int copy, tree from, void *site)
{
  int e = errno;
  if (gate ())
    {
      put8 (T_NODE);
      put32 ((u32) t);
      put32 (code);
      put8 ((copy ? 1 : 0) | (lex_depth ? 2 : 0));
      put32 ((u32) site);
      put32 ((u32) from);
      put32 (lex_tokens);
    }
  errno = e;
}

static void
text_of_rtx (rtx x)
{
  char *text = 0;
  size_t n = 0;
  FILE *m;
  if (!x)
    {
      put32 (0);
      return;
    }
  m = open_memstream (&text, &n);
  outfile = m;
  sawclose = 0;
  print_rtx (x);
  fclose (m);
  putstr (text, n);
  free (text);
}

static void
describe (tree t)
{
  char b[512];
  int n = 0;
  b[0] = 0;
  if (!t)
    {
      putstr ("", 0);
      return;
    }
  n += sprintf (b + n, "code=%s ", tree_code_name[(int) TREE_CODE (t)]);
  if (TREE_TYPE (t) && TREE_CODE_CLASS (TREE_CODE (TREE_TYPE (t))) == 't')
    n += sprintf (b + n, "mode=%s ", GET_MODE_NAME (TYPE_MODE (TREE_TYPE (t))));
  switch (TREE_CODE_CLASS (TREE_CODE (t)))
    {
    case 'd':
      n += snprintf (b + n, sizeof b - n, "decl=%s line=%d uid=%d",
                     DECL_NAME (t) ? IDENTIFIER_POINTER (DECL_NAME (t)) : "", DECL_SOURCE_LINE (t), DECL_UID (t));
      break;
    case 'c':
      if (TREE_CODE (t) == INTEGER_CST)
        n += sprintf (b + n, "int=%ld:%ld", (long) TREE_INT_CST_LOW (t), (long) TREE_INT_CST_HIGH (t));
      else if (TREE_CODE (t) == STRING_CST)
        n += sprintf (b + n, "string_length=%d", TREE_STRING_LENGTH (t));
      break;
    default:
      break;
    }
  putstr (b, n);
}

/* expand_expr (0), expand_assignment (1), do_jump (2) and expand_expr_stmt
   (3), on entry and exit.  Entry records the node, its code, its operands
   and a description; exit records the rtx the expansion returned.  */
void
gl_expand (int kind, tree exp, tree from, int begin, rtx result)
{
  int e = errno;
  if (gate ())
    {
      busy = 1;
      if (begin)
        {
          int i, n = 0;
          int code = exp ? (int) TREE_CODE (exp) : -1;
          if (exp && TREE_CODE_CLASS (TREE_CODE (exp)) && strchr ("e<12rs", TREE_CODE_CLASS (TREE_CODE (exp))))
            n = tree_code_length[code];
          if (n > 8)
            n = 8;
          put8 (T_EXPAND_BEGIN);
          put8 (kind);
          put32 ((u32) exp);
          put32 (code);
          put32 ((u32) from);
          put8 (n);
          for (i = 0; i < n; i++)
            put32 ((u32) TREE_OPERAND (exp, i));
          describe (exp);
          if (exp && TREE_CODE_CLASS (TREE_CODE (exp)) == 'd' && DECL_RTL (exp))
            text_of_rtx (DECL_RTL (exp));
          else
            put32 (0);
        }
      else
        {
          put8 (T_EXPAND_END);
          put8 (kind);
          put32 ((u32) exp);
          text_of_rtx (result);
        }
      busy = 0;
    }
  errno = e;
}

/* An insn, note, label or barrier was given its uid.  */
void
gl_birth (rtx x)
{
  int e = errno;
  if (gate ())
    {
      put8 (T_BIRTH);
      put32 (INSN_UID (x));
      put32 (GET_CODE (x));
    }
  errno = e;
}

/* Where the assembly output stands, around the code that writes it:
   0/1 final_scan_insn, 2/3 output_asm_insn (with its template),
   4/5 function_prologue, 6/7 function_epilogue, 8/9 assemble_variable.
   The stream is flushed first, so the offset is exact; flushing changes
   when bytes are written, never which.  */
void
gl_asm (int what, rtx insn, FILE *file, char *text)
{
  int e = errno;
  if (file && gate ())
    {
      long off;
      fflush (file);
      off = ftell (file);
      put8 (T_ASMPOS);
      put8 (what);
      put32 (insn ? INSN_UID (insn) : 0);
      put32 ((u32) off);
      if (text)
        putstr (text, strlen (text));
      else
        put32 (0);
    }
  errno = e;
}
