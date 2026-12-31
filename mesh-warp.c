/*
 * mesh-warp.c - Optimized GEGL operation & ctypes preview/mesh core.
 *
 * BUILD (Linux / macOS) - with the filter-dialog watcher (recommended):
    gcc -O3 -ftree-vectorize -fno-math-errno -fno-trapping-math -shared -fPIC -pthread \
        -DMW_HAVE_GTK -Wl,-z,nodelete \
        -I. mesh-warp.c -o mesh-warp.so -lm \
        $(pkg-config --cflags --libs gegl-0.4 glib-2.0 gtk+-3.0)
 *
 * BUILD (Windows MinGW-w64 / MSYS2 UCRT64; needs mingw-w64-ucrt-x86_64-gtk3):
	gcc -O3 -ftree-vectorize -fno-math-errno -fno-trapping-math -shared -Wl,--export-all-symbols -DMW_HAVE_GTK \
	    -I. mesh-warp.c -o mesh-warp.dll \
	    $(pkg-config --cflags --libs gegl-0.4 glib-2.0 gtk+-3.0)
 *
 * Without -DMW_HAVE_GTK (and without gtk+-3.0) the build still works; only
 * the "click the filter in the fx list -> open the Python window" watcher
 * is left out.
 */

#ifdef GEGL_PROPERTIES

property_int (cols, "Columns", 4)
  value_range (1, 1024)

property_int (rows, "Rows", 4)
  value_range (1, 1024)

property_string (grid_json, "Grid JSON", "")

property_string (xs_json, "Source X JSON", "")
  description ("Source-space x of the cols+1 grid lines, e.g. [0,40,100]. "
               "Empty = evenly spaced (Split Warp support).")

property_string (ys_json, "Source Y JSON", "")
  description ("Source-space y of the rows+1 grid lines. Empty = evenly spaced.")

property_int (pad_left, "Pad Left", 0)
property_int (pad_top,  "Pad Top", 0)
property_int (orig_width,  "Original Width", 0)
property_int (orig_height, "Original Height", 0)

property_string (pins_json, "Pins JSON", "")
  description ("Puppet-pin metadata for Python round-trip. Ignored by C.")

property_string (mode, "Mode", "grid")
  description ("Editing mode ('grid' or 'puppet'). Ignored by C.")

#else

#define GEGL_OP_FILTER
#define GEGL_OP_NAME     mesh_warp
#define GEGL_OP_C_FILE   "mesh-warp.c"

#include "gegl-op.h"
#include <math.h>
#include <string.h>
#include <stdio.h>
#include <stdint.h>
#include <stdlib.h>

/* Filter-dialog watcher (needs GTK; build adds -DMW_HAVE_GTK). */
#ifdef MW_HAVE_GTK
# include <gtk/gtk.h>
# include <glib/gstdio.h>
#endif

#ifdef _WIN32
# define WIN32_LEAN_AND_MEAN
# include <windows.h>
#else
# include <pthread.h>
#endif

/* ==================================================================
 * Export Macro for Windows DLL & Linux/macOS
 * ================================================================== */
#ifdef _WIN32
  #define MW_EXPORT __declspec(dllexport)
#elif defined(__GNUC__) && __GNUC__ >= 4
  #define MW_EXPORT __attribute__((visibility("default")))
#else
  #define MW_EXPORT
#endif

/* ==================================================================
 * GEGL operation
 * ================================================================== */

typedef struct { gdouble x, y; } Vec2;

typedef struct {
  gint      ref_count;
  Vec2     *grid;
  gint      n;
  gint      cols, rows;
  gchar    *grid_json;
  uint64_t  grid_hash;
  gsize     grid_len;
  gdouble  *qmin_x, *qmax_x, *qmin_y, *qmax_y;
  gdouble  *xs, *ys;            /* source line positions; NULL = uniform */
  gchar    *xs_json, *ys_json;  /* copies, for cache validation          */
} MeshCache;

static GMutex g_cache_mutex;

static uint64_t
mw_fnv1a (const char *s, gsize len)
{
  uint64_t h = 1469598103934665603ULL;
  gsize i;

  for (i = 0; i < len; i++)
    {
      h ^= (uint8_t) s[i];
      h *= 1099511628211ULL;
    }

  return h;
}

static void
mesh_cache_unref (gpointer data)
{
  MeshCache *c = data;
  if (!c) return;
  if (g_atomic_int_dec_and_test (&c->ref_count))
    {
      g_free (c->grid);
      g_free (c->grid_json);
      g_free (c->qmin_x);
      g_free (c->qmax_x);
      g_free (c->qmin_y);
      g_free (c->qmax_y);
      g_free (c->xs);
      g_free (c->ys);
      g_free (c->xs_json);
      g_free (c->ys_json);
      g_free (c);
    }
}

static Vec2 *
parse_grid_json (const gchar *json, gint expected_count)
{
  if (!json || !*json || expected_count <= 0) return NULL;
  Vec2 *out = g_new (Vec2, expected_count);
  const gchar *p = json;
  gint i = 0;

  while (*p && i < expected_count)
    {
      while (*p)
        {
          if (*p == '[')
            {
              const gchar *q = p + 1;
              while (*q && g_ascii_isspace (*q)) q++;
              if (g_ascii_isdigit (*q) || *q == '-' || *q == '.' || *q == '+')
                {
                  p = q;
                  break;
                }
            }
          p++;
        }
      if (!*p) break;

      gchar *endptr;
      gdouble x = g_ascii_strtod (p, &endptr);
      if (endptr == p) { g_free (out); return NULL; }
      p = endptr;
      while (*p && (*p == ',' || g_ascii_isspace (*p))) p++;
      gdouble y = g_ascii_strtod (p, &endptr);
      if (endptr == p) { g_free (out); return NULL; }
      p = endptr;
      while (*p && *p != ']') p++;
      if (!*p) { g_free (out); return NULL; }
      p++;
      out[i].x = x;
      out[i].y = y;
      i++;
    }

  if (i != expected_count)
    {
      g_free (out);
      return NULL;
    }

  return out;
}

/* Parses a flat JSON array of exactly `expected` strictly increasing numbers,
 * e.g. "[0, 12.5, 40]". Returns NULL for empty / malformed / wrong-length /
 * non-increasing input (the caller then falls back to even spacing). */
static gdouble *
parse_num_array_json (const gchar *json, gint expected)
{
  if (!json || !*json || expected <= 0) return NULL;
  const gchar *p = strchr (json, '[');
  if (!p) return NULL;
  p++;

  gdouble *out = g_new (gdouble, expected);
  gint i = 0;

  while (*p)
    {
      while (*p && (*p == ',' || g_ascii_isspace (*p))) p++;
      if (!*p || *p == ']') break;
      if (i >= expected) { g_free (out); return NULL; }

      gchar *endptr;
      gdouble v = g_ascii_strtod (p, &endptr);
      if (endptr == p) { g_free (out); return NULL; }
      out[i++] = v;
      p = endptr;
    }

  if (i != expected) { g_free (out); return NULL; }
  for (gint k = 1; k < expected; k++)
    if (!(out[k] > out[k - 1])) { g_free (out); return NULL; }

  return out;
}

/* Source-space position of grid line i (0..n) along one axis. */
static inline gdouble
mw_src_pos (const gdouble *axis, gint i, gint n, gint extent)
{
  return axis ? axis[i] : (gdouble) extent * (gdouble) i / (gdouble) n;
}

static MeshCache *
build_mesh_cache (GeglProperties *o, uint64_t h, gsize len)
{
  gint cols = o->cols, rows = o->rows;
  if (cols < 1 || rows < 1) return NULL;

  gint n = (cols + 1) * (rows + 1);
  Vec2 *grid = parse_grid_json (o->grid_json, n);
  if (!grid) return NULL;

  MeshCache *c = g_new0 (MeshCache, 1);
  c->ref_count = 1;
  c->grid      = grid;
  c->n         = n;
  c->cols      = cols;
  c->rows      = rows;
  c->grid_json = g_strdup (o->grid_json);
  c->grid_hash = h;
  c->grid_len  = len;
  c->xs_json   = g_strdup (o->xs_json ? o->xs_json : "");
  c->ys_json   = g_strdup (o->ys_json ? o->ys_json : "");
  c->xs        = parse_num_array_json (c->xs_json, cols + 1);
  c->ys        = parse_num_array_json (c->ys_json, rows + 1);

  gint n_quads = cols * rows;
  c->qmin_x = g_new (gdouble, n_quads);
  c->qmax_x = g_new (gdouble, n_quads);
  c->qmin_y = g_new (gdouble, n_quads);
  c->qmax_y = g_new (gdouble, n_quads);

  for (gint r = 0; r < rows; r++)
    for (gint cc = 0; cc < cols; cc++)
      {
        Vec2 d00 = grid[r       * (cols + 1) + cc];
        Vec2 d10 = grid[r       * (cols + 1) + (cc + 1)];
        Vec2 d11 = grid[(r + 1) * (cols + 1) + (cc + 1)];
        Vec2 d01 = grid[(r + 1) * (cols + 1) + cc];
        gint qi  = r * cols + cc;

        c->qmin_x[qi] = MIN (MIN (d00.x, d10.x), MIN (d11.x, d01.x));
        c->qmax_x[qi] = MAX (MAX (d00.x, d10.x), MAX (d11.x, d01.x));
        c->qmin_y[qi] = MIN (MIN (d00.y, d10.y), MIN (d11.y, d01.y));
        c->qmax_y[qi] = MAX (MAX (d00.y, d10.y), MAX (d11.y, d01.y));
      }

  return c;
}

static inline gboolean
cache_is_valid (MeshCache *c, GeglProperties *o, uint64_t h, gsize len)
{
  return c &&
         c->cols == o->cols &&
         c->rows == o->rows &&
         c->grid_len == len &&
         c->grid_hash == h &&
         c->grid_json &&
         o->grid_json &&
         g_strcmp0 (c->xs_json, o->xs_json ? o->xs_json : "") == 0 &&
         g_strcmp0 (c->ys_json, o->ys_json ? o->ys_json : "") == 0 &&
         strcmp (c->grid_json, o->grid_json) == 0;
}

/* Returns a ref-counted MeshCache; caller must call mesh_cache_unref(cache). */
static MeshCache *
get_mesh_cache (GeglOperation *operation)
{
  GeglProperties *o = GEGL_PROPERTIES (operation);
  const gchar *gj = o->grid_json ? o->grid_json : "";
  gsize len = strlen (gj);
  uint64_t h = mw_fnv1a (gj, len);
  MeshCache *cache;

  g_mutex_lock (&g_cache_mutex);
  cache = g_object_get_data (G_OBJECT (operation), "mesh-warp-cache");
  if (!cache_is_valid (cache, o, h, len))
    {
      if (cache)
        g_object_set_data (G_OBJECT (operation), "mesh-warp-cache", NULL);
      cache = build_mesh_cache (o, h, len);
      if (cache)
        g_object_set_data_full (G_OBJECT (operation), "mesh-warp-cache",
                                cache, mesh_cache_unref);
    }
  if (cache)
    g_atomic_int_inc (&cache->ref_count);
  g_mutex_unlock (&g_cache_mutex);
  return cache;
}

#ifdef MW_HAVE_GTK
/* ==================================================================
 * Filter-dialog watcher (GIMP main process only; on by default, disable
 * with MW_WATCH=0, MW_WATCH=2 = dry run, MW_DEBUG=1 = timestamped log).
 *
 * Event driven: no timer, no polling. An emission hook on GtkWidget::map
 * fires only when some widget is mapped; the cheap checks (top-level
 * dialog, title) run only for those rare events. On a hit the GEGL options
 * dialog is made fully transparent at once (no flash) and a trigger file is
 * written; the persistent Python plug-in (file monitor) re-opens the real
 * Mesh Warp window and writes an ack file when its first frame is drawn,
 * after which the hidden dialog is cancelled.
 *
 * gegl-op.h generates gegl_module_register() itself, so the watcher starts
 * from a constructor that runs when GEGL dlopen()s this module.
 * ================================================================== */
static gulong   mw_watch_hook    = 0;
static guint    mw_watch_sig     = 0;
static gint64   mw_watch_last    = 0;
static gboolean mw_watch_pending = FALSE;

static gboolean
mw_debug_on (void)
{
  const char *e = getenv ("MW_DEBUG");
  return e && *e && g_strcmp0 (e, "0") != 0;
}

/* wall-clock ms (mod 1e6), comparable with the Python plug-in's [t=] stamps */
static long
mw_ts (void)
{
  return (long) ((g_get_real_time () / 1000) % 1000000);
}

static gboolean
mw_watch_is_target (GtkWidget *w)
{
  const gchar *t;
  GtkWidget *tb;

  if (!GTK_IS_DIALOG (w) || !gtk_widget_is_toplevel (w))
    return FALSE;

  t  = gtk_window_get_title (GTK_WINDOW (w));
  tb = gtk_window_get_titlebar (GTK_WINDOW (w));
  if ((!t || !*t) && tb && GTK_IS_HEADER_BAR (tb))
    t = gtk_header_bar_get_title (GTK_HEADER_BAR (tb));

  return t && strstr (t, "Mesh Warp") != NULL;
}

/* Hard timeout so a missing watcher can never leave a hidden dialog around. */
#define MW_WATCH_ACK_TIMEOUT_US (4 * G_USEC_PER_SEC)

/* Once the Python side has taken the trigger it writes a "claim" file; the
 * wait is then extended (building the editor for a huge layer can take far
 * longer than the short unclaimed timeout). */
#define MW_WATCH_CLAIM_TIMEOUT_US (120 * G_USEC_PER_SEC)

typedef struct
{
  GtkWidget *w;
  gint64     deadline;
  gboolean   claimed;
} MwWatchWait;

static gchar *
mw_watch_path (const char *name)
{
  return g_build_filename (g_get_tmp_dir (), name, NULL);
}

static gboolean
mw_watch_close_poll (gpointer data)
{
  MwWatchWait *wt = data;
  gchar *ack = mw_watch_path ("mesh-warp-ack");
  gboolean acked = g_file_test (ack, G_FILE_TEST_EXISTS);

  if (!wt->claimed)
    {
      gchar *claim = mw_watch_path ("mesh-warp-claim");

      if (g_file_test (claim, G_FILE_TEST_EXISTS))
        {
          wt->claimed  = TRUE;
          wt->deadline = g_get_monotonic_time () + MW_WATCH_CLAIM_TIMEOUT_US;
          g_unlink (claim);
          if (mw_debug_on ())
            fprintf (stderr, "[t=%ld] [mw-watch] editor claimed trigger\n",
                     mw_ts ());
        }
      g_free (claim);
    }

  /* Windows: unlink fails while the writer still has the file open; keep
     polling until it can be removed (or the timeout hits). */
  if (acked && g_unlink (ack) != 0 &&
      g_get_monotonic_time () < wt->deadline)
    {
      g_free (ack);
      return G_SOURCE_CONTINUE;
    }

  if (acked || g_get_monotonic_time () >= wt->deadline)
    {
      g_free (ack);

      if (GTK_IS_DIALOG (wt->w))
        gtk_dialog_response (GTK_DIALOG (wt->w), GTK_RESPONSE_CANCEL);
      if (mw_debug_on ())
        fprintf (stderr, "[t=%ld] [mw-watch] closed dialog (%s)\n", mw_ts (),
                 acked ? "acked" : "timeout");

      g_object_unref (wt->w);
      g_free (wt);
      mw_watch_pending = FALSE;
      return G_SOURCE_REMOVE;
    }

  g_free (ack);
  return G_SOURCE_CONTINUE;
}

static gboolean
mw_watch_close_idle (gpointer data)
{
  GtkWidget *w = GTK_WIDGET (data);

  if (g_strcmp0 (getenv ("MW_WATCH"), "2") == 0)
    {
      gtk_widget_set_opacity (w, 1.0);
      if (mw_debug_on ())
        fprintf (stderr, "[mw-watch] dry run: would close dialog\n");
      g_object_unref (w);
      mw_watch_pending = FALSE;
    }
  else
    {
      MwWatchWait *wt = g_new0 (MwWatchWait, 1);
      gchar *trig = mw_watch_path ("mesh-warp-trigger");
      gchar *ack  = mw_watch_path ("mesh-warp-ack");

      gchar *claim = mw_watch_path ("mesh-warp-claim");

      g_unlink (ack);                       /* drop any stale ack/claim first */
      g_unlink (claim);
      {
        /* "1\n<title of the image window the dialog belongs to>": the title
           contains "<image name>-<image id>.<n>", which the Python side uses
           to open the editor for the image whose fx entry was clicked. */
        GtkWindow *par = gtk_window_get_transient_for (GTK_WINDOW (w));
        const gchar *pt = par ? gtk_window_get_title (par) : NULL;
        gchar *buf = g_strdup_printf ("1\n%s", pt ? pt : "");

        g_file_set_contents (trig, buf, -1, NULL);
        g_free (buf);
      }
      g_free (trig);
      g_free (ack);
      g_free (claim);

      wt->w = w;                            /* keeps our ref */
      wt->deadline = g_get_monotonic_time () + MW_WATCH_ACK_TIMEOUT_US;
      g_timeout_add (5, mw_watch_close_poll, wt);
    }

  return G_SOURCE_REMOVE;
}

static gboolean
mw_watch_map_hook (GSignalInvocationHint *ihint, guint n_params,
                   const GValue *params, gpointer data)
{
  GtkWidget *w;
  gint64 now;

  (void) ihint; (void) data;

  if (n_params < 1 || !G_VALUE_HOLDS_OBJECT (&params[0]))
    return TRUE;

  w = g_value_get_object (&params[0]);
  if (w && mw_debug_on () && GTK_IS_DIALOG (w) && gtk_widget_is_toplevel (w))
    {
      const gchar *dt = gtk_window_get_title (GTK_WINDOW (w));
      GtkWidget *dtb = gtk_window_get_titlebar (GTK_WINDOW (w));
      if ((!dt || !*dt) && dtb && GTK_IS_HEADER_BAR (dtb))
        dt = gtk_header_bar_get_title (GTK_HEADER_BAR (dtb));
      fprintf (stderr, "[t=%ld] [mw-watch] dialog seen: title=\"%s\"\n",
               mw_ts (), dt ? dt : "(null)");
    }
  if (!w || !mw_watch_is_target (w))
    return TRUE;

  if (mw_watch_pending)
    return TRUE;

  now = g_get_monotonic_time ();
  if (now - mw_watch_last < G_USEC_PER_SEC / 2)
    return TRUE;
  mw_watch_last = now;

  if (mw_debug_on ())
    fprintf (stderr, "[t=%ld] [mw-watch] dialog mapped\n", mw_ts ());

  mw_watch_pending = TRUE;
  gtk_widget_set_opacity (w, 0.0);
  g_idle_add_full (G_PRIORITY_HIGH, mw_watch_close_idle, g_object_ref (w), NULL);
  return TRUE;
}

/* Runs from the main loop (retried until it works): the module is loaded
 * by gegl_init() long before GTK is up, so GtkWidget::map cannot be looked
 * up from the constructor itself. */
static gboolean
mw_watch_install (gpointer data)
{
  static gint tries = 0;

  (void) data;

  if (mw_watch_hook)
    return G_SOURCE_REMOVE;

  mw_watch_sig = g_signal_lookup ("map", GTK_TYPE_WIDGET);
  if (!mw_watch_sig)
    {
      if (++tries < 100)                    /* ~20 s, then give up */
        return G_SOURCE_CONTINUE;
      if (mw_debug_on ())
        fprintf (stderr, "[mw-watch] gave up: GtkWidget::map not found\n");
      return G_SOURCE_REMOVE;
    }

  mw_watch_hook = g_signal_add_emission_hook (mw_watch_sig, 0,
                                              mw_watch_map_hook, NULL, NULL);
  if (mw_debug_on ())
    fprintf (stderr, "[mw-watch] started, event-driven (after %d retries)\n",
             tries);
  return G_SOURCE_REMOVE;
}

static void
mw_watch_start (void)
{
  const char *prg = g_get_prgname ();
  const char *env = getenv ("MW_WATCH");

  if (mw_debug_on ())
    fprintf (stderr, "[mw-watch] init called (prgname=%s, active=%s)\n",
             prg ? prg : "(null)", getenv ("MW_WATCH_ACTIVE") ? "yes" : "no");

  if (mw_watch_hook)
    return;

  if (env && g_strcmp0 (env, "0") == 0)
    return;

  /* GEGL can load this module more than once; only the first copy owns the
     hook (build with -Wl,-z,nodelete so it is never unmapped). The guard
     variable is specific to Mesh Warp so it never clashes with the Puppet
     Warp watcher living in the same GIMP process. */
  if (getenv ("MW_WATCH_ACTIVE"))
    return;

  /* only inside GIMP itself, never in a plug-in process */
  if (!prg || g_ascii_strncasecmp (prg, "gimp", 4) != 0)
    {
      if (mw_debug_on ())
        fprintf (stderr, "[mw-watch] not started: prgname=%s\n",
                 prg ? prg : "(null)");
      return;
    }

#ifdef _WIN32
  /* No -Wl,-z,nodelete on Windows: pin this DLL so GEGL can never unload
     the code the hook points into. */
  {
    HMODULE self_mod = NULL;
    GetModuleHandleExA (GET_MODULE_HANDLE_EX_FLAG_PIN |
                        GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS,
                        (LPCSTR) &mw_watch_start, &self_mod);
  }
#endif

  g_setenv ("MW_WATCH_ACTIVE", "1", TRUE);
  g_timeout_add (200, mw_watch_install, NULL);
}

#if defined(__GNUC__) || defined(__clang__)
__attribute__((constructor)) static void
mw_watch_ctor (void)
{
  mw_watch_start ();
}
#endif
#endif /* MW_HAVE_GTK */

static void
prepare (GeglOperation *operation)
{
  const Babl *format = babl_format ("R'G'B'A float");
  gegl_operation_set_format (operation, "input",  format);
  gegl_operation_set_format (operation, "output", format);
}

static GeglRectangle
get_bounding_box (GeglOperation *operation)
{
  const GeglRectangle *src_rect =
    gegl_operation_source_get_bounding_box (operation, "input");
  GeglRectangle in_rect = src_rect ? *src_rect : (GeglRectangle){0, 0, 0, 0};
  GeglRectangle result  = in_rect;

  MeshCache *cache = get_mesh_cache (operation);
  if (!cache) return result;

  gint n_quads = cache->cols * cache->rows;
  gdouble mnx = cache->qmin_x[0], mxx = cache->qmax_x[0];
  gdouble mny = cache->qmin_y[0], mxy = cache->qmax_y[0];
  for (gint i = 1; i < n_quads; i++)
    {
      if (cache->qmin_x[i] < mnx) mnx = cache->qmin_x[i];
      if (cache->qmax_x[i] > mxx) mxx = cache->qmax_x[i];
      if (cache->qmin_y[i] < mny) mny = cache->qmin_y[i];
      if (cache->qmax_y[i] > mxy) mxy = cache->qmax_y[i];
    }

  mesh_cache_unref (cache);

  gint new_x  = MIN (in_rect.x, (gint) floor (mnx));
  gint new_y  = MIN (in_rect.y, (gint) floor (mny));
  gint new_x2 = MAX (in_rect.x + in_rect.width,  (gint) ceil (mxx));
  gint new_y2 = MAX (in_rect.y + in_rect.height, (gint) ceil (mxy));
  result.x = new_x;
  result.y = new_y;
  result.width  = new_x2 - new_x;
  result.height = new_y2 - new_y;
  return result;
}

/* ------------------------------------------------------------------
 * Tight source bounds. A render chunk (roi) usually covers only a small
 * part of a quad, but the old code asked for the quad's WHOLE source cell:
 * with a coarse mesh on a big image every chunk then read tens of MB.
 * Below, the (u,v) box of the part of a quad that lands inside the roi is
 * derived from (a) the exact clip of the four quad edges against the roi and
 * (b) samples of the roi boundary pushed through the inverse bilinear map,
 * plus a safety margin. Anything unusual (non-convex quad, solver trouble)
 * returns FALSE and the caller falls back to the whole cell.
 * ------------------------------------------------------------------ */

/* Same math (and root choice) as the pixel loop in process(). Returns 1 when
 * (px,py) lies in the quad ((u,v) set), 0 when outside, -1 on trouble. */
static int
mw_quad_inverse (const Vec2 q[4], double X, double Y, double *ou, double *ov)
{
  const double a1 = q[0].x, a2 = q[0].y;
  const double b1 = q[1].x - q[0].x, b2 = q[1].y - q[0].y;
  const double c1 = q[3].x - q[0].x, c2 = q[3].y - q[0].y;
  const double d1 = q[0].x - q[1].x + q[2].x - q[3].x;
  const double d2 = q[0].y - q[1].y + q[2].y - q[3].y;
  const double A  = d2 * c1 - c2 * d1;
  const double kBC = -c2 * b1 + b2 * c1;
  const double px = X - a1, py = Y - a2;
  const double B = py * d1 + kBC - d2 * px;
  const double C = py * b1 - b2 * px;
  double u, v;

  if (fabs (A) < 1e-9)
    v = (fabs (B) < 1e-9) ? 0.5 : -C / B;
  else
    {
      double disc = B * B - 4.0 * A * C;
      double sq, v1;
      if (disc < 0.0) return 0;
      sq = sqrt (disc);
      v1 = (-B + sq) * (0.5 / A);
      if (v1 >= -0.005 && v1 <= 1.005)
        v = v1;
      else
        {
          double v2 = (-B - sq) * (0.5 / A);
          if (v2 >= -0.005 && v2 <= 1.005) v = v2;
          else return 0;
        }
    }

  {
    double denom = b1 + d1 * v;
    if (fabs (denom) > 1e-7)
      u = (px - c1 * v) / denom;
    else
      {
        double dy_dn = b2 + d2 * v;
        if (fabs (dy_dn) <= 1e-7) return -1;
        u = (py - c2 * v) / dy_dn;
      }
  }

  if (!(u >= -0.002 && u <= 1.002 && v >= -0.002 && v <= 1.002))
    return 0;
  *ou = u; *ov = v;
  return 1;
}

static void
mw_uvbox_add (double u, double v, double *u0, double *u1, double *v0, double *v1,
              gboolean *any)
{
  u = CLAMP (u, 0.0, 1.0);
  v = CLAMP (v, 0.0, 1.0);
  if (!*any) { *u0 = *u1 = u; *v0 = *v1 = v; *any = TRUE; return; }
  if (u < *u0) *u0 = u;
  if (u > *u1) *u1 = u;
  if (v < *v0) *v0 = v;
  if (v > *v1) *v1 = v;
}

/* (u,v) bounding box of quad q (d00,d10,d11,d01) ∩ rect [rx0,rx1]x[ry0,ry1].
 * Returns TRUE with the box (before margin) – possibly empty-> *any FALSE. */
static gboolean
mw_quad_uv_bounds (const Vec2 q[4], double rx0, double ry0, double rx1, double ry1,
                   double *u0, double *u1, double *v0, double *v1, gboolean *any)
{
  /* corner (u,v) of vertices 0..3 = d00,d10,d11,d01 */
  static const double cu[4] = { 0.0, 1.0, 1.0, 0.0 };
  static const double cv[4] = { 0.0, 0.0, 1.0, 1.0 };
  int i, k, sgn = 0;

  *any = FALSE;
  *u0 = *u1 = *v0 = *v1 = 0.0;

  /* convexity: all turns must have the same sign (else: whole cell) */
  for (i = 0; i < 4; i++)
    {
      const Vec2 a = q[i], b = q[(i + 1) & 3], c = q[(i + 2) & 3];
      double cr = (b.x - a.x) * (c.y - b.y) - (b.y - a.y) * (c.x - b.x);
      int s = cr > 1e-9 ? 1 : (cr < -1e-9 ? -1 : 0);
      if (s == 0) return FALSE;
      if (sgn == 0) sgn = s;
      else if (s != sgn) return FALSE;
    }

  /* (a) exact clip of each quad edge against the rect (Liang-Barsky) */
  for (i = 0; i < 4; i++)
    {
      const Vec2 a = q[i], b = q[(i + 1) & 3];
      const double dx = b.x - a.x, dy = b.y - a.y;
      double t0 = 0.0, t1 = 1.0;
      const double p[4] = { -dx, dx, -dy, dy };
      const double r[4] = { a.x - rx0, rx1 - a.x, a.y - ry0, ry1 - a.y };
      gboolean ok = TRUE;

      for (k = 0; k < 4 && ok; k++)
        {
          if (fabs (p[k]) < 1e-12)
            { if (r[k] < 0.0) ok = FALSE; }
          else
            {
              double t = r[k] / p[k];
              if (p[k] < 0.0) { if (t > t1) ok = FALSE; else if (t > t0) t0 = t; }
              else            { if (t < t0) ok = FALSE; else if (t < t1) t1 = t; }
            }
        }
      if (ok)
        {
          int j = (i + 1) & 3;
          mw_uvbox_add (cu[i] + t0 * (cu[j] - cu[i]), cv[i] + t0 * (cv[j] - cv[i]),
                        u0, u1, v0, v1, any);
          mw_uvbox_add (cu[i] + t1 * (cu[j] - cu[i]), cv[i] + t1 * (cv[j] - cv[i]),
                        u0, u1, v0, v1, any);
        }
    }

  /* (b) rect boundary through the inverse map */
  {
    enum { N = 24 };
    for (i = 0; i <= N; i++)
      {
        const double t = (double) i / N;
        const double xs = rx0 + t * (rx1 - rx0);
        const double ys = ry0 + t * (ry1 - ry0);
        double px[4], py[4];
        px[0] = xs;  py[0] = ry0;
        px[1] = xs;  py[1] = ry1;
        px[2] = rx0; py[2] = ys;
        px[3] = rx1; py[3] = ys;
        for (k = 0; k < 4; k++)
          {
            double u, v;
            int st = mw_quad_inverse (q, px[k], py[k], &u, &v);
            if (st < 0) return FALSE;
            if (st > 0) mw_uvbox_add (u, v, u0, u1, v0, v1, any);
          }
      }
  }

  return TRUE;
}

static gboolean
compute_required_source (const MeshCache      *cache,
                         const GeglProperties *o,
                         const GeglRectangle  *roi,
                         const GeglRectangle  *src_rect,
                         GeglRectangle        *out_rect)
{
  const gint cols = cache->cols;
  const gint rows = cache->rows;
  gint orig_w = o->orig_width  > 0 ? o->orig_width  : src_rect->width;
  gint orig_h = o->orig_height > 0 ? o->orig_height : src_rect->height;
  gint rq_x2 = roi->x + roi->width;
  gint rq_y2 = roi->y + roi->height;

  gint min_x = G_MAXINT, min_y = G_MAXINT;
  gint max_x = G_MININT, max_y = G_MININT;
  gboolean any = FALSE;

  for (gint r = 0; r < rows; r++)
    for (gint cc = 0; cc < cols; cc++)
      {
        gint qi = r * cols + cc;
        /* +-2 px: process() also paints the pixel column/row just outside
           a quad (its scanline span is widened by 1 px). */
        if (cache->qmax_x[qi] < roi->x - 2) continue;
        if (cache->qmin_x[qi] >= rq_x2 + 2) continue;
        if (cache->qmax_y[qi] < roi->y - 2) continue;
        if (cache->qmin_y[qi] >= rq_y2 + 2) continue;

        const gdouble cx0 = mw_src_pos (cache->xs, cc,     cols, orig_w);
        const gdouble cx1 = mw_src_pos (cache->xs, cc + 1, cols, orig_w);
        const gdouble cy0 = mw_src_pos (cache->ys, r,      rows, orig_h);
        const gdouble cy1 = mw_src_pos (cache->ys, r + 1,  rows, orig_h);
        gdouble fx0 = cx0, fx1 = cx1, fy0 = cy0, fy1 = cy1;   /* whole cell */

        {
          /* narrow it to what the roi really needs */
          const Vec2 q[4] = {
            cache->grid[r       * (cols + 1) + cc],
            cache->grid[r       * (cols + 1) + cc + 1],
            cache->grid[(r + 1) * (cols + 1) + cc + 1],
            cache->grid[(r + 1) * (cols + 1) + cc] };
          double u0, u1, v0, v1;
          gboolean got;

          if (mw_quad_uv_bounds (q, roi->x - 2.0, roi->y - 2.0,
                                 rq_x2 + 2.0, rq_y2 + 2.0,
                                 &u0, &u1, &v0, &v1, &got))
            {
              if (!got)
                continue;                   /* quad does not touch the roi */
              {
                /* safety margin: 4 % of the cell (+ a few px) */
                const double mu = 0.04 + 4.0 / MAX (cx1 - cx0, 1.0);
                const double mv = 0.04 + 4.0 / MAX (cy1 - cy0, 1.0);
                u0 = MAX (0.0, u0 - mu); u1 = MIN (1.0, u1 + mu);
                v0 = MAX (0.0, v0 - mv); v1 = MIN (1.0, v1 + mv);
                fx0 = cx0 + u0 * (cx1 - cx0);  fx1 = cx0 + u1 * (cx1 - cx0);
                fy0 = cy0 + v0 * (cy1 - cy0);  fy1 = cy0 + v1 * (cy1 - cy0);
              }
            }
        }

        gint sx0 = o->pad_left + (gint) floor (fx0);
        gint sx1 = o->pad_left + (gint) ceil  (fx1);
        gint sy0 = o->pad_top  + (gint) floor (fy0);
        gint sy1 = o->pad_top  + (gint) ceil  (fy1);

        if (sx0 < min_x) min_x = sx0;
        if (sy0 < min_y) min_y = sy0;
        if (sx1 > max_x) max_x = sx1;
        if (sy1 > max_y) max_y = sy1;
        any = TRUE;
      }

  if (!any)
    return FALSE;

  GeglRectangle want;
  want.x = min_x - 2;
  want.y = min_y - 2;
  want.width  = (max_x - min_x) + 5;
  want.height = (max_y - min_y) + 5;

  return gegl_rectangle_intersect (out_rect, &want, src_rect);
}

static GeglRectangle
get_required_for_output (GeglOperation       *operation,
                          const gchar         *input_pad,
                          const GeglRectangle *roi)
{
  GeglProperties *o = GEGL_PROPERTIES (operation);
  const GeglRectangle *src_rect =
    gegl_operation_source_get_bounding_box (operation, "input");

  (void) input_pad;
  if (!src_rect) return *roi;

  MeshCache *cache = get_mesh_cache (operation);
  if (!cache) return *src_rect;

  GeglRectangle need;
  gboolean ok = compute_required_source (cache, o, roi, src_rect, &need);
  mesh_cache_unref (cache);

  if (!ok)
    return (GeglRectangle){0, 0, 0, 0};

  return need;
}

static inline void
mw_quad_scanline_span (const double qx[4], const double qy[4], double fy,
                       double *out_lo, double *out_hi, gboolean *out_any)
{
  static const int segs[6][2] = {
    {0, 1}, {1, 2}, {2, 3}, {3, 0}, {0, 2}, {1, 3}
  };
  double lo = 1e300, hi = -1e300;
  gboolean any = FALSE;

  for (int s = 0; s < 6; s++)
    {
      int ia = segs[s][0], ib = segs[s][1];
      double ya = qy[ia], yb = qy[ib];
      double xa = qx[ia], xb = qx[ib];
      double ylo = ya < yb ? ya : yb;
      double yhi = ya > yb ? ya : yb;

      if (fy < ylo - 1e-6 || fy > yhi + 1e-6)
        continue;

      if (fabs (yb - ya) < 1e-12)
        {
          lo = fmin (lo, fmin (xa, xb));
          hi = fmax (hi, fmax (xa, xb));
        }
      else
        {
          double t = (fy - ya) / (yb - ya);
          if (t < 0.0) t = 0.0;
          if (t > 1.0) t = 1.0;
          double xi = xa + t * (xb - xa);
          lo = fmin (lo, xi);
          hi = fmax (hi, xi);
        }
      any = TRUE;
    }

  *out_lo = lo;
  *out_hi = hi;
  *out_any = any;
}

static inline void
mw_sample_premul_f (const float *buf, const GeglRectangle *need,
                    double sx, double sy, float out[4])
{
  double fx = sx - 0.5;
  double fy = sy - 0.5;
  /* Inline floor (see mw_sample_argb32_fast). */
  int ix = (int) fx; if (fx < (double) ix) ix--;
  int iy = (int) fy; if (fy < (double) iy) iy--;
  double tx = fx - (double) ix;
  double ty = fy - (double) iy;
  const int rw = need->width, rh = need->height;
  int x0 = ix - need->x;
  int y0 = iy - need->y;
  int x1 = x0 + 1;
  int y1 = y0 + 1;

  if (x0 < 0) x0 = 0; else if (x0 >= rw) x0 = rw - 1;
  if (x1 < 0) x1 = 0; else if (x1 >= rw) x1 = rw - 1;
  if (y0 < 0) y0 = 0; else if (y0 >= rh) y0 = rh - 1;
  if (y1 < 0) y1 = 0; else if (y1 >= rh) y1 = rh - 1;

  const float *p00 = buf + ((size_t) y0 * rw + x0) * 4;
  const float *p10 = buf + ((size_t) y0 * rw + x1) * 4;
  const float *p01 = buf + ((size_t) y1 * rw + x0) * 4;
  const float *p11 = buf + ((size_t) y1 * rw + x1) * 4;

  double w00 = (1.0 - tx) * (1.0 - ty);
  double w10 = tx * (1.0 - ty);
  double w01 = (1.0 - tx) * ty;
  double w11 = tx * ty;

  double r = w00 * p00[0] + w10 * p10[0] + w01 * p01[0] + w11 * p11[0];
  double g = w00 * p00[1] + w10 * p10[1] + w01 * p01[1] + w11 * p11[1];
  double b = w00 * p00[2] + w10 * p10[2] + w01 * p01[2] + w11 * p11[2];
  double a = w00 * p00[3] + w10 * p10[3] + w01 * p01[3] + w11 * p11[3];

  if (a > 1e-6)
    {
      double inva = 1.0 / a;
      out[0] = (float) (r * inva);
      out[1] = (float) (g * inva);
      out[2] = (float) (b * inva);
      out[3] = (float) (a > 1.0 ? 1.0 : a);
    }
  else
    {
      out[0] = out[1] = out[2] = out[3] = 0.0f;
    }
}

/* NOTE: single-threaded on purpose. GEGL already parallelizes process() at
 * the tile level; more threads here would oversubscribe the cores. */
static gboolean
process (GeglOperation       *operation,
         GeglBuffer          *input,
         GeglBuffer          *output,
         const GeglRectangle *result,
         gint                 level)
{
  GeglProperties *o = GEGL_PROPERTIES (operation);
  const GeglRectangle *src_rect =
    gegl_operation_source_get_bounding_box (operation, "input");
  GeglRectangle in_extent = src_rect ? *src_rect : *result;

  (void) level;

  MeshCache *cache = get_mesh_cache (operation);
  if (!cache)
    {
      gegl_buffer_copy (input, result, GEGL_ABYSS_NONE, output, result);
      return TRUE;
    }

  const gsize stride = (gsize) result->width * 4;
  gfloat *out_buf = g_new0 (gfloat, stride * result->height);

  GeglRectangle need;
  if (!compute_required_source (cache, o, result, &in_extent, &need) ||
      need.width <= 0 || need.height <= 0)
    {
      gegl_buffer_set (output, result, 0, babl_format ("RGBA float"), out_buf,
                       GEGL_AUTO_ROWSTRIDE);
      g_free (out_buf);
      mesh_cache_unref (cache);
      return TRUE;
    }

  gfloat *in_buf = g_new (gfloat, (gsize) need.width * (gsize) need.height * 4);
  gegl_buffer_get (input, &need, 1.0, babl_format ("RaGaBaA float"), in_buf,
                   GEGL_AUTO_ROWSTRIDE, GEGL_ABYSS_NONE);

  const gint cols = cache->cols, rows = cache->rows;
  const gint rq_x2 = result->x + result->width;
  const gint rq_y2 = result->y + result->height;
  const gint orig_w = o->orig_width  > 0 ? o->orig_width  : in_extent.width;
  const gint orig_h = o->orig_height > 0 ? o->orig_height : in_extent.height;

  const gdouble cx_lo = MAX ((gdouble) in_extent.x + 0.5, (gdouble) o->pad_left + 0.5);
  const gdouble cx_hi = MIN ((gdouble) (in_extent.x + in_extent.width) - 0.5,
                             (gdouble) o->pad_left + (gdouble) orig_w - 0.5);
  const gdouble cy_lo = MAX ((gdouble) in_extent.y + 0.5, (gdouble) o->pad_top + 0.5);
  const gdouble cy_hi = MIN ((gdouble) (in_extent.y + in_extent.height) - 0.5,
                             (gdouble) o->pad_top + (gdouble) orig_h - 0.5);

  for (gint r = 0; r < rows; r++)
    for (gint cc = 0; cc < cols; cc++)
      {
        gint qi = r * cols + cc;
        gint min_x = MAX (result->x, (gint) floor (cache->qmin_x[qi]));
        gint max_x = MIN (rq_x2 - 1, (gint) ceil  (cache->qmax_x[qi]));
        gint min_y = MAX (result->y, (gint) floor (cache->qmin_y[qi]));
        gint max_y = MIN (rq_y2 - 1, (gint) ceil  (cache->qmax_y[qi]));
        if (min_x > max_x || min_y > max_y) continue;

        Vec2 d00 = cache->grid[r       * (cols + 1) + cc];
        Vec2 d10 = cache->grid[r       * (cols + 1) + (cc + 1)];
        Vec2 d11 = cache->grid[(r + 1) * (cols + 1) + (cc + 1)];
        Vec2 d01 = cache->grid[(r + 1) * (cols + 1) + cc];

        const double qx[4] = { d00.x, d10.x, d11.x, d01.x };
        const double qy[4] = { d00.y, d10.y, d11.y, d01.y };

        const gdouble a1 = d00.x;
        const gdouble b1 = d10.x - d00.x;
        const gdouble c1 = d01.x - d00.x;
        const gdouble d1 = d00.x - d10.x + d11.x - d01.x;
        const gdouble a2 = d00.y;
        const gdouble b2 = d10.y - d00.y;
        const gdouble c2 = d01.y - d00.y;
        const gdouble d2 = d00.y - d10.y + d11.y - d01.y;

        const gdouble A     = d2 * c1 - c2 * d1;
        const gboolean az   = fabs (A) < 1e-9;
        const gdouble fourA = 4.0 * A;
        const gdouble inv2A = az ? 0.0 : (0.5 / A);
        const gdouble kBC   = -c2 * b1 + b2 * c1;

        /* Per-cell source rectangle (non-uniform when Split Warp is used). */
        const gdouble cell_sx0 = mw_src_pos (cache->xs, cc,     cols, orig_w);
        const gdouble cell_sx1 = mw_src_pos (cache->xs, cc + 1, cols, orig_w);
        const gdouble cell_sy0 = mw_src_pos (cache->ys, r,      rows, orig_h);
        const gdouble cell_sy1 = mw_src_pos (cache->ys, r + 1,  rows, orig_h);
        const gdouble src_x_base  = o->pad_left + cell_sx0;
        const gdouble src_y_base  = o->pad_top  + cell_sy0;
        const gdouble src_x_scale = cell_sx1 - cell_sx0;
        const gdouble src_y_scale = cell_sy1 - cell_sy0;

        for (gint y = min_y; y <= max_y; y++)
          {
            const gdouble fy = (gdouble) y + 0.5;
            double lo, hi;
            gboolean any;

            mw_quad_scanline_span (qx, qy, fy, &lo, &hi, &any);
            if (!any) continue;

            gint xstart = MAX (min_x, (gint) floor (lo - 1.0));
            gint xend   = MIN (max_x, (gint) ceil  (hi + 1.0));
            if (xstart > xend) continue;

            const gdouble py = fy - a2;
            const gdouble By = py * d1 + kBC;
            const gdouble Cy = py * b1;
            const gsize row_off = (gsize)(y - result->y) * stride;

            gdouble px = ((gdouble) xstart + 0.5) - a1;
            gdouble B  = By - d2 * px;
            gdouble C  = Cy - b2 * px;

            for (gint x = xstart; x <= xend; x++, px += 1.0, B -= d2, C -= b2)
              {
                gdouble v;
                if (az)
                  {
                    v = (fabs (B) < 1e-9) ? 0.5 : -C / B;
                  }
                else
                  {
                    gdouble disc = B * B - fourA * C;
                    if (disc < 0.0) continue;
                    gdouble sq = sqrt (disc);
                    gdouble v1 = (-B + sq) * inv2A;
                    if (v1 >= -0.005 && v1 <= 1.005)
                      v = v1;
                    else
                      {
                        gdouble v2 = (-B - sq) * inv2A;
                        if (v2 >= -0.005 && v2 <= 1.005) v = v2;
                        else continue;
                      }
                  }

                gdouble denom = b1 + d1 * v;
                gdouble u;
                if (fabs (denom) > 1e-7)
                  u = (px - c1 * v) / denom;
                else
                  {
                    gdouble dy_dn = b2 + d2 * v;
                    if (fabs (dy_dn) <= 1e-7) continue;
                    u = (py - c2 * v) / dy_dn;
                  }

                if (u < -0.002 || u > 1.002 || v < -0.002 || v > 1.002)
                  continue;

                u = CLAMP (u, 0.0, 1.0);
                v = CLAMP (v, 0.0, 1.0);

                gdouble sx = src_x_base + u * src_x_scale;
                gdouble sy = src_y_base + v * src_y_scale;
                if (cx_hi > cx_lo) sx = CLAMP (sx, cx_lo, cx_hi);
                if (cy_hi > cy_lo) sy = CLAMP (sy, cy_lo, cy_hi);

                gfloat pixel[4];
                mw_sample_premul_f (in_buf, &need, sx, sy, pixel);
                if (!(pixel[3] > 0.0f)) continue;

                const gsize di = row_off + (gsize)(x - result->x) * 4;
                if (pixel[3] < out_buf[di + 3]) continue;

                out_buf[di + 0] = pixel[0];
                out_buf[di + 1] = pixel[1];
                out_buf[di + 2] = pixel[2];
                out_buf[di + 3] = pixel[3];
              }
          }
      }

  gegl_buffer_set (output, result, 0, babl_format ("RGBA float"), out_buf,
                   GEGL_AUTO_ROWSTRIDE);
  g_free (in_buf);
  g_free (out_buf);
  mesh_cache_unref (cache);
  return TRUE;
}

static void
gegl_op_class_init (GeglOpClass *klass)
{
  GeglOperationClass       *operation_class = GEGL_OPERATION_CLASS (klass);
  GeglOperationFilterClass *filter_class    = GEGL_OPERATION_FILTER_CLASS (klass);

  operation_class->prepare                 = prepare;
  operation_class->get_bounding_box        = get_bounding_box;
  operation_class->get_required_for_output = get_required_for_output;
  filter_class->process                    = process;

  gegl_operation_class_set_keys (operation_class,
    "name",        "custom:mesh-warp",
    "title",       "Mesh Warp",
    "categories",  "distort",
    "description", "Arbitrary mesh-grid backward warp (non-uniform source lines, puppet-pin passthrough).",
    NULL);
}

/* ------------------------------------------------------------------
 * Multithreading without OpenMP: run fn (ctx, i) for every i in [0, n).
 * Windows uses the system thread pool; elsewhere helper threads are started
 * and joined inside the call, so none of them outlives it.  The caller works
 * too, so a thread that cannot be started is not an error.
 * ------------------------------------------------------------------ */
typedef void (*MwTaskFn) (const void *ctx, int i);

#define Mw_MAX_HELPERS 63

typedef struct
{
  MwTaskFn     fn;
  const void   *ctx;
  int           n;
  volatile gint next;
} MwJob;

static void
mw_job_run (MwJob *job)
{
  for (;;)
    {
      int i = g_atomic_int_add (&job->next, 1);
      if (i >= job->n)
        return;
      job->fn (job->ctx, i);
    }
}

#ifdef _WIN32
static VOID CALLBACK
mw_job_work (PTP_CALLBACK_INSTANCE instance, PVOID data, PTP_WORK work)
{
  (void) instance;
  (void) work;
  mw_job_run (data);
}
#else
static void *
mw_job_thread (void *data)
{
  mw_job_run (data);
  return NULL;
}
#endif

/* max_threads <= 0: one thread per CPU. */
static void
mw_parallel_for (int n, int max_threads, MwTaskFn fn, const void *ctx)
{
  MwJob job = { fn, ctx, n, 0 };
  int helpers = (max_threads > 0 ? max_threads : (int) g_get_num_processors ()) - 1;

  if (helpers > n - 1)
    helpers = n - 1;
  if (helpers > Mw_MAX_HELPERS)
    helpers = Mw_MAX_HELPERS;

#ifdef _WIN32
  PTP_WORK work = helpers > 0 ? CreateThreadpoolWork (mw_job_work, &job, NULL)
                              : NULL;
  if (work)
    for (int i = 0; i < helpers; i++)
      SubmitThreadpoolWork (work);
  mw_job_run (&job);
  if (work)
    {
      WaitForThreadpoolWorkCallbacks (work, FALSE);
      CloseThreadpoolWork (work);
    }
#else
  pthread_t thread[Mw_MAX_HELPERS];
  int started = 0;

  while (started < helpers &&
         pthread_create (&thread[started], NULL, mw_job_thread, &job) == 0)
    started++;
  mw_job_run (&job);
  for (int i = 0; i < started; i++)
    pthread_join (thread[i], NULL);
#endif
}

/* Below this much work the loops stay on the calling thread. */
#define MW_MIN_WORK 4096

/* ==================================================================
 * ctypes-callable utility functions (compiled once; exported).
 * ================================================================== */

#define MW_MIN(a,b)      ((a) < (b) ? (a) : (b))
#define MW_MAX(a,b)      ((a) > (b) ? (a) : (b))
#define MW_CLAMP(x,l,h)  ((x) < (l) ? (l) : ((x) > (h) ? (h) : (x)))

typedef struct
{
  double qx[4], qy[4];
  double a1w, a2w, b1, c1, d1, b2, c2, d2;
  double A, fourA, inv2A, kBC;
  int    a_0;
  double s00x, s00y, s10x, s10y, s01x, s01y, s11x, s11y;
  int    src_is_rect;
  int    bx0, bx1, by0, by1;
} MwPrepQuad;

static inline uint32_t
mw_sample_argb32_fast (const uint32_t *src, int src_w, int src_h,
                       double fx, double fy)
{
  /* Inline floor: truncation already matches for v >= 0; adjust negatives
   * so results are identical to libm floor() down to e.g. -0.5. */
  int ix0 = (int) fx; if (fx < (double) ix0) ix0--;
  int iy0 = (int) fy; if (fy < (double) iy0) iy0--;
  int tx  = (int) ((fx - (double) ix0) * 256.0 + 0.5);
  int ty  = (int) ((fy - (double) iy0) * 256.0 + 0.5);

  if (tx < 0) tx = 0; else if (tx > 256) tx = 256;
  if (ty < 0) ty = 0; else if (ty > 256) ty = 256;

  int cx0 = MW_CLAMP (ix0,     0, src_w - 1);
  int cx1 = MW_CLAMP (ix0 + 1, 0, src_w - 1);
  int cy0 = MW_CLAMP (iy0,     0, src_h - 1);
  int cy1 = MW_CLAMP (iy0 + 1, 0, src_h - 1);

  uint32_t p00 = src[(size_t) cy0 * (size_t) src_w + (size_t) cx0];
  uint32_t p10 = src[(size_t) cy0 * (size_t) src_w + (size_t) cx1];
  uint32_t p01 = src[(size_t) cy1 * (size_t) src_w + (size_t) cx0];
  uint32_t p11 = src[(size_t) cy1 * (size_t) src_w + (size_t) cx1];

  uint32_t w00 = (uint32_t) (((256 - tx) * (256 - ty)) >> 8);
  uint32_t w10 = (uint32_t) ((tx * (256 - ty)) >> 8);
  uint32_t w01 = (uint32_t) (((256 - tx) * ty) >> 8);
  int      w11_i = 256 - (int) w00 - (int) w10 - (int) w01;
  uint32_t w11 = (uint32_t) (w11_i > 0 ? w11_i : 0);

  uint32_t a = ((p00 >> 24) * w00 + (p10 >> 24) * w10 +
                (p01 >> 24) * w01 + (p11 >> 24) * w11) >> 8;
  uint32_t r = (((p00 >> 16) & 255u) * w00 + ((p10 >> 16) & 255u) * w10 +
                ((p01 >> 16) & 255u) * w01 + ((p11 >> 16) & 255u) * w11) >> 8;
  uint32_t g = (((p00 >>  8) & 255u) * w00 + ((p10 >>  8) & 255u) * w10 +
                ((p01 >>  8) & 255u) * w01 + ((p11 >>  8) & 255u) * w11) >> 8;
  uint32_t b = ((p00 & 255u) * w00 + (p10 & 255u) * w10 +
                (p01 & 255u) * w01 + (p11 & 255u) * w11) >> 8;

  if (a > 255u) a = 255u;
  if (r > 255u) r = 255u;
  if (g > 255u) g = 255u;
  if (b > 255u) b = 255u;

  return (a << 24) | (r << 16) | (g << 8) | b;
}

static inline void
mw_blend_over (uint32_t *dp, uint32_t src)
{
  uint32_t sa = src >> 24;
  if (sa == 0u) return;

  uint32_t dst = *dp;
  if (sa == 255u || dst == 0u)
    {
      *dp = src;
      return;
    }

  uint32_t inv = 255u - sa;
  uint32_t oa  = sa + (((dst >> 24) * inv + 127u) / 255u);
  uint32_t cr  = ((src >> 16) & 255u) + ((((dst >> 16) & 255u) * inv + 127u) / 255u);
  uint32_t cg  = ((src >>  8) & 255u) + ((((dst >>  8) & 255u) * inv + 127u) / 255u);
  uint32_t cb  = (src & 255u) + (((dst & 255u) * inv + 127u) / 255u);

  if (oa > 255u) oa = 255u;
  if (cr > 255u) cr = 255u;
  if (cg > 255u) cg = 255u;
  if (cb > 255u) cb = 255u;

  *dp = (oa << 24) | (cr << 16) | (cg << 8) | cb;
}

/* Scratch buffers reused across calls (main-thread only): grow-only, so
 * steady-state frames allocate nothing here. */
static MwPrepQuad *s_quads    = NULL;
static size_t      s_quads_cap = 0;   /* count of MwPrepQuad  */
static uint32_t   *s_ck_rows  = NULL;
static size_t      s_ck_rows_cap = 0; /* uint32 elements     */
static uint32_t   *s_wbuf     = NULL;
static size_t      s_wbuf_cap = 0;    /* uint32 elements     */

/* Reference overlay layer (unwarped background/foreground) composited in
 * base-layer world coordinates. ``sx``/``sy`` map world units to surface
 * pixels: the layer's world bbox is (ox, oy)-(ox + w/sx, oy + h/sy). */
typedef struct {
  const uint32_t *src;
  int             w, h;
  double          ox, oy;   /* offset trong toạ độ base-layer */
  double          sx, sy;   /* scale từ world sang surface src */
} MwRefLayer;

/* Composite rows [y0, y1) of `ref` into dst with source-over blending.
 * Screen-space bbox is clamped to the band; world coordinates are mapped
 * with the same (pan, zoom) convention as the warp loop. */
static void
mw_composite_ref_band (uint32_t        *dst, int dst_w,
                       int y0, int y1,
                       const MwRefLayer *ref,
                       double zoom, double pan_x, double pan_y,
                       double inv_zoom)
{
  if (!ref || !ref->src || ref->w <= 0 || ref->h <= 0 ||
      !(zoom > 0.0) || !(ref->sx > 0.0) || !(ref->sy > 0.0))
    return;

  const double rw = (double) ref->w / ref->sx;   /* world width  */
  const double rh = (double) ref->h / ref->sy;   /* world height */

  int rx0 = (int) floor ((ref->ox * zoom + pan_x) - 1.0);
  if (rx0 < 0) rx0 = 0;
  int rx1 = (int) ceil ((ref->ox + rw) * zoom + pan_x);
  if (rx1 > dst_w) rx1 = dst_w;
  int ry0 = (int) floor ((ref->oy * zoom + pan_y) - 1.0);
  if (ry0 < y0) ry0 = y0;
  int ry1 = (int) ceil ((ref->oy + rh) * zoom + pan_y);
  if (ry1 > y1) ry1 = y1;
  if (rx0 >= rx1 || ry0 >= ry1) return;

  const double wx_step = inv_zoom;
  const double fx_step = wx_step * ref->sx;

  for (int yy = ry0; yy < ry1; yy++)
    {
      const double wy = ((double) yy + 0.5 - pan_y) * inv_zoom;
      if (wy < ref->oy || wy >= ref->oy + rh) continue;
      const double fy = (wy - ref->oy) * ref->sy - 0.5;
      uint32_t *drow = dst + (size_t) yy * (size_t) dst_w;

      double fx = (((double) rx0 + 0.5 - pan_x) * inv_zoom - ref->ox) * ref->sx - 0.5;
      for (int xx = rx0; xx < rx1; xx++, fx += fx_step)
        {
          const double wx = ((double) xx + 0.5 - pan_x) * inv_zoom;
          if (wx < ref->ox || wx >= ref->ox + rw) continue;
          uint32_t col = mw_sample_argb32_fast (ref->src, ref->w, ref->h, fx, fy);
          if (col >> 24)
            mw_blend_over (&drow[xx], col);
        }
    }
}

typedef struct
{
  int band_h;
  int dst_h;
  int dst_w;
  uint32_t * dst;
  int draw_bg;
  double zoom;
  double ck_step;
  const uint32_t * ck_rows;
  int ck_w;
  int cx0;
  int cx1;
  int cy0;
  int cy1;
  uint32_t bg_win;
  double pan_x;
  double pan_y;
  const MwRefLayer * below;
  const MwRefLayer * above;
  double inv_zoom;
  int vx0;
  int vx1;
  int vy0;
  int vy1;
  int n_vis;
  const MwPrepQuad * quads;
  const uint32_t * src;
  int src_w;
  int src_h;
  double src_scale_x;
  double src_scale_y;
  double src_off_x;
  double src_off_y;
} MwRenderJob;

static void
mw_render_band (const void *ctx, int task)
{
  const MwRenderJob *job = ctx;
  int band_h = job->band_h;
  int dst_h = job->dst_h;
  int dst_w = job->dst_w;
  uint32_t * dst = job->dst;
  int draw_bg = job->draw_bg;
  double zoom = job->zoom;
  double ck_step = job->ck_step;
  const uint32_t * ck_rows = job->ck_rows;
  int ck_w = job->ck_w;
  int cx0 = job->cx0;
  int cx1 = job->cx1;
  int cy0 = job->cy0;
  int cy1 = job->cy1;
  uint32_t bg_win = job->bg_win;
  double pan_x = job->pan_x;
  double pan_y = job->pan_y;
  const MwRefLayer * below = job->below;
  const MwRefLayer * above = job->above;
  double inv_zoom = job->inv_zoom;
  int vx0 = job->vx0;
  int vx1 = job->vx1;
  int vy0 = job->vy0;
  int vy1 = job->vy1;
  int n_vis = job->n_vis;
  const MwPrepQuad * quads = job->quads;
  const uint32_t * src = job->src;
  int src_w = job->src_w;
  int src_h = job->src_h;
  double src_scale_x = job->src_scale_x;
  double src_scale_y = job->src_scale_y;
  double src_off_x = job->src_off_x;
  double src_off_y = job->src_off_y;
  const int b = task;

      int y0 = b * band_h;
      int y1 = y0 + band_h;
      if (y1 > dst_h) y1 = dst_h;
      if (y0 >= y1) return;

      const int bh = y1 - y0;
      uint32_t *wbuf = NULL;
      int own_wbuf = 0;
      /* Restrict scratch traffic to the visible-quad bounding box. */
      int cy_lo = y0, cy_hi = y1;

      if (draw_bg)
        {
          double ck_inv_zstep = 1.0 / (zoom * ck_step);
          for (int yy = y0; yy < y1; yy++)
            {
              uint32_t *row32 = dst + (size_t) yy * (size_t) dst_w;
              if (ck_rows && yy >= cy0 && yy < cy1)
                {
                  int rck = (int) floor (((double) yy + 0.5 - pan_y) * ck_inv_zstep);
                  for (int xx = 0; xx < cx0; xx++)
                    row32[xx] = bg_win;
                  memcpy (row32 + cx0,
                          ck_rows + (size_t) (rck & 1) * (size_t) ck_w,
                          (size_t) ck_w * sizeof (uint32_t));
                  for (int xx = cx1; xx < dst_w; xx++)
                    row32[xx] = bg_win;
                }
              else
                {
                  for (int xx = 0; xx < dst_w; xx++)
                    row32[xx] = bg_win;
                }
            }
          if (below && below->src)
            mw_composite_ref_band (dst, dst_w, y0, y1, below,
                                   zoom, pan_x, pan_y, inv_zoom);

          cy_lo = MW_MAX (y0, vy0);
          cy_hi = MW_MIN (y1, vy1 + 1);
          if (cy_lo < cy_hi)
            {
              /* Anchor at y0: quad writes index rows as (sy - y0), and
               * the composite/memset below address rows via absolute yy. */
              wbuf = s_wbuf + (size_t) y0 * (size_t) dst_w;
              size_t clear = (size_t) (vx1 - vx0 + 1) * sizeof (uint32_t);
              for (int yy = cy_lo; yy < cy_hi; yy++)
                memset (s_wbuf + (size_t) yy * (size_t) dst_w + vx0,
                        0, clear);
              own_wbuf = 1;
            }
        }
      else
        {
          wbuf = dst + (size_t) y0 * (size_t) dst_w;
          memset (wbuf, 0, (size_t) bh * (size_t) dst_w * sizeof (uint32_t));
        }

      for (int qi = 0; qi < n_vis; qi++)
        {
          const MwPrepQuad *q = &quads[qi];
          int sy0 = MW_MAX (q->by0, y0);
          int sy1 = MW_MIN (q->by1, y1 - 1);
          if (sy0 > sy1) continue;

          const double d2_step = q->d2 * inv_zoom;
          const double b2_step = q->b2 * inv_zoom;

          for (int sy = sy0; sy <= sy1; sy++)
            {
              const double fsy = (double) sy + 0.5;
              double lo, hi;
              gboolean any;

              mw_quad_scanline_span (q->qx, q->qy, fsy, &lo, &hi, &any);
              if (!any) continue;

              int xstart = MW_MAX (q->bx0, (int) floor (lo - 1.0));
              int xend   = MW_MIN (q->bx1, (int) ceil  (hi + 1.0));
              if (xstart > xend) continue;

              const double wy = (fsy - pan_y) * inv_zoom;
              const double py = wy - q->a2w;
              const double By = py * q->d1 + q->kBC;
              const double Cy = py * q->b1;

              double wx = ((double) xstart + 0.5 - pan_x) * inv_zoom;
              double px = wx - q->a1w;
              double B  = By - q->d2 * px;
              double C  = Cy - q->b2 * px;
              uint32_t *wrow = wbuf ? (wbuf + (size_t) (sy - y0) * (size_t) dst_w)
                                    : (dst  + (size_t) sy * (size_t) dst_w);

              for (int sx = xstart; sx <= xend; sx++, px += inv_zoom, B -= d2_step, C -= b2_step)
                {
                  double v;
                  if (q->a_0)
                    {
                      v = (fabs (B) < 1e-9) ? 0.5 : -C / B;
                    }
                  else
                    {
                      double disc = B * B - q->fourA * C;
                      if (disc < 0.0) continue;
                      double sq = sqrt (disc);
                      double v1 = (-B + sq) * q->inv2A;
                      if (v1 >= -0.002 && v1 <= 1.002)
                        v = v1;
                      else
                        {
                          double v2 = (-B - sq) * q->inv2A;
                          if (v2 >= -0.002 && v2 <= 1.002) v = v2;
                          else continue;
                        }
                    }

                  double denom = q->b1 + q->d1 * v;
                  double u;
                  if (fabs (denom) > 1e-7)
                    u = (px - q->c1 * v) / denom;
                  else
                    {
                      double dy_dn = q->b2 + q->d2 * v;
                      if (fabs (dy_dn) <= 1e-7) continue;
                      u = (py - q->c2 * v) / dy_dn;
                    }

                  if (u < -0.002 || u > 1.002 || v < -0.002 || v > 1.002)
                    continue;

                  u = MW_CLAMP (u, 0.0, 1.0);
                  v = MW_CLAMP (v, 0.0, 1.0);

                  double ix_w, iy_w;
                  if (q->src_is_rect)
                    {
                      /* Uniform rectangular source cell: the bilinear
                       * map collapses to two independent lerp axes. */
                      ix_w = q->s00x + u * (q->s10x - q->s00x);
                      iy_w = q->s00y + v * (q->s01y - q->s00y);
                    }
                  else
                    {
                      const double su = 1.0 - u, sv = 1.0 - v;
                      const double w00 = su * sv, w10 = u * sv,
                                   w01 = su * v, w11 = u * v;
                      ix_w = w00 * q->s00x + w10 * q->s10x +
                              w01 * q->s01x + w11 * q->s11x;
                      iy_w = w00 * q->s00y + w10 * q->s10y +
                              w01 * q->s01y + w11 * q->s11y;
                    }

                  const double fx = ix_w * src_scale_x + src_off_x - 0.5;
                  const double fy = iy_w * src_scale_y + src_off_y - 0.5;

                  uint32_t col = mw_sample_argb32_fast (src, src_w, src_h, fx, fy);
                  uint32_t sa = col >> 24;
                  if (sa)
                    {
                      if (wbuf)
                        {
                          if (sa >= (wrow[sx] >> 24))
                            wrow[sx] = col;
                        }
                      else
                        {
                          mw_blend_over (&wrow[sx], col);
                        }
                    }
                }
            }
        }

      if (own_wbuf)
        {
          for (int yy = cy_lo; yy < cy_hi; yy++)
            {
              uint32_t *drow = dst + (size_t) yy * (size_t) dst_w;
              const uint32_t *wrow = s_wbuf + (size_t) yy * (size_t) dst_w;
              for (int xx = vx0; xx <= vx1; xx++)
                {
                  uint32_t col = wrow[xx];
                  if (col >> 24)
                    mw_blend_over (&drow[xx], col);
                }
            }
        }

      if (above && above->src)
        mw_composite_ref_band (dst, dst_w, y0, y1, above,
                               zoom, pan_x, pan_y, inv_zoom);
}

static void
mw_render_impl (uint32_t       *dst, int dst_w, int dst_h,
                const uint32_t *src, int src_w, int src_h,
                const double   *dst_grid,
                const double   *src_grid,
                int cols, int rows,
                double pad_left, double pad_top,
                double src_scale_x, double src_scale_y,
                double zoom, double pan_x, double pan_y,
                int draw_bg, int canvas_w, int canvas_h, int show_checker,
                const MwRefLayer *below, const MwRefLayer *above)
{
  if (!dst || !src || !dst_grid || !src_grid ||
      dst_w <= 0 || dst_h <= 0 || src_w <= 0 || src_h <= 0 ||
      cols < 1 || rows < 1 || !(zoom > 0.0))
    return;

  const double inv_zoom  = 1.0 / zoom;
  const double src_off_x = pad_left * src_scale_x;
  const double src_off_y = pad_top  * src_scale_y;
  const int    n_quads   = cols * rows;

  if (s_quads_cap < (size_t) n_quads)
    {
      free (s_quads);
      s_quads = (MwPrepQuad *) malloc ((size_t) n_quads * sizeof (MwPrepQuad));
      s_quads_cap = s_quads ? (size_t) n_quads : 0;
    }
  if (!s_quads) return;
  MwPrepQuad *quads = s_quads;

  int n_vis = 0;
  int vx0 = 0, vx1 = 0, vy0 = 0, vy1 = 0;  /* bbox of visible quads */
  for (int qi = 0; qi < n_quads; qi++)
    {
      const int r  = qi / cols;
      const int cc = qi % cols;
      const int v00 =  r      * (cols + 1) + cc;
      const int v10 =  r      * (cols + 1) + cc + 1;
      const int v01 = (r + 1) * (cols + 1) + cc;
      const int v11 = (r + 1) * (cols + 1) + cc + 1;

      const double a1w  = pad_left + dst_grid[v00 * 2];
      const double a2w  = pad_top  + dst_grid[v00 * 2 + 1];
      const double dx10 = pad_left + dst_grid[v10 * 2];
      const double dy10 = pad_top  + dst_grid[v10 * 2 + 1];
      const double dx01 = pad_left + dst_grid[v01 * 2];
      const double dy01 = pad_top  + dst_grid[v01 * 2 + 1];
      const double dx11 = pad_left + dst_grid[v11 * 2];
      const double dy11 = pad_top  + dst_grid[v11 * 2 + 1];

      const double wminx = MW_MIN (MW_MIN (a1w, dx10), MW_MIN (dx01, dx11));
      const double wmaxx = MW_MAX (MW_MAX (a1w, dx10), MW_MAX (dx01, dx11));
      const double wminy = MW_MIN (MW_MIN (a2w, dy10), MW_MIN (dy01, dy11));
      const double wmaxy = MW_MAX (MW_MAX (a2w, dy10), MW_MAX (dy01, dy11));

      int bx0 = MW_MAX (0,         (int) floor (pan_x + zoom * wminx - 1.0));
      int bx1 = MW_MIN (dst_w - 1, (int) ceil  (pan_x + zoom * wmaxx + 1.0));
      int by0 = MW_MAX (0,         (int) floor (pan_y + zoom * wminy - 1.0));
      int by1 = MW_MIN (dst_h - 1, (int) ceil  (pan_y + zoom * wmaxy + 1.0));
      if (bx0 > bx1 || by0 > by1) continue;

      MwPrepQuad *q = &quads[n_vis++];
      q->qx[0] = pan_x + zoom * a1w;   q->qy[0] = pan_y + zoom * a2w;
      q->qx[1] = pan_x + zoom * dx10;  q->qy[1] = pan_y + zoom * dy10;
      q->qx[2] = pan_x + zoom * dx11;  q->qy[2] = pan_y + zoom * dy11;
      q->qx[3] = pan_x + zoom * dx01;  q->qy[3] = pan_y + zoom * dy01;

      q->a1w = a1w;
      q->a2w = a2w;
      q->b1  = dx10 - a1w;
      q->c1  = dx01 - a1w;
      q->d1  = a1w - dx10 + dx11 - dx01;
      q->b2  = dy10 - a2w;
      q->c2  = dy01 - a2w;
      q->d2  = a2w - dy10 + dy11 - dy01;

      q->A     = q->d2 * q->c1 - q->c2 * q->d1;
      q->a_0   = fabs (q->A) < 1e-9;
      q->fourA = 4.0 * q->A;
      q->inv2A = q->a_0 ? 0.0 : (0.5 / q->A);
      q->kBC   = -q->c2 * q->b1 + q->b2 * q->c1;

      q->s00x = src_grid[v00 * 2]; q->s00y = src_grid[v00 * 2 + 1];
      q->s10x = src_grid[v10 * 2]; q->s10y = src_grid[v10 * 2 + 1];
      q->s01x = src_grid[v01 * 2]; q->s01y = src_grid[v01 * 2 + 1];
      q->s11x = src_grid[v11 * 2]; q->s11y = src_grid[v11 * 2 + 1];

      /* Rectangular source cell (e.g. uniform mesh): the bilinear map
       * collapses to two independent lerp axes. */
      q->src_is_rect = (fabs (q->s00x - q->s01x) < 1e-12 &&
                        fabs (q->s10x - q->s11x) < 1e-12 &&
                        fabs (q->s00y - q->s10y) < 1e-12 &&
                        fabs (q->s01y - q->s11y) < 1e-12);

      /* Accumulate the visible-quad bounding box for the composite pass. */
      if (n_vis == 1)   /* first accepted quad (n_vis already incremented) */
        {
          vx0 = bx0; vx1 = bx1;
          vy0 = by0; vy1 = by1;
        }
      else
        {
          if (bx0 < vx0) vx0 = bx0;
          if (bx1 > vx1) vx1 = bx1;
          if (by0 < vy0) vy0 = by0;
          if (by1 > vy1) vy1 = by1;
        }

      q->bx0 = bx0; q->bx1 = bx1;
      q->by0 = by0; q->by1 = by1;
    }

  uint32_t *ck_rows = NULL;
  int cx0 = 0, cx1 = 0, cy0 = 0, cy1 = 0, ck_w = 0;
  double ck_step = 16.0;
  const uint32_t bg_win = 0xFF212124u;
  const uint32_t ck_a   = 0xFFD9D9D9u;
  const uint32_t ck_b   = 0xFFA6A6A6u;

  if (draw_bg && show_checker)
    {
      cx0 = (int) floor (pan_x);
      cx1 = (int) ceil  ((double) canvas_w * zoom + pan_x);
      cy0 = (int) floor (pan_y);
      cy1 = (int) ceil  ((double) canvas_h * zoom + pan_y);
      if (cx0 < 0) cx0 = 0;
      if (cx1 > dst_w) cx1 = dst_w;
      if (cy0 < 0) cy0 = 0;
      if (cy1 > dst_h) cy1 = dst_h;

      while (ck_step * zoom < 5.0)
        ck_step *= 2.0;

      ck_w = cx1 - cx0;
      if (ck_w > 0 && cy0 < cy1)
        {
          if (s_ck_rows_cap < (size_t) ck_w * 2u)
            {
              free (s_ck_rows);
              s_ck_rows = (uint32_t *) malloc ((size_t) ck_w * 2u * sizeof (uint32_t));
              s_ck_rows_cap = s_ck_rows ? (size_t) ck_w * 2u : 0;
            }
          ck_rows = s_ck_rows;
          if (ck_rows)
            {
              double du = 1.0 / (zoom * ck_step);
              double u  = (((double) cx0 + 0.5 - pan_x) / zoom) / ck_step;
              for (int xx = 0; xx < ck_w; xx++, u += du)
                {
                  int cck = (int) floor (u);
                  ck_rows[xx]        = (cck & 1) ? ck_b : ck_a;
                  ck_rows[ck_w + xx] = (cck & 1) ? ck_a : ck_b;
                }
            }
        }
    }

  /* One shared scanline-composite buffer for all bands; each band only
   * touches its own [y0, y1) slice, so no locking is needed. */
  if (draw_bg != 0 && n_vis > 0)
    {
      size_t need = (size_t) dst_w * (size_t) dst_h;
      if (s_wbuf_cap < need)
        {
          free (s_wbuf);
          s_wbuf = (uint32_t *) calloc (need, sizeof (uint32_t));
          s_wbuf_cap = s_wbuf ? need : 0;
        }
      if (!s_wbuf) return;
    }

  int nbands = 1;
  nbands = (int) g_get_num_processors ();
  if (nbands < 1) nbands = 1;
  if (nbands > 16) nbands = 16;
  if (nbands * 16 > dst_h)
    nbands = (dst_h + 15) / 16;
  if (nbands < 1) nbands = 1;
  int band_h = (dst_h + nbands - 1) / nbands;
  if (band_h < 1) band_h = 1;

{
    const MwRenderJob job = { band_h, dst_h, dst_w, dst, draw_bg, zoom, ck_step, ck_rows, ck_w, cx0, cx1, cy0, cy1, bg_win, pan_x, pan_y, below, above, inv_zoom, vx0, vx1, vy0, vy1, n_vis, quads, src, src_w, src_h, src_scale_x, src_scale_y, src_off_x, src_off_y };
    mw_parallel_for (nbands, 0, mw_render_band, &job);
  }
}

/* Backward warp into ARGB32 buffer sized to the on-screen widget. */
MW_EXPORT void
mesh_preview_render (uint32_t       *dst, int dst_w, int dst_h,
                     const uint32_t *src, int src_w, int src_h,
                     const double   *dst_grid,
                     const double   *src_grid,
                     int cols, int rows,
                     double pad_left, double pad_top,
                     double src_scale_x, double src_scale_y,
                     double zoom, double pan_x, double pan_y)
{
  mw_render_impl (dst, dst_w, dst_h, src, src_w, src_h,
                  dst_grid, src_grid, cols, rows,
                  pad_left, pad_top, src_scale_x, src_scale_y,
                  zoom, pan_x, pan_y,
                  0, 0, 0, 0, NULL, NULL);
}

/* 1-pass viewport compositor: window background + checkerboard + ref_below
 * + warped layer + ref_above. Each ref is optional (NULL = absent); the
 * offsets ox/oy are in base-layer world coordinates and sx/sy map world
 * units to surface pixels (world bbox = (ox, oy)-(ox + w/sx, oy + h/sy)). */
MW_EXPORT void
mesh_preview_render_vp_refs (uint32_t       *dst, int dst_w, int dst_h,
                             const uint32_t *src, int src_w, int src_h,
                             const double   *dst_grid,
                             const double   *src_grid,
                             int cols, int rows,
                             double pad_left, double pad_top,
                             double src_scale_x, double src_scale_y,
                             double zoom, double pan_x, double pan_y,
                             int canvas_w, int canvas_h, int show_checker,
                             const uint32_t *below_src, int below_w, int below_h,
                             double below_ox, double below_oy,
                             double below_sx, double below_sy,
                             const uint32_t *above_src, int above_w, int above_h,
                             double above_ox, double above_oy,
                             double above_sx, double above_sy)
{
  MwRefLayer b = { below_src, below_w, below_h,
                   below_ox, below_oy, below_sx, below_sy };
  MwRefLayer a = { above_src, above_w, above_h,
                   above_ox, above_oy, above_sx, above_sy };
  const MwRefLayer *pb = (below_src && below_w > 0 && below_h > 0) ? &b : NULL;
  const MwRefLayer *pa = (above_src && above_w > 0 && above_h > 0) ? &a : NULL;

  mw_render_impl (dst, dst_w, dst_h, src, src_w, src_h,
                  dst_grid, src_grid, cols, rows,
                  pad_left, pad_top, src_scale_x, src_scale_y,
                  zoom, pan_x, pan_y,
                  1, canvas_w, canvas_h, show_checker, pb, pa);
}

/* 1-pass viewport compositor: window background + checkerboard + warped layer. */
MW_EXPORT void
mesh_preview_render_vp (uint32_t       *dst, int dst_w, int dst_h,
                        const uint32_t *src, int src_w, int src_h,
                        const double   *dst_grid,
                        const double   *src_grid,
                        int cols, int rows,
                        double pad_left, double pad_top,
                        double src_scale_x, double src_scale_y,
                        double zoom, double pan_x, double pan_y,
                        int canvas_w, int canvas_h, int show_checker)
{
  mw_render_impl (dst, dst_w, dst_h, src, src_w, src_h,
                  dst_grid, src_grid, cols, rows,
                  pad_left, pad_top, src_scale_x, src_scale_y,
                  zoom, pan_x, pan_y,
                  1, canvas_w, canvas_h, show_checker, NULL, NULL);
}

typedef struct
{
  const double * orig_grid;
  const double * pins;
  int n_pins;
  double R;
  double R2;
  double inv_2sig2;
  double * out_grid;
} MwRbfJob;

static void
mw_rbf_vertex (const void *ctx, int task)
{
  const MwRbfJob *job = ctx;
  const double * orig_grid = job->orig_grid;
  const double * pins = job->pins;
  int n_pins = job->n_pins;
  double R = job->R;
  double R2 = job->R2;
  double inv_2sig2 = job->inv_2sig2;
  double * out_grid = job->out_grid;
  const int i = task;

      const double ox = orig_grid[i * 2];
      const double oy = orig_grid[i * 2 + 1];
      double sw = 0.0, sdx = 0.0, sdy = 0.0;
      for (int j = 0; j < n_pins; j++)
        {
          const double px  = pins[j * 4];
          const double py  = pins[j * 4 + 1];
          const double ddx = pins[j * 4 + 2] - px;
          const double ddy = pins[j * 4 + 3] - py;
          const double dx  = ox - px;
          const double dy  = oy - py;
          const double d2  = dx * dx + dy * dy;
          if (d2 >= R2) continue;
          const double d   = sqrt (d2);
          const double g   = exp (-d2 * inv_2sig2);
          const double t   = d / R;
          const double win = 1.0 - t * t;
          const double w   = g * win * win;
          sw  += w;
          sdx += w * ddx;
          sdy += w * ddy;
        }
      if (sw > 1e-9)
        {
          const double denom = sw > 1.0 ? sw : 1.0;
          out_grid[i * 2]     = ox + sdx / denom;
          out_grid[i * 2 + 1] = oy + sdy / denom;
        }
      else
        {
          out_grid[i * 2]     = ox;
          out_grid[i * 2 + 1] = oy;
        }
}

/* Windowed Gaussian RBF: orig_grid + pins -> out_grid. */
MW_EXPORT void
mesh_rbf_build (const double *orig_grid, int n_verts,
                const double *pins, int n_pins,
                double sigma, double *out_grid)
{
  if (n_pins <= 0)
    {
      memcpy (out_grid, orig_grid, (size_t) n_verts * 2 * sizeof (double));
      return;
    }
  const double R         = sigma * 2.5;
  const double R2        = R * R;
  const double inv_2sig2 = 1.0 / (2.0 * sigma * sigma);

{
    const MwRbfJob job = { orig_grid, pins, n_pins, R, R2, inv_2sig2, out_grid };
    mw_parallel_for (n_verts, n_verts * n_pins >= 2 * MW_MIN_WORK ? 0 : 1,
                     mw_rbf_vertex, &job);
  }
}

/* Index of the cell (0..n-1) of axis `a` (n+1 entries) containing x. */
static inline int
mw_find_cell (const double *a, int n, double x)
{
  int i = 0;
  while (i < n - 1 && x > a[i + 1]) i++;
  return i;
}

typedef struct
{
  const double * old_grid;
  int old_cols;
  int old_rows;
  const double * old_xs;
  const double * old_ys;
  double * new_grid;
  int new_cols;
  const double * new_xs;
  const double * new_ys;
} MwResampleJob;

static void
mw_resample_row (const void *ctx, int r)
{
  const MwResampleJob *job = ctx;
  const double * old_grid = job->old_grid;
  int old_cols = job->old_cols;
  int old_rows = job->old_rows;
  const double * old_xs = job->old_xs;
  const double * old_ys = job->old_ys;
  double * new_grid = job->new_grid;
  int new_cols = job->new_cols;
  const double * new_xs = job->new_xs;
  const double * new_ys = job->new_ys;

  for (int c = 0; c <= new_cols; c++)
      {
        const double nx = new_xs[c];
        const double ny = new_ys[r];
        const int    i0 = mw_find_cell (old_xs, old_cols, nx);
        const int    j0 = mw_find_cell (old_ys, old_rows, ny);
        const double dxs = old_xs[i0 + 1] - old_xs[i0];
        const double dys = old_ys[j0 + 1] - old_ys[j0];
        const double tx = dxs > 1e-12 ? MW_CLAMP ((nx - old_xs[i0]) / dxs, 0.0, 1.0) : 0.0;
        const double ty = dys > 1e-12 ? MW_CLAMP ((ny - old_ys[j0]) / dys, 0.0, 1.0) : 0.0;
        const int p00 = j0       * (old_cols + 1) + i0;
        const int p10 = j0       * (old_cols + 1) + i0 + 1;
        const int p01 = (j0 + 1) * (old_cols + 1) + i0;
        const int p11 = (j0 + 1) * (old_cols + 1) + i0 + 1;
        const double x = (1-tx)*(1-ty)*old_grid[p00*2] + tx*(1-ty)*old_grid[p10*2] +
                         (1-tx)*ty*old_grid[p01*2]   + tx*ty*old_grid[p11*2];
        const double y = (1-tx)*(1-ty)*old_grid[p00*2+1] + tx*(1-ty)*old_grid[p10*2+1] +
                         (1-tx)*ty*old_grid[p01*2+1]   + tx*ty*old_grid[p11*2+1];
        const int out = r * (new_cols + 1) + c;
        new_grid[out * 2]     = x;
        new_grid[out * 2 + 1] = y;
      }
}

/* Position-based grid resample. Each new vertex sits at source position
 * (new_xs[c], new_ys[r]); its warped location is bilinearly interpolated
 * from the old mesh at that same source position. All four axes must be
 * strictly increasing and span the same extent. For evenly spaced axes this
 * is identical to the previous index-space resample. */
MW_EXPORT void
mesh_resample_grid (const double *old_grid, int old_cols, int old_rows,
                    const double *old_xs, const double *old_ys,
                    double *new_grid, int new_cols, int new_rows,
                    const double *new_xs, const double *new_ys)
{
{
    const MwResampleJob job = { old_grid, old_cols, old_rows, old_xs, old_ys, new_grid, new_cols, new_xs, new_ys };
    mw_parallel_for (new_rows + 1, (new_rows + 1) * (new_cols + 1) >= MW_MIN_WORK ? 0 : 1, mw_resample_row, &job);
  }
}

typedef struct
{
  double * grid;
  const double * src;
  int cols;
  int rows;
  double factor;
  int lock_boundary;
  const double * xs;
  const double * ys;
} MwSmoothJob;

static void
mw_smooth_row (const void *ctx, int r)
{
  const MwSmoothJob *job = ctx;
  double * grid = job->grid;
  const double * src = job->src;
  int cols = job->cols;
  int rows = job->rows;
  double factor = job->factor;
  int lock_boundary = job->lock_boundary;
  const double * xs = job->xs;
  const double * ys = job->ys;

  for (int c = 0; c <= cols; c++)
      {
        const int boundary = (r == 0 || r == rows || c == 0 || c == cols);
        if (boundary && lock_boundary) continue;

        const int k = r * (cols + 1) + c;
        double ax = 0.0, ay = 0.0, w = 0.0;

        if (c > 0 && c < cols)
          {
            double t = 0.5;
            if (xs)
              {
                double d = xs[c + 1] - xs[c - 1];
                if (d > 1e-12) t = (xs[c] - xs[c - 1]) / d;
              }
            const int a = k - 1, b = k + 1;
            ax += 2.0 * ((1.0 - t) * src[a*2]   + t * src[b*2]);
            ay += 2.0 * ((1.0 - t) * src[a*2+1] + t * src[b*2+1]);
            w  += 2.0;
          }
        else if (c > 0)
          { ax += src[(k-1)*2]; ay += src[(k-1)*2+1]; w += 1.0; }
        else if (c < cols)
          { ax += src[(k+1)*2]; ay += src[(k+1)*2+1]; w += 1.0; }

        if (r > 0 && r < rows)
          {
            double t = 0.5;
            if (ys)
              {
                double d = ys[r + 1] - ys[r - 1];
                if (d > 1e-12) t = (ys[r] - ys[r - 1]) / d;
              }
            const int a = k - (cols + 1), b = k + (cols + 1);
            ax += 2.0 * ((1.0 - t) * src[a*2]   + t * src[b*2]);
            ay += 2.0 * ((1.0 - t) * src[a*2+1] + t * src[b*2+1]);
            w  += 2.0;
          }
        else if (r > 0)
          { const int a = k - (cols + 1); ax += src[a*2]; ay += src[a*2+1]; w += 1.0; }
        else if (r < rows)
          { const int a = k + (cols + 1); ax += src[a*2]; ay += src[a*2+1]; w += 1.0; }

        if (w <= 0.0) continue;
        ax /= w; ay /= w;
        grid[k*2]     = (1.0 - factor) * src[k*2]     + factor * ax;
        grid[k*2 + 1] = (1.0 - factor) * src[k*2 + 1] + factor * ay;
      }
}

/* Laplacian smoothing. xs/ys (source line positions, may be NULL = even)
 * make the neighbour average spacing-aware: a vertex relaxes toward the point
 * that sits at its own source parameter between its two neighbours, so an
 * unwarped non-uniform mesh is a fixed point. For even spacing t == 0.5 and
 * the result equals the previous 4-neighbour average. */
MW_EXPORT void
mesh_smooth_grid (double *grid, int cols, int rows,
                  double factor, int lock_boundary,
                  const double *xs, const double *ys)
{
  const size_t bytes = (size_t)(cols + 1) * (rows + 1) * 2 * sizeof (double);
  double *src = malloc (bytes);
  if (!src) return;
  memcpy (src, grid, bytes);

{
    const MwSmoothJob job = { grid, src, cols, rows, factor, lock_boundary, xs, ys };
    mw_parallel_for (rows + 1, (rows + 1) * (cols + 1) >= MW_MIN_WORK ? 0 : 1, mw_smooth_row, &job);
  }
  free (src);
}

/* 4-directional-tangent Coons tessellation into a dense rectangular grid.
 *
 * ``grid`` / ``handles`` are flat arrays (8 doubles per vertex: Lx,Ly,Rx,Ry,
 * Ux,Uy,Dx,Dy tangent offsets). ``out_grid`` must hold
 * (cols*subdiv+1) * (rows*subdiv+1) * 2 doubles, row-major. */
static inline void
mw_coons_edge (double p0x, double p0y, double p1x, double p1y,
               double t0x, double t0y, double t1x, double t1y,
               double s, double *outx, double *outy)
{
  double cx1 = p0x + (p1x - p0x) / 3.0 + t0x;
  double cy1 = p0y + (p1y - p0y) / 3.0 + t0y;
  double cx2 = p1x - (p1x - p0x) / 3.0 + t1x;
  double cy2 = p1y - (p1y - p0y) / 3.0 + t1y;
  double mt = 1.0 - s;
  double b0 = mt * mt * mt, b1 = 3.0 * mt * mt * s;
  double b2 = 3.0 * mt * s * s, b3 = s * s * s;
  *outx = b0 * p0x + b1 * cx1 + b2 * cx2 + b3 * p1x;
  *outy = b0 * p0y + b1 * cy1 + b2 * cy2 + b3 * p1y;
}

typedef struct
{
  const double * grid;
  const double * handles;
  int cols;
  int rows;
  int subdiv;
  int stride;
  int W;
  double inv_s;
  double * out_grid;
} MwCoonsJob;

static void
mw_coons_row (const void *ctx, int task)
{
  const MwCoonsJob *job = ctx;
  const double * grid = job->grid;
  const double * handles = job->handles;
  int cols = job->cols;
  int rows = job->rows;
  int subdiv = job->subdiv;
  int stride = job->stride;
  int W = job->W;
  double inv_s = job->inv_s;
  double * out_grid = job->out_grid;
  const int gy = task;

      int r = gy / subdiv; if (r >= rows) r = rows - 1;
      double v = (gy - r * subdiv) * inv_s;
      for (int gx = 0; gx < W; gx++)
        {
          int c = gx / subdiv; if (c >= cols) c = cols - 1;
          double u = (gx - c * subdiv) * inv_s;

          int i00 = r * stride + c, i10 = i00 + 1;
          int i01 = i00 + stride, i11 = i01 + 1;
          int b00 = 8 * i00, b10 = 8 * i10, b01 = 8 * i01, b11 = 8 * i11;

          /* Tangent along each edge's travel direction:
           *   top: Right(v00) -> Left(v10);  bot: Right(v01) -> Left(v11)
           *   left: Down(v00) -> Up(v01);    right: Down(v10) -> Up(v11) */
          double tt0x = handles[b00 + 2], tt0y = handles[b00 + 3];
          double tt1x = handles[b10],     tt1y = handles[b10 + 1];
          double tb0x = handles[b01 + 2], tb0y = handles[b01 + 3];
          double tb1x = handles[b11],     tb1y = handles[b11 + 1];
          double tl0x = handles[b00 + 6], tl0y = handles[b00 + 7];
          double tl1x = handles[b01 + 4], tl1y = handles[b01 + 5];
          double tr0x = handles[b10 + 6], tr0y = handles[b10 + 7];
          double tr1x = handles[b11 + 4], tr1y = handles[b11 + 5];

          double topx, topy, botx, boty, lftx, lfty, rgtx, rgty;
          mw_coons_edge (grid[2*i00], grid[2*i00+1],
                         grid[2*i10], grid[2*i10+1],
                         tt0x, tt0y, tt1x, tt1y, u, &topx, &topy);
          mw_coons_edge (grid[2*i01], grid[2*i01+1],
                         grid[2*i11], grid[2*i11+1],
                         tb0x, tb0y, tb1x, tb1y, u, &botx, &boty);
          mw_coons_edge (grid[2*i00], grid[2*i00+1],
                         grid[2*i01], grid[2*i01+1],
                         tl0x, tl0y, tl1x, tl1y, v, &lftx, &lfty);
          mw_coons_edge (grid[2*i10], grid[2*i10+1],
                         grid[2*i11], grid[2*i11+1],
                         tr0x, tr0y, tr1x, tr1y, v, &rgtx, &rgty);

          double sv = 1.0 - v, su = 1.0 - u;
          double bx = ((sv * su) * grid[2*i00]
                       + u * sv * grid[2*i10] + su * v * grid[2*i01]
                       + u * v * grid[2*i11]);
          double by = ((sv * su) * grid[2*i00+1]
                       + u * sv * grid[2*i10+1] + su * v * grid[2*i01+1]
                       + u * v * grid[2*i11+1]);

          out_grid[2 * (gy * W + gx)]     = ((1.0 - v) * topx + v * botx
                                             + (1.0 - u) * lftx + u * rgtx - bx);
          out_grid[2 * (gy * W + gx) + 1] = ((1.0 - v) * topy + v * boty
                                             + (1.0 - u) * lfty + u * rgty - by);
        }
}

MW_EXPORT void
mesh_coons_tessellate (const double *grid, const double *handles,
                       int cols, int rows, int subdiv, double *out_grid)
{
  if (!grid || !handles || !out_grid || cols < 1 || rows < 1)
    return;
  if (subdiv < 1) subdiv = 1;
  const int stride = cols + 1;
  const int W = cols * subdiv + 1;
  const int H = rows * subdiv + 1;
  const double inv_s = 1.0 / (double) subdiv;

{
    const MwCoonsJob job = { grid, handles, cols, rows, subdiv, stride, W, inv_s, out_grid };
    mw_parallel_for (H, (size_t) W * H >= MW_MIN_WORK ? 0 : 1, mw_coons_row, &job);
  }
}

/* ABI version of the ctypes-visible functions. Python refuses to load a core
 * older than it expects.
 * v2: xs/ys-aware resample + smooth.
 * v3: mesh_coons_tessellate (C Coons patch, multithreaded). */
MW_EXPORT int
mesh_core_abi (void)
{
  return 3;
}

/* Diagnostic: number of threads the parallel loops use. The name is kept
 * because mesh-warp.py calls it. */
MW_EXPORT int
mesh_omp_max_threads (void)
{
  return MIN ((int) g_get_num_processors (), Mw_MAX_HELPERS + 1);
}

#endif
