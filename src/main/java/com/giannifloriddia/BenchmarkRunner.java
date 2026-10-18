package com.giannifloriddia;

import org.openjdk.jmh.runner.Runner;
import org.openjdk.jmh.runner.RunnerException;
import org.openjdk.jmh.runner.options.Options;
import org.openjdk.jmh.runner.options.OptionsBuilder;
import org.openjdk.jmh.results.format.ResultFormatType;

public class BenchmarkRunner {

    public static void main(String[] args) throws RunnerException {
        Options opt = new OptionsBuilder()

                .include(".*Runner")
                .include(".*Multiplication")

                .resultFormat(ResultFormatType.JSON)

                .result("jmh_results_m5pro.json")

                //to test if benchmarks are correctly implemented uncomment next line
                //.forks(1).warmupIterations(1).measurementIterations(2)

                .build();

        new Runner(opt).run();
    }
}