package dotaparse.replay;

import java.util.Locale;
import java.util.SplittableRandom;

/** A fast equivalent of String.format(Locale.ROOT, "%.Nf", (float) v) for 0 <= N <= 4, used for the parsers' numeric output
 *  because Formatter is slow on hot paths.
 *
 *  It produces exactly the same characters. Formatter rounds the decimal digits of the double half-up. A float widened to
 *  a double is a 24-bit mantissa times a power of two, which is never within a double's precision of a half-way point
 *  unless it lies exactly on it, so its digits round as its exact value does: half-up of m * 2^e * 10^N, computed here in
 *  integers. The sign follows Formatter (Double.compare(v, 0.0) < 0, so -0.0 and a negative value that rounds to zero keep
 *  their '-'), and NaN and Infinity are written as Formatter writes them.
 *
 *    java ... dotaparse.replay.Fmt [N_RANDOM]   checks it against String.format on edge cases and N_RANDOM random floats,
 *                                               and exits 1 on a mismatch */
final class Fmt {
    private static final long[] P10 = {1, 10, 100, 1000, 10000};

    private Fmt() { }

    /** Appends String.format(Locale.ROOT, "%." + n + "f", v) (0 <= n <= 4). */
    static StringBuilder append(StringBuilder sb, float v, int n) {
        if (Float.isNaN(v)) return sb.append("NaN");
        boolean neg = Double.compare(v, 0.0) < 0;
        if (Float.isInfinite(v)) return sb.append(neg ? "-Infinity" : "Infinity");
        if (neg) sb.append('-');
        int bits = Float.floatToRawIntBits(v) & 0x7fffffff;
        int exp = bits >>> 23;
        long m = bits & 0x7fffff;
        if (exp == 0) exp = 1; else m |= 0x800000;
        int e = exp - 150;  // |v| = m * 2^e
        long p = P10[n];
        long q;  // round half-up of |v| * 10^n
        if (e >= 0) {
            if (e > 25) return sb.append(String.format(Locale.ROOT, "%." + n + "f", Math.abs(v)));  // |v| >= 2^48: never written by the parsers, left to Formatter
            q = (m * p) << e;
        } else if (-e >= 60) q = 0;  // |v| < 2^24 * 2^-60: below half a unit of the n-th decimal for n <= 4
        else {
            long x = m * p;  // < 2^24 * 10^4 < 2^38
            int s = -e;
            q = x >>> s;
            if (s < 63 && ((x >>> (s - 1)) & 1L) == 1L) q++;  // the first dropped bit: the remainder at least half
        }
        sb.append(q / p);
        if (n > 0) {
            sb.append('.');
            long f = q % p;
            for (long d = p / 10; d > 1 && f < d; d /= 10) sb.append('0');
            sb.append(f);
        }
        return sb;
    }

    static String str(float v, int n) { return append(new StringBuilder(16), v, n).toString(); }

    public static void main(String[] args) {
        long count = args.length > 0 ? Long.parseLong(args[0]) : 20_000_000L;
        SplittableRandom r = new SplittableRandom(20261120L);
        long bad = 0, n = 0;
        java.util.List<Float> edge = new java.util.ArrayList<>();
        for (float x : new float[] {0f, -0f, 0.05f, -0.05f, 0.25f, 2.25f, -2.25f, 0.125f, 0.0625f, 1e-10f, -1e-10f, 0.0005f, 0.00049999f, 9.95f, 99.95f,
                0.15f, 0.35f, 1.005f, 16384f, -16384f, 1e9f, -1e9f, Float.MIN_VALUE, -Float.MIN_VALUE, Float.NaN, Float.POSITIVE_INFINITY, Float.NEGATIVE_INFINITY})
            edge.add(x);
        for (int k = -20000 * 16; k <= 20000 * 16; ++k) edge.add(k / 16f);  // every 1/16 in +-20000: exact half-way points of every N
        for (int k = -100000; k <= 100000; ++k) { edge.add(k / 1000f); edge.add(k * 0.05f); edge.add(k * 0.0005f); }
        for (int pass = 0; pass < 2; ++pass) {
            long lim = pass == 0 ? edge.size() : count;
            for (long i = 0; i < lim; ++i) {
                float v;
                if (pass == 0) v = edge.get((int) i);
                else {
                    int kind = r.nextInt(4);
                    v = kind == 0 ? Float.intBitsToFloat(r.nextInt()) : kind == 1 ? (float) (r.nextDouble() * 40000 - 20000)
                        : kind == 2 ? (float) (r.nextDouble() * 20 - 10) : (float) ((r.nextInt(2000001) - 1000000) / 1000.0);
                    if (Float.isFinite(v) && Math.abs(v) >= 1e15f) continue;
                }
                for (int d = 0; d <= 4; ++d) {
                    n++;
                    String a = String.format(Locale.ROOT, "%." + d + "f", v), b = str(v, d);
                    if (!a.equals(b)) { if (bad++ < 20) System.out.println("MISMATCH " + v + " (bits " + Integer.toHexString(Float.floatToRawIntBits(v)) + ") %." + d + "f: " + a + " vs " + b); }
                }
            }
        }
        System.out.println("Fmt check: " + n + " formats, " + bad + " mismatches");
        if (bad > 0) System.exit(1);
    }
}
