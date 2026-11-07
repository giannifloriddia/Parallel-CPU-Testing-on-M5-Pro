package com.giannifloriddia.nonUninform.mandelbrot;

import com.giannifloriddia.WorkloadBenchmark;
import org.openjdk.jmh.annotations.Level;
import org.openjdk.jmh.annotations.Param;
import org.openjdk.jmh.annotations.Setup;

public class Mandelbrot extends WorkloadBenchmark {

    @Param({"6000"})
    private int N;

    @Param({"32"})
    private int chunkSize;

    private double[] Crb;
    private double invN;
    private int lineLen;
    private byte[] data;

    public Mandelbrot(int testN, int testChunk) {
        this.N = testN;
        this.chunkSize = testChunk;
        setupData();
    }

    public Mandelbrot() {}

    @Setup(Level.Trial)
    public void setupData() {
        Crb = new double[N + 7];
        invN = 2.0 / N;
        for (int i = 0; i < N; i++) {
            Crb[i] = i * invN - 1.5;
        }
        lineLen = (N - 1) / 8 + 1;
        data = new byte[N * lineLen];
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

        for (int y = start; y < end; y++) {
            double Ciby = y * invN - 1.0;
            int offset = y * lineLen;
            for (int x = 0; x < lineLen; x++) {
                byte b = getByte(Crb, Ciby, x * 8);
                data[offset + x] = b;
                checksum += b;
            }
        }

        return checksum;
    }

    static byte getByte(final double[] Crb, final double CibY, final int x) {
        int res = 0;
        for (int i = 0; i < 8; i += 2) {
            double Zr1 = Crb[x + i];
            double Zi1 = CibY;

            double Zr2 = Crb[x + i + 1];
            double Zi2 = CibY;

            int b = 0;
            int j = 49;
            do {
                double nZr1 = Zr1 * Zr1 - Zi1 * Zi1 + Crb[x + i];
                Zi1 = Zr1 * Zi1 + Zr1 * Zi1 + CibY;
                Zr1 = nZr1;

                double nZr2 = Zr2 * Zr2 - Zi2 * Zi2 + Crb[x + i + 1];
                Zi2 = Zr2 * Zi2 + Zr2 * Zi2 + CibY;
                Zr2 = nZr2;

                if (Zr1 * Zr1 + Zi1 * Zi1 > 4) {
                    b |= 2;
                    if (b == 3) break;
                }
                if (Zr2 * Zr2 + Zi2 * Zi2 > 4) {
                    b |= 1;
                    if (b == 3) break;
                }
            } while (--j > 0);
            res = (res << 2) + b;
        }
        return (byte) (~res);
    }

    public byte[] getData() {
        return data;
    }
}
