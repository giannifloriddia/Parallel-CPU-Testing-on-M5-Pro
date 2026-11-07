package com.giannifloriddia.nonUninform.mandelbrot;

import java.io.BufferedOutputStream;
import java.io.OutputStream;
import java.util.Arrays;
import java.util.stream.IntStream;

public class MandelbrotTest {

    static byte getByte(final double[] Crb, final double CibY, final int x){
        int res=0;
        for(int i=0;i<8;i+=2){
            double Zr1=Crb[x+i];
            double Zi1=CibY;

            double Zr2=Crb[x+i+1];
            double Zi2=CibY;

            int b=0;
            int j=49;do{
                double nZr1=Zr1*Zr1-Zi1*Zi1+Crb[x+i];
                Zi1=Zr1*Zi1+Zr1*Zi1+CibY;
                Zr1=nZr1;

                double nZr2=Zr2*Zr2-Zi2*Zi2+Crb[x+i+1];
                Zi2=Zr2*Zi2+Zr2*Zi2+CibY;
                Zr2=nZr2;

                if(Zr1*Zr1+Zi1*Zi1>4){b|=2;if(b==3)break;}
                if(Zr2*Zr2+Zi2*Zi2>4){b|=1;if(b==3)break;}
            }while(--j>0);
            res=(res<<2)+b;
        }
        return (byte)(~res);
    }

    public static void main(String[] args) throws Exception {
        if (args.length >= 1) {
            int N = Integer.parseInt(args[0]);
            double[] Crb = new double[N + 7];
            double invN = 2.0 / N;
            for (int i = 0; i < N; i++) {
                Crb[i] = i * invN - 1.5;
            }
            int lineLen = (N - 1) / 8 + 1;
            byte[] data = new byte[N * lineLen];
            IntStream.range(0, N).parallel().forEach(y -> {
                double Ciby = y * invN - 1.0;
                int offset = y * lineLen;
                for (int x = 0; x < lineLen; x++)
                    data[offset + x] = getByte(Crb, Ciby, x * 8);
            });

            OutputStream stream = new BufferedOutputStream(System.out);
            stream.write(("P4\n" + N + " " + N + "\n").getBytes());
            stream.write(data);
            stream.close();
            return;
        }

        int testN = 512;
        int testChunk = 32;
        Mandelbrot mb = new Mandelbrot(testN, testChunk);

        double[] refCrb = new double[testN + 7];
        double refInvN = 2.0 / testN;
        for (int i = 0; i < testN; i++) {
            refCrb[i] = i * refInvN - 1.5;
        }
        int refLineLen = (testN - 1) / 8 + 1;
        byte[] refData = new byte[testN * refLineLen];
        IntStream.range(0, testN).parallel().forEach(y -> {
            double Ciby = y * refInvN - 1.0;
            int offset = y * refLineLen;
            for (int x = 0; x < refLineLen; x++)
                refData[offset + x] = getByte(refCrb, Ciby, x * 8);
        });

        long totalSequential = mb.processRange(0, testN);
        if (!Arrays.equals(refData, mb.getData())) {
            throw new RuntimeException("FAIL: Benchmark output does not match reference data.");
        }
        System.out.println("PASS: Output matches Mandelbrot reference data.");

        int split = testN / 3;
        long chunk1 = mb.processRange(0, split);
        long chunk2 = mb.processRange(split, testN);
        long simulatedParallel = chunk1 + chunk2;

        if (totalSequential != simulatedParallel) {
            throw new RuntimeException("FAIL: Checksum reduction is not associative/thread-safe.");
        }
        System.out.println("PASS: Parallel reduction logic is mathematically sound.");
    }

}
