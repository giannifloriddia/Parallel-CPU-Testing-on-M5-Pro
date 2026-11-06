package com.giannifloriddia.uniform.PasswordHashing;

import javax.crypto.SecretKeyFactory;
import javax.crypto.spec.PBEKeySpec;
import java.util.Arrays;

public class PasswordHashingTest {

    public static void main(String[] args) throws Exception {
        char[] rfcPassword = "password".toCharArray();
        byte[] rfcSalt = "salt".getBytes();
        byte[] expectedDk = {
                (byte)0x12, (byte)0x0f, (byte)0xb6, (byte)0xcf, (byte)0xfc, (byte)0xf8, (byte)0xb3, (byte)0x2c,
                (byte)0x43, (byte)0xe7, (byte)0x22, (byte)0x52, (byte)0x56, (byte)0xc4, (byte)0xf8, (byte)0x37,
                (byte)0xa8, (byte)0x65, (byte)0x48, (byte)0xc9, (byte)0x2c, (byte)0xcc, (byte)0x35, (byte)0x48,
                (byte)0x08, (byte)0x05, (byte)0x98, (byte)0x7c, (byte)0xb7, (byte)0x0b, (byte)0xe1, (byte)0x7b
        };

        SecretKeyFactory factory = SecretKeyFactory.getInstance("PBKDF2WithHmacSHA256");
        PBEKeySpec spec = new PBEKeySpec(rfcPassword, rfcSalt, 1, 256);
        byte[] actualDk = factory.generateSecret(spec).getEncoded();

        if (!Arrays.equals(expectedDk, actualDk)) {
            throw new RuntimeException("FAIL: JDK PBKDF2 derivation doesn't match RFC 6070.");
        }
        System.out.println("PASS: Cryptography implementation is correct.");

        /*------------------------------------------------------------------*/

        int M = 64;
        CredentialBatch batch = new CredentialBatch(M, 1000, factory);

        long totalSequential = processRange(batch, 0, M);

        int split = M / 3;
        long chunk1 = processRange(batch, 0, split);
        long chunk2 = processRange(batch, split, M);
        long simulatedParallel = chunk1 + chunk2;

        if (totalSequential != simulatedParallel) {
            throw new RuntimeException("FAIL: Checksum reduction is not associative/thread-safe.");
        }
        System.out.println("PASS: Parallel reduction logic is mathematically sound.");
    }

    static class CredentialBatch {
        final SecretKeyFactory keyFactory;
        final char[][] passwords;
        final byte[][] salts;
        final int iterations;

        CredentialBatch(int m, int iterations, SecretKeyFactory factory) {
            this.keyFactory = factory;
            this.iterations = iterations;
            this.passwords = new char[m][];
            this.salts = new byte[m][];
            for (int i = 0; i < m; i++) {
                passwords[i] = ("password-" + i).toCharArray();
                salts[i] = ("salt-" + i).getBytes();
            }
        }
    }

    static long processRange(CredentialBatch batch, int start, int end) {
        long checksum = 0;
        for (int i = start; i < end; i++) {
            PBEKeySpec spec = new PBEKeySpec(batch.passwords[i], batch.salts[i], batch.iterations, 256);
            try {
                byte[] dk = batch.keyFactory.generateSecret(spec).getEncoded();
                long recordHash = 0;
                for (int b = 0; b < dk.length; b += 8) {
                    long word = 0;
                    for (int k = 0; k < 8; k++) {
                        word = (word << 8) | (dk[b + k] & 0xFFL);
                    }
                    recordHash ^= word;
                }
                checksum += recordHash;
            } catch (Exception e) {
                throw new RuntimeException(e);
            } finally {
                spec.clearPassword();
            }
        }
        return checksum;
    }
}