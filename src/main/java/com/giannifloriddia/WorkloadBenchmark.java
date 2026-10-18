package com.giannifloriddia;

import org.openjdk.jmh.annotations.*;
import org.openjdk.jmh.infra.Blackhole;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.*;
import java.util.concurrent.atomic.AtomicInteger;

@State(Scope.Benchmark)
@BenchmarkMode(Mode.SingleShotTime)
@OutputTimeUnit(TimeUnit.MILLISECONDS)
@Warmup(iterations = 10, batchSize = 1)
@Measurement(iterations = 6, batchSize = 1)
@Fork(value = 5, jvmArgs = {"-Xms4g", "-Xmx4g", "-XX:+AlwaysPreTouch", "-XX:+UseParallelGC"})
public abstract class WorkloadBenchmark {

    @Param({"1", "2", "6", "10", "14", "18", "24"})
    protected int threadCount;

    protected ExecutorService executor;
    protected ForkJoinPool forkJoinPool;

    protected abstract int getTotalWorkUnits();
    protected abstract void processRange(int start, int end, Blackhole bh);
    protected abstract int getChunkSize();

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

    @Benchmark
    public void sequential(Blackhole bh) {
        processRange(0, getTotalWorkUnits(), bh);
    }

    @Benchmark
    public void staticPartitioning(Blackhole bh) throws Exception {
        int total = getTotalWorkUnits();
        int block = (total + threadCount - 1) / threadCount;
        List<Future<?>> futures = new ArrayList<>(threadCount);

        for (int i = 0; i < threadCount; i++) {
            final int start = i * block;
            final int end = Math.min(start + block, total);
            if (start < total) {
                futures.add(executor.submit(() -> processRange(start, end, bh)));
            }
        }
        for (Future<?> f : futures) f.get();
    }

    @Benchmark
    public void dynamicChunking(Blackhole bh) throws Exception {
        int total = getTotalWorkUnits();
        AtomicInteger counter = new AtomicInteger(0);
        List<Future<?>> futures = new ArrayList<>(threadCount);

        for (int i = 0; i < threadCount; i++) {
            futures.add(executor.submit(() -> {
                int start;
                while ((start = counter.getAndAdd(getChunkSize())) < total) {
                    int end = Math.min(start + getChunkSize(), total);
                    processRange(start, end, bh);
                }
            }));
        }
        for (Future<?> f : futures) f.get();
    }

    @Benchmark
    public void workStealing(Blackhole bh) {
        forkJoinPool.invoke(new RangeTask(0, getTotalWorkUnits(), bh));
    }

    private class RangeTask extends RecursiveAction {
        private final int start, end;
        private final Blackhole bh;

        RangeTask(int start, int end, Blackhole bh) {
            this.start = start;
            this.end = end;
            this.bh = bh;
        }

        @Override
        protected void compute() {
            if ((end - start) <= getChunkSize()) {
                processRange(start, end, bh);
            } else {
                int mid = (start + end) >>> 1;
                invokeAll(new RangeTask(start, mid, bh), new RangeTask(mid, end, bh));
            }
        }
    }
}