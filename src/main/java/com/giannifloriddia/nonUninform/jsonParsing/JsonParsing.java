package com.giannifloriddia.nonUninform.jsonParsing;

import com.giannifloriddia.WorkloadBenchmark;
import org.openjdk.jmh.annotations.*;
import java.util.Random;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

public class JsonParsing extends WorkloadBenchmark {

    @Param({"10000"})
    private int totalStrings;

    @Param({"64"})
    private int jsonChunkSize;

    private String[] dataset;
    private Pattern emailPattern;

    @Override
    protected int getChunkSize() {
        return jsonChunkSize;
    }

    @Setup(Level.Trial)
    public void setupData() {
        dataset = new String[totalStrings];

        emailPattern = Pattern.compile("\"email\"\\s*:\\s*\"([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\\.[a-zA-Z]{2,6})\"");

        Random rand = new Random(42);

        for (int i = 0; i < totalStrings; i++) {
            if (rand.nextDouble() < 0.10) {
                // 10% of the time, generate a massive, heavy payload
                dataset[i] = generateMassivePayload(rand, 5000);
            } else {
                // 90% of the time, generate a trivial, fast payload
                dataset[i] = "{\"status\": \"ok\", \"email\": \"test@test.com\"}";
            }
        }
    }

    private String generateMassivePayload(Random rand, int fields) {
        StringBuilder sb = new StringBuilder();
        sb.append("{");
        for (int i = 0; i < fields; i++) {
            sb.append("\"field").append(i).append("\": \"value").append(rand.nextInt()).append("\", ");
            // An email every 100 fields
            if (i % 100 == 0) {
                sb.append("\"email\": \"user").append(i).append("@heavyload.com\", ");
            }
        }
        sb.append("\"status\": \"done\"}");
        return sb.toString();
    }

    @Override
    protected int getTotalWorkUnits() {
        return totalStrings;
    }

    @Override
    protected long processRange(int start, int end) {
        long checksum = 0;
        for (int i = start; i < end; i++) {
            String target = dataset[i];
            Matcher matcher = emailPattern.matcher(target);

            while (matcher.find()) {
                checksum += matcher.group(1).length();
            }
        }
        return checksum;
    }
}