import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStreamReader;
import java.io.PrintStream;
import java.math.BigDecimal;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/** Offline CI gate for completed pauses in HotSpot unified GC logs. */
public final class GcPauseGate {
    private static final String USAGE = "Usage: java src/GcPauseGate.java LOG|- [--p95-ms BUDGET] [--baseline LOG] [--json]";
    // A [gc,start] or [gc,phases] entry is not a completed pause. Tags can be padded.
    private static final Pattern PAUSE = Pattern.compile(
        "^(?:\\[[^\\]]+\\])*\\[gc\\s*\\](?:\\[[^\\]]+\\])*\\s+GC\\(\\d+\\)\\s+Pause\\s+(.+)$");
    private static final Pattern END = Pattern.compile("\\s(\\d+(?:\\.\\d+)?)ms\\s*$");

    static List<BigDecimal> readPauses(BufferedReader reader) throws IOException {
        List<BigDecimal> samples = new ArrayList<>();
        int line = 0;
        for (String text; (text = reader.readLine()) != null;) {
            line++;
            Matcher pause = PAUSE.matcher(text);
            if (!pause.matches()) continue;
            Matcher end = END.matcher(pause.group(1));
            if (!end.find()) throw new IllegalArgumentException("line " + line
                    + ": GC pause summary has no final duration in ms; check the input or log format");
            samples.add(new BigDecimal(end.group(1)));
        }
        if (samples.isEmpty()) throw new IllegalArgumentException(
                "no completed GC pauses found; expected unified logs with the [gc] tag");
        Collections.sort(samples);
        return samples;
    }

    static BigDecimal rank(List<BigDecimal> sorted, int percentile) {
        int index = (int) ((percentile * (long) sorted.size() + 99) / 100) - 1;
        return sorted.get(index);
    }

    private static List<BigDecimal> readFile(String file) throws IOException {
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
            for (int i = 0; i < args.length; i++) {
                String a = args[i];
                if (a.equals("--json") && !json) json = true;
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
                List<BigDecimal> s = readPauses(input);
                List<BigDecimal> baseline = baselineFile == null ? null : readFile(baselineFile);
                BigDecimal p50 = rank(s, 50), p95 = rank(s, 95), max = s.get(s.size() - 1);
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
                    out.println("}");
                } else {
                    out.printf("%d pauses | p50 %s ms | p95 %s ms | max %s ms | %s%s",
                            s.size(), p50, p95, max, status, budget == null ? "" : " (p95 budget " + budget + " ms)");
                    if (baseline != null) out.printf(" | baseline %d pauses, p95 %s ms | delta p95 %s ms",
                            baseline.size(), baselineP95, delta);
                    out.println();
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
