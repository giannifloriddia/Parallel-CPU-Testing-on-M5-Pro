package com.giannifloriddia;

import org.openjdk.jmh.annotations.*;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.*;
import java.util.concurrent.atomic.AtomicInteger;

@State(Scope.Benchmark)
@BenchmarkMode(Mode.AverageTime)
@OutputTimeUnit(TimeUnit.MILLISECONDS)
@Warmup(iterations = 5, time = 1, timeUnit = TimeUnit.SECONDS)
@Measurement(iterations = 10, time = 1, timeUnit = TimeUnit.SECONDS)
@Fork(value = 5, jvmArgs = {"-Xms4g", "-Xmx4g", "-XX:+AlwaysPreTouch", "-XX:+UseParallelGC"})
public abstract class WorkloadBenchmark {

    protected abstract int getTotalWorkUnits();

    protected abstract long processRange(int start, int end);

    protected abstract int getChunkSize();

    @Benchmark
    public long sequential() {
        return processRange(0, getTotalWorkUnits());
    }

    @Benchmark
    public long staticPartitioning(ThreadPools pools) throws Exception {
        int total = getTotalWorkUnits();
        int block = (total + pools.threadCount - 1) / pools.threadCount;
        List<Future<Long>> futures = new ArrayList<>(pools.threadCount);

        for (int i = 0; i < pools.threadCount; i++) {
            final int start = i * block;
            final int end = Math.min(start + block, total);
            if (start < total) {
                futures.add(pools.executor.submit(() -> processRange(start, end)));
            }
        }

        long checksum = 0;
        for (Future<Long> f : futures) checksum += f.get();
        return checksum;
    }

    @Benchmark
    public long dynamicChunking(ThreadPools pools) throws Exception {
        int total = getTotalWorkUnits();
        int chunk = getChunkSize();
        AtomicInteger counter = new AtomicInteger(0);
        List<Future<Long>> futures = new ArrayList<>(pools.threadCount);

        for (int i = 0; i < pools.threadCount; i++) {
            futures.add(pools.executor.submit(() -> {
                long checksum = 0;
                int start;
                while ((start = counter.getAndAdd(chunk)) < total) {
                    int end = Math.min(start + chunk, total);
                    checksum += processRange(start, end);
                }
                return checksum;
            }));
        }

        long checksum = 0;
        for (Future<Long> f : futures) checksum += f.get();
        return checksum;
    }

    @Benchmark
    public long workStealing(ThreadPools pools) {
        return pools.forkJoinPool.invoke(new RangeTask(0, getTotalWorkUnits()));
    }

    private class RangeTask extends RecursiveTask<Long> {
        private final int start, end;

        RangeTask(int start, int end) {
            this.start = start;
            this.end = end;
        }

        @Override
        protected Long compute() {
            if ((end - start) <= getChunkSize()) {
                return processRange(start, end);
            }
            int mid = (start + end) >>> 1;
            RangeTask left = new RangeTask(start, mid);
            RangeTask right = new RangeTask(mid, end);
            left.fork();
            long rightResult = right.compute();
            long leftResult = left.join();
            return leftResult + rightResult;
        }
    }

    @State(Scope.Benchmark)
    public static class ThreadPools {

        @Param({"2", "6", "10", "14", "18", "24"})
        protected int threadCount;

        protected ExecutorService executor;
        protected ForkJoinPool forkJoinPool;

        @Setup(Level.Trial)
        public void setupThreadPools() {
            executor = Executors.newFixedThreadPool(threadCount);
            forkJoinPool = new ForkJoinPool(threadCount);
        }

        @TearDown(Level.Trial)
        public void tearDownThreadPools() {
            executor.shutdown();
            forkJoinPool.shutdown();
            try {
                if (!executor.awaitTermination(5, TimeUnit.SECONDS)) {
                    executor.shutdownNow();
                }
                if (!forkJoinPool.awaitTermination(5, TimeUnit.SECONDS)) {
                    forkJoinPool.shutdownNow();
                }
            } catch (InterruptedException e) {
                executor.shutdownNow();
                forkJoinPool.shutdownNow();
                Thread.currentThread().interrupt();
            }
        }
    }
}
