import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.PrintStream;
import java.math.BigDecimal;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.List;
import java.util.Locale;
import java.util.HashMap;
import java.util.Map;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import java.util.zip.GZIPInputStream;

/** Offline CI gate for completed pauses in HotSpot unified GC logs. */
public final class GcPauseGate {
    private static final String USAGE = "Usage: java src/GcPauseGate.java LOG|- [--append LOG]... [--dedupe-exact-overlap] [--p95-ms BUDGET] [--baseline LOG [--baseline-append LOG]... [--baseline-dedupe-exact-overlap] [--baseline-min-pauses N] [--max-p95-increase-ms MS] [--baseline-slowest N]] [--slowest N] [--min-pauses N] [--show-file-counts] [--require-consistent-pid | --require-consistent-jvm] [--json]";
    // A [gc,start] or [gc,phases] entry is not a completed pause. Tags can be padded.
    private static final Pattern PAUSE = Pattern.compile(
        "^(?:\\[[^\\]]+\\])*\\[gc\\s*\\](?:\\[[^\\]]+\\])*\\s+GC\\((\\d+)\\)\\s+Pause\\s+(.+)$");
    private static final Pattern END = Pattern.compile("\\s(\\d+(?:\\.\\d+)?)ms\\s*$");
    private static final String PID_AND_TAGS =
        "\\[(?<pid>[1-9][0-9]*)\\](?:\\[(?:trace|debug|info|warning|error)\\s*\\])?\\[gc\\s*\\]";
    private static final Pattern PID = Pattern.compile("^" + PID_AND_TAGS);
    // HotSpot emits uptime before hostname and PID, regardless of the order in -Xlog.
    private static final Pattern HOST_AND_PID = Pattern.compile(
        "^(?:\\[(?<uptime>[0-9]+(?:\\.[0-9]{3}s|ms))\\])?\\[(?<hostname>[A-Za-z0-9_.-]+)\\]" + PID_AND_TAGS);

    static final class Pause {
        final String gcId;
        final int line;
        final BigDecimal duration;
        final String text, source;
        final int fileOrder;
        Pause(String gcId, int line, BigDecimal duration, String text, String source, int fileOrder) {
            this.gcId = gcId;
            this.line = line;
            this.duration = duration;
            this.text = text;
            this.source = source;
            this.fileOrder = fileOrder;
        }
    }

    static List<Pause> readPauses(BufferedReader reader) throws IOException {
        return readPauses(reader, false);
    }

    private static List<Pause> readPauses(BufferedReader reader, boolean allowEmpty) throws IOException {
        List<Pause> samples = new ArrayList<>();
        int line = 0;
        for (String text; (text = reader.readLine()) != null;) {
            line++;
            Matcher pause = PAUSE.matcher(text);
            if (!pause.matches()) continue;
            Matcher end = END.matcher(pause.group(2));
            if (!end.find()) throw new IllegalArgumentException("line " + line
                    + ": GC pause summary has no final duration in ms; check the input or log format");
            samples.add(new Pause(pause.group(1), line, new BigDecimal(end.group(1)), text, null, 0));
        }
        if (!allowEmpty && samples.isEmpty()) throw new IllegalArgumentException(
                "no completed GC pauses found; expected unified logs with the [gc] tag");
        samples.sort(Comparator.comparing((Pause p) -> p.duration).thenComparingInt(p -> p.line));
        return samples;
    }

    static BigDecimal rank(List<Pause> sorted, int percentile) {
        int index = (int) ((percentile * (long) sorted.size() + 99) / 100) - 1;
        return sorted.get(index).duration;
    }

    private static final class FileCount {
        final String file;
        final int kept, skipped;
        FileCount(String file, int kept, int skipped) {
            this.file = file;
            this.kept = kept;
            this.skipped = skipped;
        }
    }

    private static final class Sample {
        final List<Pause> pauses;
        final int skipped;
        final List<FileCount> fileCounts;
        Sample(List<Pause> pauses, List<FileCount> fileCounts) {
            this.pauses = pauses;
            this.fileCounts = fileCounts;
            this.skipped = fileCounts.stream().mapToInt(c -> c.skipped).sum();
        }
    }

    private static List<Pause> readLog(String file, boolean allowEmpty) throws IOException {
        if (file.equals("-")) {
            try (BufferedReader reader = new BufferedReader(new InputStreamReader(System.in, StandardCharsets.UTF_8))) {
                return readPauses(reader, allowEmpty);
            }
        }
        Path path = Path.of(file);
        if (file.toLowerCase(Locale.ROOT).endsWith(".gz")) {
            try (InputStream raw = Files.newInputStream(path);
                 GZIPInputStream gzip = new GZIPInputStream(raw);
                 BufferedReader reader = new BufferedReader(new InputStreamReader(gzip, StandardCharsets.UTF_8.newDecoder()))) {
                return readPauses(reader, allowEmpty);
            } catch (IOException problem) {
                throw new IOException(file + ": cannot read gzip log: " + problem.getMessage(), problem);
            }
        }
        try (BufferedReader reader = Files.newBufferedReader(path, StandardCharsets.UTF_8)) {
            return readPauses(reader, allowEmpty);
        }
    }

    private static Sample readSample(String file, List<String> additional, boolean dedupe) throws IOException {
        if (additional.isEmpty()) {
            List<Pause> pauses = readLog(file, false);
            return new Sample(pauses, List.of(new FileCount(file, pauses.size(), 0)));
        }
        if (file.equals("-")) throw new IllegalArgumentException("stdin cannot be combined with --append");
        List<String> files = new ArrayList<>();
        files.add(file);
        files.addAll(additional);
        List<Pause> combined = new ArrayList<>();
        Map<String, Integer> priorCounts = new HashMap<>();
        List<FileCount> fileCounts = new ArrayList<>();
        for (int i = 0; i < files.size(); i++) {
            String source = files.get(i);
            for (int j = 0; j < i; j++)
                if (Files.isSameFile(Path.of(source), Path.of(files.get(j))))
                    throw new IllegalArgumentException("same log file supplied more than once: " + source);
            {
                List<Pause> fragment;
                try { fragment = readLog(source, true); }
                catch (IllegalArgumentException problem) {
                    throw new IllegalArgumentException(source + ": " + problem.getMessage(), problem);
                }
                Map<String, Integer> fragmentCounts = new HashMap<>();
                int kept = 0;
                for (Pause p : fragment) {
                    int earlier = priorCounts.getOrDefault(p.text, 0);
                    if (!dedupe && earlier > 0)
                        throw new IllegalArgumentException(source + ": line " + p.line
                                + ": duplicate pause summary across input files; remove overlapping fragments");
                    // Match occurrences, not just strings: never reduce the count below
                    // the highest multiplicity present in a single fragment.
                    if (fragmentCounts.merge(p.text, 1, Integer::sum) <= earlier) {
                        continue;
                    }
                    combined.add(new Pause(p.gcId, p.line, p.duration, p.text, source, i));
                    kept++;
                }
                fileCounts.add(new FileCount(source, kept, fragment.size() - kept));
                fragmentCounts.forEach((line, count) -> priorCounts.merge(line, count, Math::max));
            }
        }
        if (combined.isEmpty()) throw new IllegalArgumentException("no completed GC pauses found in supplied logs");
        combined.sort(Comparator.comparing((Pause p) -> p.duration).thenComparingInt(p -> p.fileOrder).thenComparingInt(p -> p.line));
        return new Sample(combined, fileCounts);
    }

    private static final class JvmOrigin {
        final String hostname, pid;
        JvmOrigin(String hostname, String pid) {
            this.hostname = hostname;
            this.pid = pid;
        }
        String label() { return hostname == null ? pid : hostname + ":" + pid; }
    }

    private static JvmOrigin pauseOrigin(Pause pause, String defaultFile, boolean requireHostname) {
        Matcher match = (requireHostname ? HOST_AND_PID : PID).matcher(pause.text);
        if (!match.find())
            throw new IllegalArgumentException(pauseLocation(pause, defaultFile) + (requireHostname
                    ? ": expected hostname and PID decorations; use HotSpot decorators hostname,pid,level,tags or hostname,pid,tags (optional uptime or uptimemillis)"
                    : ": expected a PID decoration; use HotSpot decorators pid,level,tags or pid,tags"));
        return new JvmOrigin(requireHostname ? match.group("hostname") : null, match.group("pid"));
    }

    private static String pauseLocation(Pause pause, String defaultFile) {
        return (pause.source == null ? defaultFile : pause.source) + ": line " + pause.line;
    }

    private static JvmOrigin consistentOrigin(Sample sample, String defaultFile, boolean requireHostname) {
        Pause first = sample.pauses.stream().min(Comparator.comparingInt((Pause p) -> p.fileOrder)
                .thenComparingInt(p -> p.line)).orElseThrow();
        JvmOrigin expected = pauseOrigin(first, defaultFile, requireHostname);
        for (Pause pause : sample.pauses) {
            JvmOrigin actual = pauseOrigin(pause, defaultFile, requireHostname);
            if (!expected.pid.equals(actual.pid) || (requireHostname && !expected.hostname.equals(actual.hostname))) throw new IllegalArgumentException(pauseLocation(pause, defaultFile)
                    + (requireHostname ? ": mixed JVM origins: expected " : ": mixed JVM PIDs: expected ")
                    + expected.label() + ", found " + actual.label());
        }
        return expected;
    }

    private static void writeOriginJson(PrintStream out, JvmOrigin origin) {
        if (origin == null) return;
        out.print(",\"pid\":" + jsonString(origin.pid));
        if (origin.hostname != null) out.print(",\"hostname\":" + jsonString(origin.hostname));
    }

    private static String jsonString(String text) {
        StringBuilder result = new StringBuilder("\"");
        for (char c : text.toCharArray()) {
            if (c == '\\' || c == '"') result.append('\\').append(c);
            else if (c < 32) result.append(String.format("\\u%04x", (int) c));
            else result.append(c);
        }
        return result.append('"').toString();
    }

    private static List<Pause> slowest(List<Pause> pauses, int count) {
        List<Pause> ranked = new ArrayList<>(pauses);
        ranked.sort(Comparator.comparing((Pause p) -> p.duration).reversed()
                .thenComparingInt(p -> p.fileOrder).thenComparingInt(p -> p.line));
        return ranked.subList(0, Math.min(count, ranked.size()));
    }

    private static void writeSlowestJson(PrintStream out, List<Pause> pauses, String defaultFile) {
        out.print(",\"slowest\":[");
        for (int i = 0; i < pauses.size(); i++) {
            Pause p = pauses.get(i);
            out.printf("%s{\"gc_id\":\"%s\",\"line\":%d,\"duration_ms\":%s",
                    i == 0 ? "" : ",", p.gcId, p.line, p.duration);
            String source = p.source == null ? defaultFile : p.source;
            if (source != null) out.print(",\"file\":" + jsonString(source));
            Matcher origin = HOST_AND_PID.matcher(p.text);
            if (origin.find() && origin.group("uptime") != null)
                out.print(",\"uptime\":" + jsonString(origin.group("uptime")));
            out.print("}");
        }
        out.print("]");
    }

    private static String uptimeSuffix(Pause pause) {
        Matcher origin = HOST_AND_PID.matcher(pause.text);
        return origin.find() && origin.group("uptime") != null ? " | uptime " + origin.group("uptime") : "";
    }

    private static void writeSlowestText(PrintStream out, List<Pause> pauses, String label, String defaultFile) {
        for (Pause p : pauses) {
            String source = p.source == null ? defaultFile : p.source;
            out.printf("%s | GC(%s) | line %d | %s ms%s%n", label, p.gcId, p.line, p.duration,
                    (source == null ? "" : " | file " + source) + uptimeSuffix(p));
        }
    }

    private static void writeFileCountsJson(PrintStream out, List<FileCount> counts) {
        out.print(",\"file_counts\":[");
        for (int i = 0; i < counts.size(); i++) {
            FileCount c = counts.get(i);
            out.printf("%s{\"file\":%s,\"pauses\":%d,\"skipped_duplicate_pauses\":%d}",
                    i == 0 ? "" : ",", jsonString(c.file), c.kept, c.skipped);
        }
        out.print("]");
    }

    private static void writeFileCountsText(PrintStream out, List<FileCount> counts, String label) {
        for (FileCount c : counts)
            out.printf("%s | %s | %d kept | %d duplicate pauses skipped%n",
                    label, jsonString(c.file), c.kept, c.skipped);
    }

    static int run(String[] args, PrintStream out, PrintStream err) {
        if (args.length == 0) { err.println(USAGE); return 2; }
        if (args.length == 1 && args[0].equals("--help")) { out.println(USAGE); return 0; }
        try {
            String file = null;
            List<String> additional = new ArrayList<>();
            String baselineFile = null;
            List<String> baselineAdditional = new ArrayList<>();
            BigDecimal budget = null;
            BigDecimal increaseLimit = null;
            boolean json = false;
            boolean showFileCounts = false;
            boolean requireConsistentPid = false, requireConsistentJvm = false;
            boolean dedupe = false;
            boolean baselineDedupe = false;
            Integer slowestCount = null;
            Integer baselineSlowestCount = null;
            Integer minimumPauses = null;
            Integer baselineMinimumPauses = null;
            for (int i = 0; i < args.length; i++) {
                String a = args[i];
                if (a.equals("--json") && !json) json = true;
                else if (a.equals("--show-file-counts") && !showFileCounts) showFileCounts = true;
                else if (a.equals("--require-consistent-pid") && !requireConsistentPid) requireConsistentPid = true;
                else if (a.equals("--require-consistent-jvm") && !requireConsistentJvm) requireConsistentJvm = true;
                else if (a.equals("--dedupe-exact-overlap") && !dedupe) dedupe = true;
                else if (a.equals("--baseline-dedupe-exact-overlap") && !baselineDedupe) baselineDedupe = true;
                else if ((a.equals("--append") || a.equals("--baseline-append")) && i + 1 < args.length) {
                    String next = args[++i];
                    if (next.startsWith("-")) throw new IllegalArgumentException(a + " expects a log file, not stdin or another option");
                    (a.equals("--append") ? additional : baselineAdditional).add(next);
                }
                else if (a.equals("--min-pauses") && minimumPauses == null && i + 1 < args.length) {
                    String n = args[++i];
                    if (!n.matches("[0-9]+")) throw new IllegalArgumentException("--min-pauses expects a positive integer");
                    minimumPauses = Integer.valueOf(n);
                    if (minimumPauses < 1) throw new IllegalArgumentException("--min-pauses expects a positive integer");
                }
                else if (a.equals("--baseline-min-pauses") && baselineMinimumPauses == null && i + 1 < args.length) {
                    String n = args[++i];
                    if (!n.matches("[0-9]+")) throw new IllegalArgumentException("--baseline-min-pauses expects a positive integer");
                    baselineMinimumPauses = Integer.valueOf(n);
                    if (baselineMinimumPauses < 1)
                        throw new IllegalArgumentException("--baseline-min-pauses expects a positive integer");
                }
                else if (((a.equals("--slowest") && slowestCount == null) ||
                          (a.equals("--baseline-slowest") && baselineSlowestCount == null)) && i + 1 < args.length) {
                    String n = args[++i];
                    if (!n.matches("[0-9]+")) throw new IllegalArgumentException(a + " expects a positive integer");
                    int count = Integer.parseInt(n);
                    if (count < 1) throw new IllegalArgumentException(a + " expects a positive integer");
                    if (a.equals("--slowest")) slowestCount = count;
                    else baselineSlowestCount = count;
                }
                else if (a.equals("--baseline") && baselineFile == null && i + 1 < args.length) {
                    baselineFile = args[++i];
                    if (baselineFile.startsWith("-")) throw new IllegalArgumentException(
                            "--baseline expects a log file, not stdin or another option");
                }
                else if (((a.equals("--p95-ms") && budget == null) ||
                          (a.equals("--max-p95-increase-ms") && increaseLimit == null)) && i + 1 < args.length) {
                    String n = args[++i];
                    if (!n.matches("[0-9]+(?:\\.[0-9]+)?")) throw new IllegalArgumentException(
                            a + " expects a non-negative number of milliseconds");
                    if (a.equals("--p95-ms")) budget = new BigDecimal(n);
                    else increaseLimit = new BigDecimal(n);
                } else if (file == null && (!a.startsWith("-") || a.equals("-"))) file = a;
                else throw new IllegalArgumentException(USAGE);
            }
            if (file == null) throw new IllegalArgumentException(USAGE);
            if (baselineFile == null && !baselineAdditional.isEmpty())
                throw new IllegalArgumentException("--baseline-append requires --baseline");
            if (dedupe && additional.isEmpty())
                throw new IllegalArgumentException("--dedupe-exact-overlap requires --append");
            if (baselineDedupe && (baselineFile == null || baselineAdditional.isEmpty()))
                throw new IllegalArgumentException("--baseline-dedupe-exact-overlap requires --baseline and --baseline-append");
            if (baselineMinimumPauses != null && baselineFile == null)
                throw new IllegalArgumentException("--baseline-min-pauses requires --baseline");
            if (increaseLimit != null && baselineFile == null)
                throw new IllegalArgumentException("--max-p95-increase-ms requires --baseline");
            if (baselineSlowestCount != null && baselineFile == null)
                throw new IllegalArgumentException("--baseline-slowest requires --baseline");
            if (requireConsistentPid && requireConsistentJvm)
                throw new IllegalArgumentException("choose --require-consistent-pid or --require-consistent-jvm, not both");
            boolean checkOrigin = requireConsistentPid || requireConsistentJvm;
            {
                Sample sample = readSample(file, additional, dedupe);
                JvmOrigin origin = checkOrigin ? consistentOrigin(sample, file, requireConsistentJvm) : null;
                List<Pause> s = sample.pauses;
                if (minimumPauses != null && s.size() < minimumPauses)
                    throw new IllegalArgumentException("insufficient completed pauses: observed " + s.size()
                            + ", required " + minimumPauses + "; collect more representative data before gating p95");
                Sample baseline = baselineFile == null ? null : readSample(baselineFile, baselineAdditional, baselineDedupe);
                JvmOrigin baselineOrigin = checkOrigin && baseline != null
                        ? consistentOrigin(baseline, baselineFile, requireConsistentJvm) : null;
                if (baselineMinimumPauses != null && baseline.pauses.size() < baselineMinimumPauses)
                    throw new IllegalArgumentException("insufficient completed baseline pauses: observed "
                            + baseline.pauses.size() + ", required " + baselineMinimumPauses);
                BigDecimal p50 = rank(s, 50), p95 = rank(s, 95), max = s.get(s.size() - 1).duration;
                List<Pause> slowest = slowestCount == null ? List.of() : slowest(s, slowestCount);
                List<Pause> baselineSlowest = baselineSlowestCount == null ? List.of()
                        : slowest(baseline.pauses, baselineSlowestCount);
                BigDecimal baselineP95 = baseline == null ? null : rank(baseline.pauses, 95);
                BigDecimal delta = baseline == null ? null : p95.subtract(baselineP95);
                boolean fail = budget != null && p95.compareTo(budget) > 0;
                boolean regressed = increaseLimit != null && delta.compareTo(increaseLimit) > 0;
                String status = budget == null ? "observed" : fail ? "over_budget" : "within_budget";
                String regressionStatus = regressed ? "regressed" : "within_limit";
                if (json) {
                    out.printf("{\"pauses\":%d,\"p50_ms\":%s,\"p95_ms\":%s,\"max_ms\":%s,"
                            + "\"budget_p95_ms\":%s,\"status\":\"%s\"", s.size(), p50, p95, max, budget, status);
                    if (!additional.isEmpty()) out.printf(",\"input_files\":%d", additional.size() + 1);
                    if (dedupe) out.printf(",\"skipped_duplicate_pauses\":%d", sample.skipped);
                    if (showFileCounts) writeFileCountsJson(out, sample.fileCounts);
                    writeOriginJson(out, origin);
                    if (baseline != null) {
                        out.printf(",\"baseline\":{\"pauses\":%d,\"p95_ms\":%s,\"delta_p95_ms\":%s",
                                baseline.pauses.size(), baselineP95, delta);
                        if (!baselineAdditional.isEmpty())
                            out.printf(",\"input_files\":%d", baselineAdditional.size() + 1);
                        if (baselineDedupe)
                            out.printf(",\"skipped_duplicate_pauses\":%d", baseline.skipped);
                        if (baselineMinimumPauses != null)
                            out.printf(",\"min_pauses\":%d", baselineMinimumPauses);
                        if (increaseLimit != null)
                            out.printf(",\"max_p95_increase_ms\":%s,\"regression_status\":\"%s\"",
                                    increaseLimit, regressionStatus);
                        if (baselineSlowestCount != null) writeSlowestJson(out, baselineSlowest, baselineFile);
                        if (showFileCounts) writeFileCountsJson(out, baseline.fileCounts);
                        writeOriginJson(out, baselineOrigin);
                        out.print("}");
                    }
                    if (slowestCount != null) writeSlowestJson(out, slowest, null);
                    out.println("}");
                } else {
                    out.printf("%d pauses | p50 %s ms | p95 %s ms | max %s ms | %s%s",
                            s.size(), p50, p95, max, status, budget == null ? "" : " (p95 budget " + budget + " ms)");
                    if (baseline != null) {
                        out.printf(" | baseline %d pauses, p95 %s ms", baseline.pauses.size(), baselineP95);
                        if (!baselineAdditional.isEmpty())
                            out.printf(" (%d files)", baselineAdditional.size() + 1);
                        if (baselineDedupe)
                            out.printf(" | %d baseline duplicate pauses skipped", baseline.skipped);
                        if (baselineMinimumPauses != null)
                            out.printf(" | baseline minimum %d pauses", baselineMinimumPauses);
                        out.printf(" | delta p95 %s ms", delta);
                        if (increaseLimit != null)
                            out.printf(" | p95 increase %s (limit %s ms)", regressionStatus, increaseLimit);
                    }
                    if (!additional.isEmpty()) out.printf(" | %d input files", additional.size() + 1);
                    if (dedupe) out.printf(" | %d duplicate pauses skipped", sample.skipped);
                    if (origin != null) out.printf(" | JVM %s %s", requireConsistentJvm ? "origin" : "PID", origin.label());
                    if (baselineOrigin != null) out.printf(" | baseline JVM %s %s", requireConsistentJvm ? "origin" : "PID", baselineOrigin.label());
                    out.println();
                    writeSlowestText(out, slowest, "slowest", null);
                    writeSlowestText(out, baselineSlowest, "baseline slowest", baselineFile);
                    if (showFileCounts) {
                        writeFileCountsText(out, sample.fileCounts, "input file");
                        if (baseline != null) writeFileCountsText(out, baseline.fileCounts, "baseline file");
                    }
                }
                return fail || regressed ? 1 : 0;
            }
        } catch (IOException | IllegalArgumentException problem) {
            err.println("gc-pause-gate: " + problem.getMessage());
            return 2;
        }
    }

    public static void main(String[] args) { System.exit(run(args, System.out, System.err)); }
}
