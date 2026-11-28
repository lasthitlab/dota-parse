package dotaparse.replay;

import skadistats.clarity.processor.runner.SimpleRunner;
import skadistats.clarity.source.MappedFileSource;

import java.io.BufferedReader;
import java.io.BufferedWriter;
import java.io.File;
import java.io.FileWriter;
import java.io.IOException;
import java.io.InputStreamReader;
import java.util.Locale;

/** Runs Lane, Items and Abilities together in one pass over each demo, so every demo is read and decoded once.
 *
 *  Input: demo paths on stdin, one per line, parsed THREADS at a time.
 *    java -Ddotaparse.until=UNTIL_S ... dotaparse.replay.ParseServe THREADS UNTIL_S < paths
 *  -Ddotaparse.until must equal UNTIL_S, because Items and Abilities take their horizon from that property (main checks it).
 *
 *  Output per DEMO.dem: the three files the parsers would write on their own, DEMO.jsonl (Lane), DEMO.items.jsonl (Items)
 *  and DEMO.abil.jsonl (Abilities). Each is written to a .tmp file and renamed into place only when the parse succeeds.
 *  Within each file, the lines of one kind are in the same order as a standalone parser writes them; the interleaving of
 *  different kinds within a tick follows clarity's listener order, which dotaparse.lane and the sidecar readers do not
 *  depend on.
 *
 *  Protocol on stdout, one line per demo, flushed:
 *    PARSE OK path seconds bytes     bytes: the demo's byte position where the pass ended (see one())
 *    PARSE FAIL path why             the .tmp files are deleted
 *  The first tick past UNTIL ends the pass for all three parsers (whichever sees it first throws Stop). A demo that ends
 *  before UNTIL is a failure unless -Ddotaparse.partial=1. */
public class ParseServe {
    /** -Ddotaparse.partial=1: a demo that ends before UNTIL is not a failure (the same flag Items reads). */
    static final boolean PARTIAL = Boolean.getBoolean("dotaparse.partial") || "1".equals(System.getProperty("dotaparse.partial"));

    /** Parses one demo and returns its byte position when the pass ended, just past the packet holding the first tick past
     *  UNTIL (-1 if unknown). That prefix is all a later parse to the same UNTIL needs, so a caller may truncate the .dem
     *  there. */
    static int one(String dem, float until) throws Exception {
        int pos = -1;
        String stem = dem.substring(0, dem.length() - 4);
        File[] fin = {new File(stem + ".jsonl"), new File(stem + ".items.jsonl"), new File(stem + ".abil.jsonl")};
        File[] tmp = new File[3];
        for (int k = 0; k < 3; ++k) tmp[k] = new File(fin[k].getPath() + ".tmp");
        Lane lane; Items items; Abilities abil;
        try (BufferedWriter wl = new BufferedWriter(new FileWriter(tmp[0]), 1 << 20);
             BufferedWriter wi = new BufferedWriter(new FileWriter(tmp[1]), 1 << 16);
             BufferedWriter wa = new BufferedWriter(new FileWriter(tmp[2]), 1 << 16);
             MappedFileSource s = new MappedFileSource(dem)) {
            lane = new Lane(wl, until); items = new Items(wi); abil = new Abilities(wa);
            try {
                new SimpleRunner(s).runWith(lane, items, abil);
            } catch (Throwable e) {  // a Stop, thrown directly or wrapped by clarity's event dispatch; a truncated demo's EOF is fine only past until
                if (!(lane.done || items.stopped || abil.stopped || PARTIAL)) {
                    if (e instanceof Exception x) throw x;
                    throw (Error) e;
                }
            }
            if (!(lane.done || items.stopped || abil.stopped || PARTIAL)) throw new IOException("ended before " + until);
            items.drain(); abil.drain();
            if (items.fog != null && Boolean.getBoolean("dotaparse.fogstat")) System.err.printf("FOG evals %d full %d built %d capped %d tree %.3f view %.3f temp %.3f refresh %.3f%n", items.fog.evals, items.fog.evalsFull, items.fog.viewersBuilt, items.fog.capped, items.fog.nsTree / 1e9, items.fog.nsView / 1e9, items.fog.nsTemp / 1e9, items.fog.nsRefresh / 1e9);
            pos = s.getPosition();
        }
        for (int k = 0; k < 3; ++k)
            java.nio.file.Files.move(tmp[k].toPath(), fin[k].toPath(), java.nio.file.StandardCopyOption.REPLACE_EXISTING);
        return pos;
    }

    public static void main(String[] args) throws Exception {
        int threads = Integer.parseInt(args[0]);
        float until = Float.parseFloat(args[1]);
        if (Float.parseFloat(System.getProperty("dotaparse.until", "600")) != until)
            throw new IllegalArgumentException("-Ddotaparse.until must be UNTIL_S (" + until + "): Items' and Abilities' horizon");
        BufferedReader in = new BufferedReader(new InputStreamReader(System.in));
        Thread[] ts = new Thread[threads];
        for (int k = 0; k < threads; ++k) {
            ts[k] = new Thread(() -> {
                while (true) {
                    String dem;
                    try { synchronized (in) { dem = in.readLine(); } } catch (IOException e) { return; }
                    if (dem == null) return;
                    long t0 = System.nanoTime();
                    try {
                        int pos = one(dem, until);
                        synchronized (System.out) { System.out.printf(Locale.ROOT, "PARSE OK %s %.3f %d%n", dem, (System.nanoTime() - t0) / 1e9, pos); System.out.flush(); }
                    } catch (Throwable e) {
                        String stem = dem.substring(0, dem.length() - 4);
                        for (String x : new String[] {".jsonl.tmp", ".items.jsonl.tmp", ".abil.jsonl.tmp"}) new File(stem + x).delete();
                        synchronized (System.out) { System.out.println("PARSE FAIL " + dem + " " + String.valueOf(e).replace('\n', ' ')); System.out.flush(); }
                    }
                }
            });
            ts[k].start();
        }
        for (Thread t : ts) t.join();
    }
}
