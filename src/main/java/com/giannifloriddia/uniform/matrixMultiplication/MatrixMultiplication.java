package com.giannifloriddia.uniform.matrixMultiplication;

import com.giannifloriddia.WorkloadBenchmark;
import org.openjdk.jmh.infra.Blackhole;

public class MatrixMultiplication extends WorkloadBenchmark {

    @Override
    protected int getTotalWorkUnits() {
        return 0;
    }

    @Override
    protected void processRange(int start, int end, Blackhole bh) {

    }

    @Override
    protected int getChunkSize() {
        return 0;
    }
}
