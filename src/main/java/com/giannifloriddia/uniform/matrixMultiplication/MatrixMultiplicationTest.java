package com.giannifloriddia.uniform.matrixMultiplication;

import java.util.Arrays;

public class MatrixMultiplicationTest {

    public static void main(String[] args) {

        int N = 3;
        int[][] ones = new int[N][N];
        for (int i = 0; i < N; i++) {
            Arrays.fill(ones[i], 1);
        }

        long actualChecksum = matrixMultiplicationTest(ones, ones);
        long expectedChecksum = (long) N * N * N; // 3 * 3 * 3 = 27

        System.out.println("Expected: " + expectedChecksum + " | Got: " + actualChecksum);

    }

    static long matrixMultiplicationTest(int[][] m1, int[][] m2) {

        long checksum = 0;

        int nRows = m1.length;
        int nCols = m2[0].length;

        int[][] result = new int[nRows][nCols];

        for (int i = 0; i < nRows; i++) {
            for (int j = 0; j < nCols; j++) {
                for (int k = 0; k < m1[0].length; k++) {
                    result[i][j] += m1[i][k] * m2[k][j];
                }
                checksum += result[i][j];
            }
        }

        return checksum;

    }

}
