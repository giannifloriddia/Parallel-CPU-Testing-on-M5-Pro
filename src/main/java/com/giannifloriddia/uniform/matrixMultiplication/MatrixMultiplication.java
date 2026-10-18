package com.giannifloriddia.uniform.matrixMultiplication;

import com.giannifloriddia.WorkloadBenchmark;
import org.openjdk.jmh.annotations.Level;
import org.openjdk.jmh.annotations.Param;
import org.openjdk.jmh.annotations.Setup;
import java.util.Random;

public class MatrixMultiplication extends WorkloadBenchmark {

    @Param({"1024"})
    private int N;

    @Param({"32"})
    private int chunkSize;

    private double[] A;
    private double[] B;
    private double[] C;

    @Setup(Level.Trial)
    public void setupData() {
        A = new double[N * N];
        B = new double[N * N];
        C = new double[N * N];

        Random rand = new Random(42);

        for (int i = 0; i < N * N; i++) {
            A[i] = rand.nextDouble();
            B[i] = rand.nextDouble();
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
            int rowOffset = i * N;
            double rowChecksum = 0.0;

            for (int j = 0; j < N; j++) {
                double sum = 0.0;
                for (int k = 0; k < N; k++) {
                    sum += A[rowOffset + k] * B[k * N + j];
                }
                C[rowOffset + j] = sum;
                rowChecksum += sum;
            }

            checksum += Double.doubleToLongBits(rowChecksum);
        }

        return checksum;
    }

}
