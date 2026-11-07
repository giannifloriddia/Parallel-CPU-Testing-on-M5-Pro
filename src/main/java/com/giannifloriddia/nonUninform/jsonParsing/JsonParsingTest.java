package com.giannifloriddia.nonUninform.jsonParsing;

import java.util.Random;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

public class JsonParsingTest {

    public static void main(String[] args) {
        Pattern pattern = Pattern.compile("\"email\"\\s*:\\s*\"([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\\.[a-zA-Z]{2,6})\"");
        String sampleJson = "{\"status\": \"ok\", \"email\": \"test@test.com\"}";
        Matcher sampleMatcher = pattern.matcher(sampleJson);

        if (!sampleMatcher.find() || !"test@test.com".equals(sampleMatcher.group(1))) {
            throw new RuntimeException("FAIL: Regex failed to extract email from test JSON payload.");
        }
        System.out.println("PASS: Regex email extraction logic is correct.");

        /*------------------------------------------------------------------*/

        int totalStrings = 500;
        DatasetBatch batch = new DatasetBatch(totalStrings, pattern, 42);

        long totalSequential = processRange(batch, 0, totalStrings);

        int split = totalStrings / 3;
        long chunk1 = processRange(batch, 0, split);
        long chunk2 = processRange(batch, split, totalStrings);
        long simulatedParallel = chunk1 + chunk2;

        if (totalSequential != simulatedParallel) {
            throw new RuntimeException("FAIL: Checksum reduction is not associative/thread-safe.");
        }
        System.out.println("PASS: Parallel reduction logic is mathematically sound.");
        System.out.println("Total checksum verified: " + totalSequential);
    }

    static class DatasetBatch {
        final String[] dataset;
        final Pattern emailPattern;

        DatasetBatch(int totalStrings, Pattern emailPattern, long seed) {
            this.emailPattern = emailPattern;
            this.dataset = new String[totalStrings];
            Random rand = new Random(seed);

            for (int i = 0; i < totalStrings; i++) {
                if (rand.nextDouble() < 0.10) {
                    dataset[i] = generateMassivePayload(rand, 100);
                } else {
                    dataset[i] = "{\"status\": \"ok\", \"email\": \"test@test.com\"}";
                }
            }
        }

        private String generateMassivePayload(Random rand, int fields) {
            StringBuilder sb = new StringBuilder();
            sb.append("{");
            for (int i = 0; i < fields; i++) {
                sb.append("\"field").append(i).append("\": \"value").append(rand.nextInt()).append("\", ");
                if (i % 100 == 0) {
                    sb.append("\"email\": \"user").append(i).append("@heavyload.com\", ");
                }
            }
            sb.append("\"status\": \"done\"}");
            return sb.toString();
        }
    }

    static long processRange(DatasetBatch batch, int start, int end) {
        long checksum = 0;
        for (int i = start; i < end; i++) {
            String target = batch.dataset[i];
            Matcher matcher = batch.emailPattern.matcher(target);
            while (matcher.find()) {
                checksum += matcher.group(1).length();
            }
        }
        return checksum;
    }
}
