### Super Cores:
``` shell
java -jar target/benchmarks.jar "MatrixMultiplication.sequential" -t 1 -rf json -rff results-s-cores.json
```

### Eficiency cores

``` shell
taskpolicy -c background java -jar target/benchmarks.jar "MatrixMultiplication.sequential" -t 1 -rf json -rff results-e-cores.json
```

### Speed Ratio:

$$
\text{Speed Ratio} = \frac{\text{Execution Time}_{\text{E-Core}}}{\text{Execution Time}_{\text{S-Core}}} = \frac{4253.5031045}{821.22885043} = 5.17944
$$