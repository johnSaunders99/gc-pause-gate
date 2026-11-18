import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStreamReader;
import java.io.PrintStream;
import java.math.BigDecimal;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.List;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/** Offline CI gate for completed pauses in HotSpot unified GC logs. */
public final class GcPauseGate {
    private static final String USAGE = "Usage: java src/GcPauseGate.java LOG|- [--p95-ms BUDGET] [--baseline LOG] [--slowest N] [--min-pauses N] [--json]";
    // A [gc,start] or [gc,phases] entry is not a completed pause. Tags can be padded.
    private static final Pattern PAUSE = Pattern.compile(
        "^(?:\\[[^\\]]+\\])*\\[gc\\s*\\](?:\\[[^\\]]+\\])*\\s+GC\\((\\d+)\\)\\s+Pause\\s+(.+)$");
    private static final Pattern END = Pattern.compile("\\s(\\d+(?:\\.\\d+)?)ms\\s*$");

    static final class Pause {
        final String gcId;
        final int line;
        final BigDecimal duration;
        Pause(String gcId, int line, BigDecimal duration) {
            this.gcId = gcId;
            this.line = line;
            this.duration = duration;
        }
    }

    static List<Pause> readPauses(BufferedReader reader) throws IOException {
        List<Pause> samples = new ArrayList<>();
        int line = 0;
        for (String text; (text = reader.readLine()) != null;) {
            line++;
            Matcher pause = PAUSE.matcher(text);
            if (!pause.matches()) continue;
            Matcher end = END.matcher(pause.group(2));
            if (!end.find()) throw new IllegalArgumentException("line " + line
                    + ": GC pause summary has no final duration in ms; check the input or log format");
            samples.add(new Pause(pause.group(1), line, new BigDecimal(end.group(1))));
        }
        if (samples.isEmpty()) throw new IllegalArgumentException(
                "no completed GC pauses found; expected unified logs with the [gc] tag");
        samples.sort(Comparator.comparing((Pause p) -> p.duration).thenComparingInt(p -> p.line));
        return samples;
    }

    static BigDecimal rank(List<Pause> sorted, int percentile) {
        int index = (int) ((percentile * (long) sorted.size() + 99) / 100) - 1;
        return sorted.get(index).duration;
    }

    private static List<Pause> readFile(String file) throws IOException {
        try (BufferedReader reader = Files.newBufferedReader(Path.of(file), StandardCharsets.UTF_8)) {
            return readPauses(reader);
        }
    }

    static int run(String[] args, PrintStream out, PrintStream err) {
        if (args.length == 0) { err.println(USAGE); return 2; }
        if (args.length == 1 && args[0].equals("--help")) { out.println(USAGE); return 0; }
        try {
            String file = null;
            String baselineFile = null;
            BigDecimal budget = null;
            boolean json = false;
            Integer slowestCount = null;
            Integer minimumPauses = null;
            for (int i = 0; i < args.length; i++) {
                String a = args[i];
                if (a.equals("--json") && !json) json = true;
                else if (a.equals("--min-pauses") && minimumPauses == null && i + 1 < args.length) {
                    String n = args[++i];
                    if (!n.matches("[0-9]+")) throw new IllegalArgumentException("--min-pauses expects a positive integer");
                    minimumPauses = Integer.valueOf(n);
                    if (minimumPauses < 1) throw new IllegalArgumentException("--min-pauses expects a positive integer");
                }
                else if (a.equals("--slowest") && slowestCount == null && i + 1 < args.length) {
                    String n = args[++i];
                    if (!n.matches("[0-9]+")) throw new IllegalArgumentException("--slowest expects a positive integer");
                    slowestCount = Integer.valueOf(n);
                    if (slowestCount < 1) throw new IllegalArgumentException("--slowest expects a positive integer");
                }
                else if (a.equals("--baseline") && baselineFile == null && i + 1 < args.length) {
                    baselineFile = args[++i];
                    if (baselineFile.startsWith("-")) throw new IllegalArgumentException(
                            "--baseline expects a log file, not stdin or another option");
                }
                else if (a.equals("--p95-ms") && budget == null && i + 1 < args.length) {
                    String n = args[++i];
                    if (!n.matches("[0-9]+(?:\\.[0-9]+)?")) throw new IllegalArgumentException(
                            "--p95-ms expects a non-negative number of milliseconds");
                    budget = new BigDecimal(n);
                } else if (file == null && (!a.startsWith("-") || a.equals("-"))) file = a;
                else throw new IllegalArgumentException(USAGE);
            }
            if (file == null) throw new IllegalArgumentException(USAGE);
            try (BufferedReader input = file.equals("-")
                    ? new BufferedReader(new InputStreamReader(System.in, StandardCharsets.UTF_8))
                    : Files.newBufferedReader(Path.of(file), StandardCharsets.UTF_8)) {
                List<Pause> s = readPauses(input);
                if (minimumPauses != null && s.size() < minimumPauses)
                    throw new IllegalArgumentException("insufficient completed pauses: observed " + s.size()
                            + ", required " + minimumPauses + "; collect more representative data before gating p95");
                List<Pause> baseline = baselineFile == null ? null : readFile(baselineFile);
                BigDecimal p50 = rank(s, 50), p95 = rank(s, 95), max = s.get(s.size() - 1).duration;
                List<Pause> slowest = new ArrayList<>();
                if (slowestCount != null) {
                    slowest.addAll(s);
                    slowest.sort(Comparator.comparing((Pause p) -> p.duration).reversed().thenComparingInt(p -> p.line));
                    slowest = slowest.subList(0, Math.min(slowestCount, slowest.size()));
                }
                BigDecimal baselineP95 = baseline == null ? null : rank(baseline, 95);
                BigDecimal delta = baseline == null ? null : p95.subtract(baselineP95);
                boolean fail = budget != null && p95.compareTo(budget) > 0;
                String status = budget == null ? "observed" : fail ? "over_budget" : "within_budget";
                if (json) {
                    out.printf("{\"pauses\":%d,\"p50_ms\":%s,\"p95_ms\":%s,\"max_ms\":%s,"
                            + "\"budget_p95_ms\":%s,\"status\":\"%s\"", s.size(), p50, p95, max, budget, status);
                    if (baseline != null) out.printf(
                            ",\"baseline\":{\"pauses\":%d,\"p95_ms\":%s,\"delta_p95_ms\":%s}",
                            baseline.size(), baselineP95, delta);
                    if (slowestCount != null) {
                        out.print(",\"slowest\":[");
                        for (int i = 0; i < slowest.size(); i++) {
                            Pause p = slowest.get(i);
                            out.printf("%s{\"gc_id\":\"%s\",\"line\":%d,\"duration_ms\":%s}",
                                    i == 0 ? "" : ",", p.gcId, p.line, p.duration);
                        }
                        out.print("]");
                    }
                    out.println("}");
                } else {
                    out.printf("%d pauses | p50 %s ms | p95 %s ms | max %s ms | %s%s",
                            s.size(), p50, p95, max, status, budget == null ? "" : " (p95 budget " + budget + " ms)");
                    if (baseline != null) out.printf(" | baseline %d pauses, p95 %s ms | delta p95 %s ms",
                            baseline.size(), baselineP95, delta);
                    out.println();
                    for (Pause p : slowest) out.printf("slowest | GC(%s) | line %d | %s ms%n", p.gcId, p.line, p.duration);
                }
                return fail ? 1 : 0;
            }
        } catch (IOException | IllegalArgumentException problem) {
            err.println("gc-pause-gate: " + problem.getMessage());
            return 2;
        }
    }

    public static void main(String[] args) { System.exit(run(args, System.out, System.err)); }
}
