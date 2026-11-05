package com.giannifloriddia.uniform.matrixMultiplication;

import com.giannifloriddia.WorkloadBenchmark;
import org.openjdk.jmh.annotations.Level;
import org.openjdk.jmh.annotations.Param;
import org.openjdk.jmh.annotations.Setup;
import java.util.concurrent.ThreadLocalRandom;

public class MatrixMultiplication extends WorkloadBenchmark {

    @Param({"1024"})
    private int N;

    @Param({"32"})
    private int chunkSize;

    private double[][] A;
    private double[][] B;
    private double[][] C;

    @Setup(Level.Trial)
    public void setupData() {
        ThreadLocalRandom r = ThreadLocalRandom.current();

        A = new double[N][N];
        B = new double[N][N];
        C = new double[N][N];

        for (int i = 0; i < N; i++) {
            for (int j = 0; j < N; j++) {
                A[i][j] = r.nextInt(2, 100);
                B[i][j] = r.nextInt(2, 100);
            }
        }
    }

    @Override
    protected int getTotalWorkUnits() {
        return N;
    }

    @Override
    protected int getChunkSize() {
        return chunkSize;
    }

    @Override
    protected long processRange(int start, int end) {
        long checksum = 0;

        for (int i = start; i < end; i++) {
            for (int j = 0; j < N; j++) {
                double sum = 0.0;
                for (int k = 0; k < N; k++) {
                    sum += A[i][k] * B[k][j];
                }
                C[i][j] = sum;
                checksum += (long) sum;
            }
        }

        return checksum;
    }
}