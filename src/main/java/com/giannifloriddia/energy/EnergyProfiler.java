package com.giannifloriddia.energy;

import org.openjdk.jmh.infra.BenchmarkParams;
import org.openjdk.jmh.infra.IterationParams;
import org.openjdk.jmh.results.AggregationPolicy;
import org.openjdk.jmh.results.IterationResult;
import org.openjdk.jmh.results.Result;
import org.openjdk.jmh.results.ScalarResult;
import org.openjdk.jmh.profile.InternalProfiler;
import org.openjdk.jmh.runner.IterationType;

import javax.xml.parsers.DocumentBuilder;
import javax.xml.parsers.DocumentBuilderFactory;
import java.io.ByteArrayInputStream;
import java.nio.charset.StandardCharsets;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.Collection;
import java.util.Collections;
import java.util.List;

/**
 * JMH profiler that measures CPU power/energy during the measurement phase of
 * every benchmark trial, using macOS powermetrics (Apple Silicon).
 *
 * Usage (needs the passwordless-sudo rule for /usr/bin/powermetrics):
 *
 *   java -jar benchmarks.jar "jsonParsing" \
 *        -prof com.giannifloriddia.energy.EnergyProfiler \
 *        -rf json -rff results.json
 *
 * Around every measurement iteration the profiler starts a
 * `powermetrics --samplers cpu_power -i 250 -f plist` capture, parses the
 * samples as they arrive (powermetrics writes one XML plist per sample,
 * NUL-separated), and reports a per-iteration secondary result:
 *
 *   ·energy.power  (W)   mean CPU power during the measurement iterations
 *
 * The warmup phase is excluded (power is a rate, so steady-state power during
 * measurement is representative). JMH aggregates the per-iteration values
 * into the trial and benchmark results like any other secondary metric, and
 * exports them in the JSON. Energy per operation is then simply
 * P_mean * t_op (computed by the analysis step, since it needs the primary
 * result too).
 *
 * Notes:
 *  - powermetrics samples whole-system CPU power; trials run isolated, so the
 *    capture is that trial's power. Keep the machine otherwise quiet.
 *  - Samples are attributed to iterations by arrival order; boundary samples
 *    slop over by at most one 250 ms sample and average out over iterations.
 */
public class EnergyProfiler implements InternalProfiler {

    private static final String POWERMETRICS = "/usr/bin/powermetrics";
    private static final int SAMPLE_INTERVAL_MS = 250;
    private static final String RESULT_LABEL = "energy.power";

    private final Object lock = new Object();

    private Process meter;
    private Path captureFile;
    private long parseCursor;
    private int measIterationsSeen;
    private int expectedMeasIterations = -1;
    private boolean warnedNoPower;

    public EnergyProfiler() {
        Runtime.getRuntime().addShutdownHook(new Thread(this::stopMeter,
                "jmh-energy-profiler-shutdown"));
    }

    /** For -prof name(arg) forms; args ignored for now. */
    public EnergyProfiler(String args) {
        this();
    }

    @Override
    public String getDescription() {
        return "CPU power/energy via macOS powermetrics (Apple Silicon). "
                + "Reports mean CPU power (W) during measurement iterations.";
    }

    @Override
    public void beforeIteration(BenchmarkParams benchmarkParams, IterationParams params) {
        synchronized (lock) {
            if (params.getType() == IterationType.MEASUREMENT && meter == null) {
                expectedMeasIterations = params.getCount();
                measIterationsSeen = 0;
                startMeter();
            }
        }
    }

    @Override
    public Collection<? extends Result> afterIteration(BenchmarkParams benchmarkParams,
                                                       IterationParams params,
                                                       IterationResult result) {
        if (params.getType() != IterationType.MEASUREMENT) {
            return Collections.emptyList();
        }
        synchronized (lock) {
            boolean last = expectedMeasIterations >= 0
                    && measIterationsSeen + 1 >= expectedMeasIterations;
            if (last) {
                stopMeter(); // flushes remaining samples, then parse everything
            }

            List<Double> powers = parseNewSamples();
            measIterationsSeen++;

            // temp file cleanup, after the final parse
            if (last && captureFile != null) {
                try {
                    Files.deleteIfExists(captureFile);
                } catch (IOException ignored) {
                }
                captureFile = null;
            }

            List<ScalarResult> out = new ArrayList<ScalarResult>(2);
            out.add(new ScalarResult("energy.samples", powers.size(), "samples", AggregationPolicy.AVG));
            if (powers.isEmpty()) {
                return out;
            }
            double mean = 0;
            for (double p : powers) {
                mean += p;
            }
            mean /= powers.size();
            mean /= 1000.0; // powermetrics reports cpu_power in mW
            out.add(new ScalarResult(RESULT_LABEL, mean, "W", AggregationPolicy.AVG));
            return out;
        }
    }

    // ------------------------------------------------------------------

    private void startMeter() {
        try {
            captureFile = Files.createTempFile("jmh-energy-", ".plist");
            parseCursor = 0;
            ProcessBuilder pb = new ProcessBuilder(
                    "sudo", "-n", POWERMETRICS,
                    "--samplers", "cpu_power",
                    "-i", String.valueOf(SAMPLE_INTERVAL_MS),
                    "-f", "plist",
                    "-o", captureFile.toString());
            pb.inheritIO();
            meter = pb.start();
        } catch (IOException | RuntimeException e) {
            System.err.println("[energy-profiler] could not start powermetrics: " + e);
            System.err.println("[energy-profiler] is the sudoers rule installed? "
                    + "See power-harness/README.md, section V0.");
            meter = null;
        }
    }

    private void stopMeter() {
        if (meter != null) {
            meter.destroy(); // SIGTERM -> powermetrics flushes and exits cleanly
            try {
                meter.waitFor();
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
            }
            if (meter.isAlive()) {
                meter.destroyForcibly();
            }
            meter = null;
        }
    }

    /**
     * Parses complete samples appended to the capture file since the last
     * call. powermetrics -f plist writes one XML plist per sample separated
     * by NUL bytes; only text up to the last NUL is complete.
     */
    private List<Double> parseNewSamples() {
        List<Double> out = new ArrayList<Double>();
        if (captureFile == null) {
            return out;
        }
        byte[] data;
        try {
            data = java.nio.file.Files.readAllBytes(captureFile);
        } catch (IOException e) {
            return out;
        }
        if (data.length <= parseCursor) {
            return out;
        }
        // find last complete boundary (last NUL)
        int lastBoundary = -1;
        for (int i = data.length - 1; i >= parseCursor; i--) {
            if (data[i] == 0) {
                lastBoundary = i;
                break;
            }
        }
        if (lastBoundary < 0) {
            return out;
        }
        byte[] chunk = java.util.Arrays.copyOfRange(data, (int) parseCursor, lastBoundary);
        parseCursor = lastBoundary + 1;
        String text = new String(chunk, StandardCharsets.UTF_8);
        // split into individual <plist> documents
        String[] parts = text.split("</plist>");
        for (String part : parts) {
            int start = part.indexOf("<plist");
            if (start < 0) {
                continue;
            }
            String doc = part.substring(start) + "</plist>";
            Double p = extractCpuPower(doc);
            if (p != null) {
                out.add(p);
            }
        }
        if (out.isEmpty() && !warnedNoPower) {
            warnedNoPower = true;
            System.err.println("[energy-profiler] parsed samples but found no "
                    + "processor/cpu_power values (unexpected plist format?)");
        }
        return out;
    }

    /** Extracts processor.cpu_power (mW) from one XML plist sample. */
    private static Double extractCpuPower(String xml) {
        try {
            // powermetrics plists carry a DOCTYPE pointing at an HTTP DTD;
            // never let the parser try to fetch it (speed + offline safety).
            String stripped = xml.replaceAll("(?i)<!DOCTYPE[^>]*>", "");
            DocumentBuilder db = DBF.newDocumentBuilder();
            org.w3c.dom.Document doc = db.parse(new ByteArrayInputStream(
                    stripped.getBytes(StandardCharsets.UTF_8)));
            org.w3c.dom.NodeList dicts = doc.getElementsByTagName("dict");
            if (dicts.getLength() == 0) {
                return null;
            }
            org.w3c.dom.Node processor = dictValue(dicts.item(0), "processor");
            if (processor == null) {
                return null;
            }
            org.w3c.dom.Node cpu = dictValue(processor, "cpu_power");
            if (cpu == null) {
                return null;
            }
            String v = cpu.getTextContent().trim();
            return v.isEmpty() ? null : Double.parseDouble(v);
        } catch (Exception e) {
            return null;
        }
    }

    private static final DocumentBuilderFactory DBF = newFactory();

    private static DocumentBuilderFactory newFactory() {
        DocumentBuilderFactory dbf = DocumentBuilderFactory.newInstance();
        try {
            dbf.setFeature("http://apache.org/xml/features/nonvalidating/load-external-dtd", false);
        } catch (Exception ignored) {
            // DOCTYPE is stripped anyway; feature is best-effort only
        }
        try {
            dbf.setFeature("http://xml.org/sax/features/external-general-entities", false);
            dbf.setFeature("http://xml.org/sax/features/external-parameter-entities", false);
        } catch (Exception ignored) {
            // ditto
        }
        dbf.setExpandEntityReferences(false);
        return dbf;
    }

    /**
     * In a plist dict, children alternate <key>name</key> and the value node
     * that follows. Returns the value node for the given key, or null.
     */
    private static org.w3c.dom.Node dictValue(org.w3c.dom.Node dict, String key) {
        org.w3c.dom.NodeList children = dict.getChildNodes();
        boolean wantValue = false;
        for (int i = 0; i < children.getLength(); i++) {
            org.w3c.dom.Node n = children.item(i);
            if (n.getNodeType() != org.w3c.dom.Node.ELEMENT_NODE) {
                continue;
            }
            if (wantValue) {
                return n;
            }
            if ("key".equals(n.getNodeName()) && key.equals(n.getTextContent().trim())) {
                wantValue = true;
            }
        }
        return null;
    }
}
