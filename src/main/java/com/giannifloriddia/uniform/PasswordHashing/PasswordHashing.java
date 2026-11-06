package com.giannifloriddia.uniform.PasswordHashing;

import com.giannifloriddia.WorkloadBenchmark;
import org.openjdk.jmh.annotations.Level;
import org.openjdk.jmh.annotations.Param;
import org.openjdk.jmh.annotations.Setup;

import javax.crypto.SecretKeyFactory;
import javax.crypto.spec.PBEKeySpec;


public class PasswordHashing extends WorkloadBenchmark {

    @Param({"512"})
    private int M;

    @Param({"10000"})
    private int iterations;

    @Param({"16"})
    private int chunkSize;

    private SecretKeyFactory keyFactory;
    private char[][] passwords;
    private byte[][] salts;

    @Setup(Level.Trial)
    public void setupData() throws Exception {
        keyFactory = SecretKeyFactory.getInstance("PBKDF2WithHmacSHA256");

        passwords = new char[M][];
        salts = new byte[M][];
        for (int i = 0; i < M; i++) {
            passwords[i] = ("password-" + i).toCharArray();
            salts[i] = ("salt-" + i).getBytes();
        }
    }

    @Override
    protected int getTotalWorkUnits() {
        return M;
    }

    @Override
    protected int getChunkSize() {
        return chunkSize;
    }

    @Override
    protected long processRange(int start, int end) {
        long checksum = 0;
        for (int i = start; i < end; i++) {
            PBEKeySpec spec = new PBEKeySpec(passwords[i], salts[i], iterations, 256);
            try {
                byte[] dk = keyFactory.generateSecret(spec).getEncoded();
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
                throw new RuntimeException("PBKDF2 derivation failed for record " + i, e);
            } finally {
                spec.clearPassword();
            }
        }

        return checksum;
    }
}
